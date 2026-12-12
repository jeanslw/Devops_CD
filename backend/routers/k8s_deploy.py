"""K8S 部署路由 - kubectl SSH / Argo CD / Flux CD / Helm"""

import ipaddress
import logging
import shlex
from contextlib import suppress
from urllib.parse import urlparse

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from backend.auth import enforce_deploy_perm, get_db, require_perm
from backend.config import settings
from backend.database import Database
from backend.deployers.base import InvalidTag, validate_tag
from backend.exceptions import AppException, ValidationError
from backend.services.approval_service import gate_deploy
from backend.services.deploy_executor import k8s_params
from backend.services.k8s_deploy_service import (
    K8sDeployRequest,
    _deploy_k8s_core,
    _notify_k8s,
    _resolve_cluster,
    _resolve_image,
)

router = APIRouter(prefix="/api", tags=["k8s_deploy"])
logger = logging.getLogger(__name__)


# ── 预检:部署前校验 YAML 名称与 K8S 存量 ──


class K8sDeployCheckRequest(BaseModel):
    project: str
    cd_type: str = "kubectl"
    cluster_id: int = 0
    path: str = ""
    api_url: str = ""
    k8s_ns: str = ""


def _validate_url(url: str) -> None:
    """验证 URL 安全性,防止 SSRF 攻击."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValidationError(f"Invalid URL scheme: {parsed.scheme}", error_key="errors.invalid_url")
    hostname = parsed.hostname or ""
    try:
        ip = ipaddress.ip_address(hostname)
        # 仅禁止回环地址和链路本地地址,其他私网地址放行
        if ip.is_loopback or ip.is_link_local:
            raise ValidationError("Loopback and link-local addresses are not allowed", error_key="errors.invalid_url")
    except ValueError:
        pass


def _read_yaml(path: str, ssh=None) -> str:
    """读取 YAML 内容:HTTP URL 直接拉,文件路径走 SSH cat"""
    if path.startswith("http://") or path.startswith("https://"):
        try:
            _validate_url(path)
            import requests

            r = requests.get(path, timeout=10)
            if r.ok:
                return r.text
        except ValidationError:
            raise
        except Exception:
            pass
    elif ssh:
        try:
            from backend.deployers.k8s_utils import _exec_exit

            out, _, ec = _exec_exit(ssh, f"cat {shlex.quote(path)} 2>/dev/null")
            if ec == 0:
                return out
        except Exception:
            pass
    return ""


def _parse_deployment_name(yaml_content: str) -> str:
    """从多文档 YAML 中提取第一个 Deployment 的 metadata.name"""
    try:
        import yaml as yaml_lib

        for doc in yaml_lib.safe_load_all(yaml_content):
            if isinstance(doc, dict) and doc.get("kind") == "Deployment":
                return doc.get("metadata", {}).get("name", "") or ""
    except Exception:
        pass
    return ""


def _k8s_deployment_exists(ssh, name: str, namespace: str = "") -> bool:
    """SSH 上 kubectl get deployment/{name} 是否存在"""
    try:
        from backend.deployers.k8s_utils import _exec_exit

        ns_flag = f"-n {shlex.quote(namespace)}" if namespace else ""
        out, _, ec = _exec_exit(
            ssh,
            f"kubectl get deployment/{shlex.quote(name)} {ns_flag} -o name 2>/dev/null",
        )
        return ec == 0 and bool(out)
    except Exception:
        return False


@router.post("/deploy-k8s-check")
def deploy_k8s_check(
    req: K8sDeployCheckRequest,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.deploy.k8s")),
):
    """部署前预检:YAML 名称 vs 项目名 + K8S 存量"""
    enforce_deploy_perm(_user, "k8s", req.cd_type)
    filter_name = req.project.split("/")[-1]
    result = {
        "ok": True,
        "exists": False,
        "yaml_deploy_name": "",
        "project_name": filter_name,
        "warning": "",
    }

    from backend.deployers.base import DeployTarget, ssh_connect

    if not req.path or req.cd_type == "helm":
        if req.cd_type != "fluxcd":
            return result  # Helm chart 目录/无 YAML,不需要预检

        # FluxCD: SSH 发现 Flux 资源名,用于名称对比
        from backend.deployers.k8s_fluxcd import _discover_flux_resource

        try:
            host, port, user, pwd, ssh_key = _resolve_cluster(db, req)
            ssh = ssh_connect(
                DeployTarget(host=host, port=port, user=user, password=pwd, ssh_key=ssh_key),
                settings.ssh_timeout,
            )
            flux_name, flux_kind = _discover_flux_resource(ssh, filter_name)
            ssh.close()
        except AppException:
            return result

        if not flux_kind:
            return result  # 没有 Flux 资源,跳过预检

        deploy_name = flux_name
        result["yaml_deploy_name"] = deploy_name

        if deploy_name == filter_name:
            return result  # 完全匹配

        # 查 K8S 存量(用 flux 资源名查 deployment)
        try:
            host, port, user, pwd, ssh_key = _resolve_cluster(db, req)
            ssh = ssh_connect(
                DeployTarget(host=host, port=port, user=user, password=pwd, ssh_key=ssh_key),
                settings.ssh_timeout,
            )
            result["exists"] = _k8s_deployment_exists(ssh, deploy_name, req.k8s_ns)
            ssh.close()
        except AppException:
            pass

        # 构造警告
        name_low = filter_name.lower()
        yaml_low = deploy_name.lower()
        if name_low in yaml_low or yaml_low in name_low:
            result["warning"] = "warning_soft"
        elif result["exists"]:
            result["warning"] = "warning_severe_existing"
        else:
            result["warning"] = "warning_severe_new"

        return result

    # ── 读 YAML ──
    ssh = None
    try:
        if not (req.path.startswith("http://") or req.path.startswith("https://")):
            host, port, user, pwd, ssh_key = _resolve_cluster(db, req)
            ssh = ssh_connect(
                DeployTarget(host=host, port=port, user=user, password=pwd, ssh_key=ssh_key),
                settings.ssh_timeout,
            )
        yaml_content = _read_yaml(req.path, ssh)
    except AppException:
        return result
    finally:
        if ssh:
            with suppress(Exception):
                ssh.close()

    if not yaml_content:
        return result

    # ── 解析 Deployment name ──
    # 模板变量 {IMAGE}:{TAG} 会被 yaml 当成 flow mapping,先替换为占位符避免解析失败
    safe_yaml = yaml_content.replace("{IMAGE}:{TAG}", "dummy:dummy")
    safe_yaml = safe_yaml.replace("{IMAGE_NAME}", "dummy")
    safe_yaml = safe_yaml.replace("{IMAGE}", "dummy")
    safe_yaml = safe_yaml.replace("{TAG}", "dummy")
    deploy_name = _parse_deployment_name(safe_yaml)
    if not deploy_name:
        return result

    result["yaml_deploy_name"] = deploy_name

    # 精确匹配 → 无警告
    if deploy_name == filter_name:
        return result

    # ── 查 K8S 存量 ──
    if req.cd_type == "argocd":
        if req.api_url:
            try:
                import requests

                host, _, _, pwd, _ = _resolve_cluster(db, req)
                r = requests.get(
                    f"{req.api_url.rstrip('/')}/api/v1/applications/{deploy_name}",
                    headers={"Authorization": f"Bearer {pwd}"},
                    timeout=10,
                    verify=settings.argocd_verify_tls,
                )
                result["exists"] = r.status_code == 200
            except Exception:
                pass
    else:
        try:
            host, port, user, pwd, ssh_key = _resolve_cluster(db, req)
            ssh = ssh_connect(
                DeployTarget(host=host, port=port, user=user, password=pwd, ssh_key=ssh_key),
                settings.ssh_timeout,
            )
            result["exists"] = _k8s_deployment_exists(ssh, deploy_name, req.k8s_ns)
            ssh.close()
        except AppException:
            pass

    # ── 构造警告 ──
    name_low = filter_name.lower()
    yaml_low = deploy_name.lower()
    if name_low in yaml_low or yaml_low in name_low:
        result["warning"] = "warning_soft"
    elif result["exists"]:
        result["warning"] = "warning_severe_existing"
    else:
        result["warning"] = "warning_severe_new"

    return result


@router.post("/deploy-k8s")
def deploy_k8s(
    req: K8sDeployRequest,
    db: Database = Depends(get_db),
    user: dict = Depends(require_perm("cd.deploy.k8s")),
):
    enforce_deploy_perm(user, "k8s", req.cd_type)
    # tag 白名单:非法 tag 直接拒绝,不创建审批单,不执行远端命令
    try:
        validate_tag(req.tag)
    except InvalidTag as e:
        raise ValidationError(str(e), error_key="errors.deploy_validation") from e
    # 审批闸门:需审批则创建审批单并返回 pending,不执行
    gate = gate_deploy(
        db,
        project=req.project,
        tag=req.tag,
        deploy_type=f"k8s/{req.cd_type}",
        server_ids=str(req.cluster_id) if req.cluster_id else "",
        params=k8s_params(req),
        requester=user.get("username", ""),
        lang=req.lang,
        scheduled_at=req.scheduled_at,
    )
    if gate:
        return {
            "pending": True,
            "approval_id": gate["approval_id"],
            "message": gate.get("message", "Deployment submitted for approval"),
            "scheduled": gate.get("scheduled", False),
        }
    image, project_key, project_short, artifact_digest = _resolve_image(db, req)
    host, port, user_srv, pwd, ssh_key = _resolve_cluster(db, req)

    result = _deploy_k8s_core(
        db,
        req,
        user,
        image,
        project_key,
        project_short,
        host,
        port,
        user_srv,
        pwd,
        ssh_key,
        artifact_digest=artifact_digest,
    )

    if not result.get("cancelled"):
        _notify_k8s(
            db, req.bot_id, req.tag, project_key, host, req.cd_type, image, bool(result.get("success")), req.lang
        )

    return result


@router.post("/deploy-k8s-stream")
async def deploy_k8s_stream(
    req: K8sDeployRequest,
    db: Database = Depends(get_db),
    user: dict = Depends(require_perm("cd.deploy.k8s")),
):
    """K8S 实时部署(SSE 流式推送)"""
    enforce_deploy_perm(user, "k8s", req.cd_type)
    # tag 白名单:非法 tag 直接拒绝,不创建审批单,不执行远端命令
    try:
        validate_tag(req.tag)
    except InvalidTag as e:
        raise ValidationError(str(e), error_key="errors.deploy_validation") from e
    # 审批闸门:需审批则以 PENDING 事件结束流,前端引导去审批
    gate = gate_deploy(
        db,
        project=req.project,
        tag=req.tag,
        deploy_type=f"k8s/{req.cd_type}",
        server_ids=str(req.cluster_id) if req.cluster_id else "",
        params=k8s_params(req),
        requester=user.get("username", ""),
        lang=req.lang,
        scheduled_at=req.scheduled_at,
    )
    if gate:

        async def _pending():
            flag = "1" if gate.get("scheduled") else "0"
            yield f"retry: 3000\ndata: PENDING:{gate['approval_id']}:{flag}\n\n"

        return StreamingResponse(_pending(), media_type="text/event-stream")

    import asyncio
    import queue
    import threading

    log_queue: queue.Queue = queue.Queue()
    deploy_result = {}

    try:
        image, project_key, project_short, artifact_digest = _resolve_image(db, req)
    except AppException as e:
        msg = e.message

        async def err_no_repo():
            yield f"retry: 3000\ndata: ERROR:{msg}\n\n"

        return StreamingResponse(err_no_repo(), media_type="text/event-stream")

    try:
        host, port, user_srv, pwd, ssh_key = _resolve_cluster(db, req)
    except AppException as e:
        msg = e.message

        async def err_no_cluster():
            yield f"retry: 3000\ndata: ERROR:{msg}\n\n"

        return StreamingResponse(err_no_cluster(), media_type="text/event-stream")

    def do_deploy():
        nonlocal deploy_result
        try:

            def log_callback(message):
                log_queue.put(message)

            result = _deploy_k8s_core(
                db,
                req,
                user,
                image,
                project_key,
                project_short,
                host,
                port,
                user_srv,
                pwd,
                ssh_key,
                callback=log_callback,
                artifact_digest=artifact_digest,
            )

            deploy_result = {"success": True, "data": result}
            # 立即通知 SSE 流部署完成,避免通知操作阻塞 UI
            log_queue.put(None)

            if not result.get("cancelled"):
                _notify_k8s(
                    db,
                    req.bot_id,
                    req.tag,
                    project_key,
                    host,
                    req.cd_type,
                    image,
                    bool(result.get("success")),
                    req.lang,
                )
        except Exception as e:
            logger.error("K8s deploy failed", exc_info=e)
            deploy_result = {"success": False, "error": str(e)}
            with suppress(Exception):
                log_queue.put(None)

    threading.Thread(target=do_deploy, daemon=True).start()

    async def event_stream():
        msg_id = 0
        while True:
            try:
                msg = await asyncio.to_thread(log_queue.get, timeout=30)
                if msg is None:
                    break
                msg_id += 1
                # 多行消息需要每行都加 data: 前缀,否则 SSE 只解析第一行
                safe_msg = msg.replace("\n", "\ndata: ")
                yield f"id: {msg_id}\nretry: 3000\ndata: {safe_msg}\n\n"
            except queue.Empty:
                yield "retry: 3000\ndata: .\n\n"
                await asyncio.sleep(1)

        if deploy_result.get("success"):
            # 部署流程已正常返回(result.success 表示实际部署结果)
            # 实时日志已通过 STATUS: 事件流式发出,END 只携带成功标志
            result = deploy_result["data"]
            yield f"retry: 3000\ndata: END:{str(result.get('success', False)).lower()}\n\n"
        else:
            yield f"retry: 3000\ndata: ERROR:{deploy_result.get('error', 'Deploy failed')}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
