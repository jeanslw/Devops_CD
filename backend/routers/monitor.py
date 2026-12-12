"""资源监控路由 - 统一 K8S / Docker / SSH 服务器资源查看

GET /servers 只读库返回列表;GET /servers/{id}/probe 单台探测,结果写入缓存.
"""

import logging
import shlex

import paramiko
from fastapi import APIRouter, Depends

from backend.auth import get_db, require_perm
from backend.config import settings
from backend.database import Database
from backend.deployers.base import _ssh_cmd, detect_container_cli, ssh_connect
from backend.exceptions import NotFoundError, ServiceUnavailableError, ValidationError
from backend.services.monitor_utils import (
    _cache_get,
    _cache_set,
    _make_target,
    _parse_kubectl_top,
    _ssh_test,
)

router = APIRouter(prefix="/api/monitor", tags=["monitor"])
logger = logging.getLogger(__name__)

# ── API ──


@router.get("/status")
def monitor_status():
    """监控功能是否启用"""
    return {"enabled": settings.monitoring_enabled}


def _guess_monitor_type(srv) -> str:
    """按 type 优先、tags 兜底的顺序推断监控类型(不连服务器)"""
    srv_type = (srv.get("type") or "").lower()
    if srv_type in ("k8s", "argocd", "fluxcd"):
        return "k8s"
    if srv_type in ("docker", "podman"):
        return srv_type
    if srv_type == "ssh":
        return "ssh"
    tags = [t.strip().lower() for t in (srv.get("tags") or "").split(",") if t.strip()]
    if any(t in ("k8s", "kubernetes") for t in tags):
        return "k8s"
    if "docker" in tags:
        return "docker"
    if "podman" in tags:
        return "podman"
    return "ssh"


def _container_preferred(srv) -> str:
    """按服务器 type 返回容器引擎优先值,ssh 返回空值"""
    srv_type = (srv.get("type") or "").lower()
    if srv_type in ("docker", "podman"):
        return srv_type
    return ""


@router.get("/servers")
def list_monitor_servers(
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.resource-monitor")),
):
    """返回所有服务器的监控状态(按类型区分),合并已缓存的单台探测结果"""
    if not settings.monitoring_enabled:
        return {"enabled": False, "servers": []}

    with db.conn() as conn:
        servers = conn.execute("SELECT * FROM cd_servers ORDER BY type, name").fetchall()

    result = []
    for srv in servers:
        entry = dict(srv)
        entry["status"] = "unknown"
        entry["monitor_type"] = _guess_monitor_type(srv)
        entry["has_prometheus"] = False
        entry["has_metrics_server"] = False
        cached = _cache_get(f"servers:{srv['id']}")
        if isinstance(cached, dict):
            entry.update(cached)
        result.append(entry)

    return {"enabled": True, "servers": result}


@router.get("/servers/{server_id}/probe")
def probe_monitor_server(
    server_id: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.resource-monitor")),
):
    """探测单台服务器的监控能力(SSH),结果缓存 monitor_cache_servers 秒;失败返回 status=error"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"servers:{server_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return {"success": True, "cached": True, "server": cached}

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    entry = _probe_server(srv)
    _cache_set(cache_key, entry)
    return {"success": True, "cached": False, "server": entry}


def _probe_server(srv) -> dict:
    """SSH 探测单台服务器的监控能力,返回可合并进列表项的字段
    (status / monitor_type / has_prometheus / has_metrics_server / hint / error)"""
    entry = {
        "status": "error",
        "monitor_type": _guess_monitor_type(srv),
        "has_prometheus": False,
        "has_metrics_server": False,
    }
    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)
        monitor_type = entry["monitor_type"]

        if monitor_type == "k8s":
            prom_out = _ssh_cmd(
                ssh,
                "kubectl get pods -A --no-headers 2>/dev/null | grep -i prometheus | grep -i running | head -1",
            )
            entry["has_prometheus"] = bool(prom_out)

            ms_out = _ssh_cmd(
                ssh,
                "kubectl top nodes --no-headers 2>/dev/null | head -1",
            )
            entry["has_metrics_server"] = bool(ms_out.strip())
            if not entry["has_metrics_server"] and not entry["has_prometheus"]:
                entry["status"] = "unavailable"
                entry["hint"] = "metrics-server or Prometheus is not installed."
                entry["hint_key"] = "monitor.metricsOrPrometheusMissing"
            else:
                entry["status"] = "available"

        elif monitor_type in ("docker", "podman"):
            cli = detect_container_cli(ssh, _container_preferred(srv))
            entry["monitor_type"] = cli
            engine_name = "Docker" if cli == "docker" else "Podman"
            entry["status"] = "available"
            if not _ssh_cmd(ssh, cli + " ps --format 'ok' 2>/dev/null | head -1"):
                entry["status"] = "unavailable"
                entry["hint"] = f"{engine_name} is unavailable or permission is denied."
                entry["hint_key"] = "monitor.engineUnavailable"
                entry["hint_params"] = {"engine": engine_name}

        else:
            entry["status"] = "available"
            if not _ssh_cmd(ssh, "which top 2>/dev/null"):
                entry["status"] = "unavailable"
                entry["hint"] = "SSH connection works but basic commands are missing."
                entry["hint_key"] = "monitor.basicCmdMissing"

    except (TimeoutError, ConnectionRefusedError, OSError) as e:
        logger.warning("Server %s:%s unreachable: %s", srv.get("host"), srv.get("port"), e)
        entry["status"] = "error"
        entry["error"] = "Server unreachable. Check the address, port and network."
        entry["error_key"] = "errors.server_unreachable"
    except paramiko.AuthenticationException:
        logger.warning("Server %s auth failed", srv.get("host"))
        entry["status"] = "error"
        entry["error"] = "Authentication failed. Check the username, password or SSH key."
        entry["error_key"] = "errors.ssh_auth_failed"
    except paramiko.SSHException as e:
        logger.warning("Server %s SSH error: %s", srv.get("host"), e)
        entry["status"] = "error"
        entry["error"] = "SSH protocol error. Check the server configuration."
        entry["error_key"] = "errors.ssh_protocol_error"
    except Exception as e:
        logger.error("Server monitor failed", exc_info=e)
        entry["status"] = "error"
        entry["error"] = "Server connection failed. Please contact the administrator."
        entry["error_key"] = "errors.server_connect_failed_admin"
    finally:
        if ssh:
            ssh.close()

    return entry


# ── K8S ──


@router.get("/nodes/{server_id}")
def get_nodes(
    server_id: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.monitor.system")),
):
    """获取 K8S 集群 Node 资源占用"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"nodes:{server_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)

        top_out = _ssh_cmd(ssh, "kubectl top nodes --no-headers 2>/dev/null")
        nodes = _parse_kubectl_top(top_out) if top_out else []

        capacity_out = _ssh_cmd(
            ssh,
            "kubectl get nodes -o custom-columns=NAME:.metadata.name,"
            "CPU:.status.capacity.cpu,MEMORY:.status.capacity.memory,"
            "PODS:.status.capacity.pods --no-headers 2>/dev/null",
        )
        capacities = {}
        if capacity_out:
            for line in capacity_out.strip().split("\n"):
                parts = line.split()
                if len(parts) >= 3:
                    capacities[parts[0]] = {
                        "cpu": parts[1],
                        "memory": parts[2],
                        "max_pods": parts[3] if len(parts) > 3 else "?",
                    }

        for node in nodes:
            cap = capacities.get(node["name"], {})
            node["capacity_cpu"] = cap.get("cpu", "?")
            node["capacity_memory"] = cap.get("memory", "?")
            node["max_pods"] = cap.get("max_pods", "?")

        resp = {
            "success": True,
            "monitor_type": "k8s",
            "has_metrics": bool(nodes),
            "nodes": nodes,
            "hint": ""
            if nodes
            else "metrics-server is not installed in the cluster. Run: kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml",
            "hint_key": "" if nodes else "monitor.metricsInstallHint",
        }
        _cache_set(cache_key, resp)
        return resp
    except Exception as e:
        raise ServiceUnavailableError(f"SSH connection failed: {e}", error_key="errors.ssh_connect_failed") from e
    finally:
        if ssh:
            ssh.close()


@router.get("/pods/{server_id}")
def get_pods(
    server_id: int,
    namespace: str = "",
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.monitor.app")),
):
    """获取 K8S 集群 Pod 资源占用"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"pods:{server_id}:{namespace}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)

        ns_list = _ssh_cmd(
            ssh,
            "kubectl get ns -o custom-columns=NAME:.metadata.name --no-headers 2>/dev/null",
        )
        namespaces = [ns.strip() for ns in ns_list.split("\n") if ns.strip()] if ns_list else []

        ns_filter = f"-n {shlex.quote(namespace)}" if namespace else "--all-namespaces"
        top_cmd = f"kubectl top pods {ns_filter} --no-headers 2>/dev/null"
        top_out = _ssh_cmd(ssh, top_cmd)
        pods = []
        if top_out:
            for line in top_out.strip().split("\n"):
                parts = line.split()
                if namespace and len(parts) >= 3:
                    pods.append({"namespace": namespace, "name": parts[0], "cpu": parts[1], "memory": parts[2]})
                elif not namespace and len(parts) >= 4:
                    pods.append({"namespace": parts[0], "name": parts[1], "cpu": parts[2], "memory": parts[3]})

        status_cmd = f"kubectl get pods {ns_filter} -o custom-columns=NAMESPACE:.metadata.namespace,NAME:.metadata.name,STATUS:.status.phase,RESTARTS:.status.containerStatuses[*].restartCount,NODE:.spec.nodeName --no-headers 2>/dev/null"
        status_out = _ssh_cmd(ssh, status_cmd)
        status_map = {}
        if status_out:
            for line in status_out.strip().split("\n"):
                parts = line.split()
                if len(parts) >= 4:
                    if namespace:
                        key = f"{namespace}/{parts[0]}"
                        status_map[key] = {
                            "status": parts[1],
                            "restarts": parts[2].replace("[", "").replace("]", ""),
                            "node": parts[3],
                        }
                    else:
                        key = f"{parts[0]}/{parts[1]}"
                        status_map[key] = {
                            "status": parts[2],
                            "restarts": parts[3].replace("[", "").replace("]", ""),
                            "node": parts[4],
                        }

        for pod in pods:
            key = f"{pod['namespace']}/{pod['name']}"
            info = status_map.get(key, {})
            pod["status"] = info.get("status", "?")
            pod["restarts"] = info.get("restarts", "0")
            pod["node"] = info.get("node", "?")

        resp = {
            "success": True,
            "monitor_type": "k8s",
            "has_metrics": bool(pods),
            "namespaces": namespaces,
            "pods": pods,
            "hint": "" if pods else "metrics-server is not installed in the cluster.",
            "hint_key": "" if pods else "monitor.metricsMissing",
        }
        _cache_set(cache_key, resp)
        return resp
    except Exception as e:
        raise ServiceUnavailableError(f"SSH connection failed: {e}", error_key="errors.ssh_connect_failed") from e
    finally:
        if ssh:
            ssh.close()


@router.get("/pod-detail/{server_id}")
def get_pod_detail(
    server_id: int,
    namespace: str,
    name: str,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.monitor.app")),
):
    """获取单个 K8S Pod 详情"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"pod_detail:{server_id}:{namespace}:{name}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)
        describe = _ssh_cmd(
            ssh, f"kubectl describe pod {shlex.quote(name)} -n {shlex.quote(namespace)} 2>/dev/null | tail -30"
        )
        logs = _ssh_cmd(ssh, f"kubectl logs {shlex.quote(name)} -n {shlex.quote(namespace)} --tail=20 2>/dev/null")
        top = _ssh_cmd(ssh, f"kubectl top pod {shlex.quote(name)} -n {shlex.quote(namespace)} --no-headers 2>/dev/null")
        resp = {"success": True, "name": name, "namespace": namespace, "top": top, "describe": describe, "logs": logs}
        _cache_set(cache_key, resp)
        return resp
    except Exception as e:
        raise ServiceUnavailableError(f"SSH connection failed: {e}", error_key="errors.ssh_connect_failed") from e
    finally:
        if ssh:
            ssh.close()


# ── 容器 ──


@router.get("/docker/{server_id}")
def get_docker_containers(
    server_id: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.monitor.app")),
):
    """获取 Docker/Podman 服务器容器资源占用(仅容器,系统资源走 /system)"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"docker:{server_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)

        cli = detect_container_cli(ssh, _container_preferred(srv))
        stats_out = _ssh_cmd(
            ssh,
            cli
            + " stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}|{{.BlockIO}}' 2>/dev/null",
        )
        containers = []
        if stats_out:
            for line in stats_out.strip().split("\n"):
                parts = line.split("|")
                if len(parts) >= 4:
                    containers.append(
                        {
                            "name": parts[0],
                            "cpu": parts[1],
                            "memory": parts[2],
                            "memory_percent": parts[3],
                            "net_io": parts[4] if len(parts) > 4 else "?",
                            "block_io": parts[5] if len(parts) > 5 else "?",
                        }
                    )

        resp = {
            "success": True,
            "monitor_type": cli,
            "containers": containers,
        }
        _cache_set(cache_key, resp)
        return resp
    except Exception as e:
        raise ServiceUnavailableError(f"SSH connection failed: {e}", error_key="errors.ssh_connect_failed") from e
    finally:
        if ssh:
            ssh.close()


# ── 系统资源 ──


@router.get("/system/{server_id}")
def get_system_info(
    server_id: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.monitor.system")),
):
    """获取服务器系统资源:CPU,内存,磁盘,负载,进程 Top5"""
    if not settings.monitoring_enabled:
        raise ValidationError("Monitoring is disabled", error_key="errors.monitoring_disabled")

    cache_key = f"system:{server_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    with db.conn() as conn:
        srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (server_id,)).fetchone()
    if not srv:
        raise NotFoundError("Server not found", error_key="errors.server_not_found")

    ssh = None
    try:
        target = _make_target(srv)
        ssh = ssh_connect(target, settings.ssh_timeout)
        info = _ssh_test(ssh, target.engine)

        top_out = _ssh_cmd(
            ssh,
            'ps aux --sort=-%cpu --no-headers 2>/dev/null | head -5 | awk \'{print $2"|"$3"|"$4"|"$11}\'',
        )
        processes = []
        if top_out:
            for line in top_out.strip().split("\n"):
                parts = line.split("|")
                if len(parts) >= 4:
                    processes.append(
                        {
                            "pid": parts[0],
                            "cpu": parts[1],
                            "mem": parts[2],
                            "cmd": parts[3],
                        }
                    )

        resp = {
            "success": True,
            "system": info,
            "top_processes": processes,
        }
        _cache_set(cache_key, resp)
        return resp
    except Exception as e:
        raise ServiceUnavailableError(f"SSH connection failed: {e}", error_key="errors.ssh_connect_failed") from e
    finally:
        if ssh:
            ssh.close()
