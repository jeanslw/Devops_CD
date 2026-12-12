"""服务器管理路由"""

import concurrent.futures
import logging
import socket
import sqlite3

import paramiko
import pymysql
from fastapi import APIRouter, Depends

from backend.auth import get_db, require_perm, verify_token
from backend.crypto import decrypt, encrypt
from backend.database import Database
from backend.deployers.base import trust_ssh_host
from backend.exceptions import ConflictError, NotFoundError
from backend.models import ServerRequest
from backend.responses import ok
from backend.services.monitor_utils import _cache_get, _cache_set, clear_server_cache

router = APIRouter(prefix="/api/servers", tags=["servers"])
logger = logging.getLogger(__name__)


MASK = "***"


@router.get("")
def list_servers(
    db: Database = Depends(get_db),
    username: str = Depends(verify_token),
):
    with db.conn() as conn:
        rows = conn.execute("SELECT * FROM cd_servers ORDER BY name").fetchall()
        result = []
        for r in rows:
            row = dict(r)
            # 不暴露明文 key/password,只标记是否存在
            row["has_password"] = bool(row.get("password"))
            row["has_ssh_key"] = bool(row.get("ssh_key"))
            row["password"] = MASK if row.get("password") else ""
            row["ssh_key"] = MASK if row.get("ssh_key") else ""
            result.append(row)
        return result


@router.post("")
def add_server(
    req: ServerRequest,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    with db.conn() as conn:
        try:
            conn.execute(
                "INSERT INTO cd_servers (name,host,port,user,auth_type,password,ssh_key,type,tags) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    req.name,
                    req.host,
                    req.port,
                    req.user,
                    req.auth_type,
                    encrypt(req.password),
                    encrypt(req.ssh_key),
                    req.type,
                    req.tags,
                ),
            )
            clear_server_cache()
            return ok(
                message=f"Server '{req.name}' added",
                message_key="servers.added",
            )
        except (pymysql.err.IntegrityError, sqlite3.IntegrityError) as e:
            raise ConflictError(
                f"Server '{req.name}' already exists", error_key="errors.server_exists", error_params={"name": req.name}
            ) from e


@router.put("/{sid}")
def update_server(
    sid: int,
    req: ServerRequest,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    with db.conn() as conn:
        existing = conn.execute("SELECT * FROM cd_servers WHERE id=?", (sid,)).fetchone()
        if not existing:
            raise NotFoundError("Server not found", error_key="errors.server_not_found")

        password = existing["password"]
        if req.password and req.password != MASK:
            password = encrypt(req.password)

        ssh_key = existing["ssh_key"]
        if req.ssh_key and req.ssh_key != MASK:
            ssh_key = encrypt(req.ssh_key)
        elif req.ssh_key == "":
            ssh_key = ""  # 显式清空

        if req.auth_type == "password":
            ssh_key = ""
        elif req.auth_type == "key":
            password = ""

        try:
            conn.execute(
                "UPDATE cd_servers SET name=?, host=?, port=?, user=?, auth_type=?, password=?, ssh_key=?, type=?, tags=? WHERE id=?",
                (req.name, req.host, req.port, req.user, req.auth_type, password, ssh_key, req.type, req.tags, sid),
            )
            clear_server_cache()
            return ok(
                message=f"Server '{req.name}' updated",
                message_key="servers.updated",
            )
        except (pymysql.err.IntegrityError, sqlite3.IntegrityError) as e:
            raise ConflictError(
                f"Server '{req.name}' already exists", error_key="errors.server_exists", error_params={"name": req.name}
            ) from e


@router.delete("/{sid}")
def delete_server(
    sid: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    with db.conn() as conn:
        conn.execute("DELETE FROM cd_servers WHERE id=?", (sid,))
        clear_server_cache()
        return ok(message="Server deleted", message_key="servers.deleted")


STATUS_CACHE_KEY = "servers:status"


def _check_single_server(server):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2)
        result = s.connect_ex((server["host"], server["port"]))
        s.close()
        return server["id"], result == 0
    except Exception:
        return server["id"], False


@router.get("/status")
def check_servers_status(
    db: Database = Depends(get_db),
    username: str = Depends(verify_token),
):
    cached = _cache_get(STATUS_CACHE_KEY)
    if cached is not None:
        return cached

    with db.conn() as conn:
        rows = conn.execute("SELECT id, host, port FROM cd_servers").fetchall()
    servers_list = [{"id": r["id"], "host": r["host"], "port": r["port"]} for r in rows]

    status_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(_check_single_server, s): s for s in servers_list}
        for future in concurrent.futures.as_completed(futures):
            sid, online = future.result()
            status_map[sid] = online

    result = {}
    for s in servers_list:
        result[str(s["id"])] = status_map.get(s["id"], False)

    _cache_set(STATUS_CACHE_KEY, result)
    return result


def _resolve_connection_credentials(req: ServerRequest, sid: int, db: Database) -> tuple[str, str]:
    """解析测试连接与引擎探测使用的密码和私钥."""
    password = req.password
    ssh_key = req.ssh_key
    if sid:
        with db.conn() as conn:
            row = conn.execute("SELECT * FROM cd_servers WHERE id=?", (sid,)).fetchone()
            if row:
                if req.password and req.password != MASK:
                    password = req.password
                else:
                    password = decrypt(row["password"]) if row.get("password") else ""
                if req.ssh_key and req.ssh_key != MASK:
                    ssh_key = req.ssh_key
                else:
                    ssh_key = decrypt(row["ssh_key"]) if row.get("ssh_key") else ""
    if req.auth_type == "password":
        ssh_key = ""
    elif req.auth_type == "key":
        password = ""
    return password, ssh_key


@router.post("/detect-container")
def detect_server_container(
    req: ServerRequest,
    trust: bool = False,
    sid: int = 0,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    """探测目标机可用的容器引擎."""
    from backend.deployers.base import DeployTarget, probe_container_engines, ssh_connect

    password, ssh_key = _resolve_connection_credentials(req, sid, db)
    if trust:
        result = trust_ssh_host(
            host=req.host,
            port=req.port,
            username=req.user,
            password=password,
            ssh_key=ssh_key,
        )
        if not result["success"]:
            return {
                "success": False,
                "message": result["message"],
                "message_key": result.get("message_key"),
                "message_params": result.get("message_params"),
            }

    try:
        target = DeployTarget(host=req.host, port=req.port, user=req.user, password=password, ssh_key=ssh_key)
        ssh = ssh_connect(target, timeout=10)
        try:
            engines = probe_container_engines(ssh)
        finally:
            ssh.close()
    except (TimeoutError, ConnectionRefusedError, OSError):
        return {
            "success": False,
            "message": "Server unreachable. Check the address, port and network.",
            "message_key": "errors.server_unreachable",
        }
    except paramiko.AuthenticationException:
        return {
            "success": False,
            "message": "Authentication failed. Check the username, password or SSH key.",
            "message_key": "errors.ssh_auth_failed",
        }
    except paramiko.SSHException:
        return {
            "success": False,
            "message": "SSH protocol error. Check the server configuration.",
            "message_key": "errors.ssh_protocol_error",
        }
    except Exception as e:
        logger.error("container engine detection failed", exc_info=e)
        return {
            "success": False,
            "message": "Detection failed. Check the server configuration.",
            "message_key": "errors.detect_failed",
        }
    recommended = engines[0] if len(engines) == 1 else ""
    message = "Detection complete." if recommended else "Detection complete. Please select the container type manually."
    message_key = "servers.detectDoneManual"
    if not engines:
        message = "No Docker or Podman engine was detected."
        message_key = "servers.detectNone"
    elif recommended:
        message_key = "servers.detectDone"
    return ok(message=message, message_key=message_key, data={"engines": engines, "recommended": recommended})


@router.post("/test-connection")
def test_server_connection(
    req: ServerRequest,
    trust: bool = False,
    sid: int = 0,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    """测试服务器 SSH 连接.
    trust=True 时会自动信任主机密钥并保存到 known_hosts.
    sid>0 时为编辑已有服务器,凭据字段为 MASK/空 视为未修改,从数据库读取真实值.
    """
    password, ssh_key = _resolve_connection_credentials(req, sid, db)

    if trust:
        result = trust_ssh_host(
            host=req.host,
            port=req.port,
            username=req.user,
            password=password,
            ssh_key=ssh_key,
        )
        if result["success"]:
            return ok(
                message=result["message"],
                message_key=result.get("message_key"),
                message_params=result.get("message_params"),
                data={"key_fingerprint": result["key_fingerprint"]},
            )
        else:
            return {
                "success": False,
                "message": result["message"],
                "message_key": result.get("message_key"),
                "message_params": result.get("message_params"),
            }
    else:
        from backend.deployers.base import DeployTarget, ssh_connect

        try:
            target = DeployTarget(
                host=req.host,
                port=req.port,
                user=req.user,
                password=password,
                ssh_key=ssh_key,
            )
            ssh = ssh_connect(target, timeout=10)
            ssh.close()
            return ok(message="Connection successful.", message_key="servers.connectionSuccess")
        except (TimeoutError, ConnectionRefusedError, OSError) as e:
            logger.warning("SSH test unreachable: %s:%s — %s", req.host, req.port, e)
            return {
                "success": False,
                "message": "Server unreachable. Check the address, port and network.",
                "message_key": "errors.server_unreachable",
            }
        except paramiko.AuthenticationException:
            logger.warning("SSH test auth failed: %s@%s:%s", req.user, req.host, req.port)
            return {
                "success": False,
                "message": "Authentication failed. Check the username, password or SSH key.",
                "message_key": "errors.ssh_auth_failed",
            }
        except paramiko.SSHException as e:
            logger.warning("SSH test protocol error: %s:%s — %s", req.host, req.port, e)
            return {
                "success": False,
                "message": "SSH protocol error. Check the server configuration.",
                "message_key": "errors.ssh_protocol_error",
            }
        except Exception as e:
            logger.error("SSH connection test failed", exc_info=e)
            return {
                "success": False,
                "message": "Connection failed. Check the server configuration.",
                "message_key": "errors.connection_failed_check",
            }


@router.post("/{sid}/trust")
def trust_existing_server(
    sid: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.server-manage")),
):
    """信任已存在的服务器(获取并保存主机密钥)"""
    with db.conn() as conn:
        row = conn.execute("SELECT * FROM cd_servers WHERE id=?", (sid,)).fetchone()
        if not row:
            raise NotFoundError("Server not found", error_key="errors.server_not_found")

        password = decrypt(row["password"]) if row.get("password") else ""
        ssh_key = decrypt(row["ssh_key"]) if row.get("ssh_key") else ""
        auth_type = (row.get("auth_type") or "password").lower()
        if auth_type == "password":
            ssh_key = ""
        elif auth_type == "key":
            password = ""

        logger.info(
            f"trust_existing_server: sid={sid}, auth_type={auth_type}, "
            f"password_len={len(password or '')}, ssh_key_len={len(ssh_key or '')}"
        )

        result = trust_ssh_host(
            host=row["host"],
            port=row["port"],
            username=row["user"],
            password=password,
            ssh_key=ssh_key,
        )
        if result["success"]:
            return ok(
                message=result["message"],
                message_key=result.get("message_key"),
                message_params=result.get("message_params"),
                data={"key_fingerprint": result["key_fingerprint"]},
            )
        else:
            return {
                "success": False,
                "message": result["message"],
                "message_key": result.get("message_key"),
                "message_params": result.get("message_params"),
            }
