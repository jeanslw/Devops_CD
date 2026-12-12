"""进行中部署的运行期管理 - 取消信号 + 线程上下文 + 部署记录生命周期.

能力:
1. 取消机制:cancel 接口把 running 记录标记为 terminated,并置位内存信号;
   ssh_exec_stream 等低层函数在循环里轮询该信号,及时中断长命令.
2. 并发锁:同一项目同时只允许一个 running 记录,部署前检查.
3. 结构化耗时 + 部署说明:部署开始插 running 记录,结束更新 duration_ms /
   stage_times / deploy_note.

设计约定:
- 内存注册表(threading.Event)用于快速检查,数据库里的 status 列是持久化真相源.
- 取消检查回调通过线程局部变量(threading.local)传递给低层函数,不改 Deployer.deploy() 签名.
- DeployCancelled 继承 BaseException(对齐 KeyboardInterrupt),穿透各 Deployer
  里 except Exception 的捕获,冒泡到编排层统一按 terminated 写入数据库.
"""

import json
import sqlite3
from contextlib import nullcontext
import threading
import time

from backend.config import settings
from backend.dlock import INSTANCE_ID


def _now_padded() -> str:
    """当前 epoch 秒的 13 位零填充字符串(定长,字典序比较即数值比较,双驱动通用)."""
    return f"{int(time.time()):013d}"


def _artifact_digest_value(artifact_digest: str) -> str:
    """摘要落库前的收口:列宽 256 放得下 sha256/sha512;超长异常值存空,不写坏整条部署记录."""
    digest = (artifact_digest or "").strip()
    if len(digest) <= 256:
        return digest
    import logging

    logging.getLogger(__name__).warning("artifact_digest is too long (%d chars); storing an empty value", len(digest))
    return ""


def normalize_deploy_status(raw: str | None) -> str:
    """Canonicalize a deployment status to the project-wide status set.

    Alias inputs such as 'success'/'succeeded' and 'cancelled'/'canceled' are
    normalized to the DB truth values: ok, failed, running, terminated, interrupted.
    'pending' is a first-class status and must NOT be aliased to 'running'.
    """
    value = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "ok": "ok",
        "success": "ok",
        "succeeded": "ok",
        "completed": "ok",
        "failed": "failed",
        "failure": "failed",
        "error": "failed",
        "running": "running",
        "in_progress": "running",
        "terminated": "terminated",
        "cancelled": "terminated",
        "canceled": "terminated",
        "stopped": "terminated",
        "interrupted": "interrupted",
        "interrupt": "interrupted",
        "partial": "partial",
    }
    return aliases.get(value, value or "failed")


def normalize_rollback_type(raw: str | None) -> str:
    """Canonicalize rollback semantics to native/replay/manual."""
    value = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "native": "native",
        "native_rollback": "native",
        "kubectl_rollback": "native",
        "helm_rollback": "native",
        "argocd_rollback": "native",
        "rollback": "native",
        "replay": "replay",
        "replay_rollback": "replay",
        "tag_rollback": "replay",
        "manual": "manual",
        "default": "manual",
        "": "manual",
    }
    return aliases.get(value, "manual")


def _is_integrity_error(exc: BaseException) -> bool:
    """判断是否为主键/唯一约束冲突(SQLite / MySQL 双驱动)."""
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    try:
        import pymysql

        return isinstance(exc, pymysql.err.IntegrityError)
    except ImportError:
        return False


class DeployCancelled(BaseException):
    """部署被用户手动取消.继承 BaseException 以穿透 except Exception 捕获."""


class DeployRunManager:
    """进程内取消信号注册表,按 deploy_id 索引."""

    def __init__(self):
        self._lock = threading.Lock()
        self._events: dict[int, threading.Event] = {}

    def register(self, deploy_id: int) -> threading.Event:
        """注册一个进行中的部署,返回其取消事件.

        新事件天然未置位;已存在且已 set 的事件说明 cancel 先于 register 到达,
        保留取消信号;仅对未 set 的残留事件做 clear.
        """
        with self._lock:
            ev = self._events.get(deploy_id)
            if ev is None:
                ev = threading.Event()
                self._events[deploy_id] = ev
                return ev
            if ev.is_set():
                return ev
            ev.clear()
            return ev

    def cancel(self, deploy_id: int) -> bool:
        """置位取消信号(幂等:不存在则先创建再置位,兼容 cancel 先于 register 的竞态)."""
        with self._lock:
            ev = self._events.get(deploy_id)
            if ev is None:
                ev = threading.Event()
                self._events[deploy_id] = ev
            ev.set()
            return True

    def is_cancelled(self, deploy_id: int) -> bool:
        with self._lock:
            ev = self._events.get(deploy_id)
            return ev is not None and ev.is_set()

    def unregister(self, deploy_id: int) -> None:
        with self._lock:
            self._events.pop(deploy_id, None)

    def active_ids(self) -> list[int]:
        """返回本进程所有进行中部署的 id(心跳续写与优雅停机用)."""
        with self._lock:
            return list(self._events.keys())

    def cancel_all(self) -> None:
        """置位本进程所有进行中部署的取消信号(优雅停机用)."""
        with self._lock:
            for ev in self._events.values():
                ev.set()


deploy_run_manager = DeployRunManager()


_HEARTBEAT_INTERVAL = 15
_heartbeat_thread = None
_heartbeat_stop = threading.Event()


def _heartbeat_loop():
    """为本进程正在执行的部署续写心跳(每 _HEARTBEAT_INTERVAL 秒).

    Database 惰性单例:连接池/包装器复用同一实例,不每个心跳周期重建;
    构造失败(DB 短暂不可用)时置 None,下一周期自动重试.
    """
    db_holder: list = [None]

    def _get_db():
        if db_holder[0] is None:
            from backend.database import Database

            db_holder[0] = Database()
        return db_holder[0]

    while not _heartbeat_stop.wait(_HEARTBEAT_INTERVAL):
        try:
            ids = deploy_run_manager.active_ids()
            if not ids:
                continue
            ph = ",".join("?" * len(ids))
            db = _get_db()
            with db.conn() as conn:
                conn.execute(
                    f"UPDATE cd_deploy_logs SET heartbeat_at=? WHERE id IN ({ph}) AND runner=? AND status='running'",  # nosec
                    (_now_padded(), *ids, INSTANCE_ID),
                )
        except Exception:
            db_holder[0] = None
            import logging

            logging.getLogger(__name__).exception("deploy heartbeat update failed")


def ensure_heartbeat() -> None:
    """启动部署心跳线程(幂等)."""
    global _heartbeat_thread
    if _heartbeat_thread and _heartbeat_thread.is_alive():
        return
    _heartbeat_stop.clear()
    _heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True, name="deploy-heartbeat")
    _heartbeat_thread.start()


def stop_heartbeat() -> None:
    """停止部署心跳线程."""
    _heartbeat_stop.set()
    if _heartbeat_thread:
        _heartbeat_thread.join(timeout=3)


def shutdown_running_deploys(timeout: float = 25.0) -> int:
    """优雅停机:取消本进程所有进行中的部署并等待其收尾(写入 terminated).

    uvicorn 收到 SIGTERM 后(lifespan shutdown)调用:置位取消信号后,部署线程在
    下一个检查点抛 DeployCancelled,按 terminated 写入数据库,远端不会停留在半执行
    状态(如 helm 半程 upgrade).返回等待超时后仍未结束的部署数(正常应为 0).
    """
    deploy_run_manager.cancel_all()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not deploy_run_manager.active_ids():
            return 0
        time.sleep(0.2)
    return len(deploy_run_manager.active_ids())


# ── 线程上下文:把当前部署的取消检查回调透传给低层函数 ──
_local = threading.local()


def set_cancel_checker(fn) -> None:
    """在当前线程设置取消检查回调(fn 返回 True 表示已取消)."""
    _local.check_cancel = fn


def get_cancel_checker():
    """获取当前线程的取消检查回调,无则返回 None."""
    return getattr(_local, "check_cancel", None)


def clear_cancel_checker() -> None:
    """清除当前线程的取消检查回调."""
    if hasattr(_local, "check_cancel"):
        del _local.check_cancel


def cancel_checker_for(db, deploy_id: int):
    """构造取消检查器:进程内信号 + 库内终态.

    多副本下取消请求可能落在另一个实例,它只能写库(mark_deploy_cancelled 置 terminated);
    本机线程据此感知并被中断,否则远端会一直跑到自然结束.
    """

    def _check() -> bool:
        if deploy_run_manager.is_cancelled(deploy_id):
            return True
        try:
            with db.conn() as conn:
                row = conn.execute("SELECT status FROM cd_deploy_logs WHERE id=?", (deploy_id,)).fetchone()
            return bool(row) and row["status"] != "running"
        except Exception:
            return False

    return _check


# ── 部署记录生命周期 ──


def start_deploy_record(
    db,
    *,
    deploy_type: str,
    project: str,
    tag: str,
    image: str,
    triggered_by: str = "",
    deploy_note: str = "",
    target: str = "",
    params_json: str = "",
    rollback_type: str = "manual",
    approval_id: int = 0,
    artifact_digest: str = "",
) -> int:
    """插入一条 running 记录,返回部署记录 id(自增主键,即部署编号).

    并发安全:lock_key=project 上唯一索引,同一项目至多一条 running 记录(原子写入).
    params_json:完整部署请求快照(含 deploy_type 路由判别),供回滚重放使用.
    approval_id:经审批单执行时关联 cd_approvals.id,无审批为 0.
    runner / heartbeat_at:进程实例标识 + 心跳(多副本/多 worker 隔离,
    recover_stale_running 只恢复心跳过期的记录).
    """
    ensure_heartbeat()
    with db.conn() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO cd_deploy_logs "
                "(project, tag, image, deploy_type, target, status, output, triggered_by, deploy_note, "
                "lock_key, params_json, rollback_type, approval_id, runner, heartbeat_at, artifact_digest) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project,
                    tag,
                    image,
                    deploy_type,
                    target,
                    "running",
                    "",
                    triggered_by or "",
                    deploy_note or "",
                    project,
                    params_json or "",
                    normalize_rollback_type(rollback_type),
                    int(approval_id or 0),
                    INSTANCE_ID,
                    _now_padded(),
                    _artifact_digest_value(artifact_digest),
                ),
            )
        except Exception as e:
            if _is_integrity_error(e):
                raise ValueError(
                    f"A deployment is already running for project '{project}'; wait for it to finish or cancel it before retrying"
                ) from e
            raise
        return getattr(cur, "lastrowid", 0) or 0


def create_pending_deploy_record(
    db,
    *,
    deploy_type: str,
    project: str,
    tag: str,
    image: str,
    triggered_by: str = "",
    deploy_note: str = "",
    target: str = "",
    params_json: str = "",
    rollback_type: str = "manual",
    approval_id: int,
    conn=None,
) -> int:
    """审批申请阶段写入一条 pending 记录(提交申请即可见,尚未执行).

    与 start_deploy_record 区别:status='pending',lock_key=NULL(不占项目并发锁,
    同一项目允许多张待审批单);执行时由 claim_pending_deploy_record 原子转为 running.
    approval_id 必填,与 cd_approvals 一对一关联.
    """
    with nullcontext(conn) if conn is not None else db.conn() as active_conn:
        cur = active_conn.execute(
            "INSERT INTO cd_deploy_logs "
            "(project, tag, image, deploy_type, target, status, output, triggered_by, deploy_note, "
            "lock_key, params_json, rollback_type, approval_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                project,
                tag,
                image,
                deploy_type,
                target,
                "pending",
                "",
                triggered_by or "",
                deploy_note or "",
                None,
                params_json or "",
                normalize_rollback_type(rollback_type),
                int(approval_id or 0),
            ),
        )
        return getattr(cur, "lastrowid", 0) or 0


def claim_pending_deploy_record(db, *, project: str, approval_id: int) -> int:
    """执行审批单时把其 pending 记录原子转为 running 并占用项目锁.

    返回部署记录 id;该审批单没有 pending 记录时返回 0(由调用方回退到
    start_deploy_record 新建).并发/重复领取至多一个成功(条件 UPDATE);同项目已有
    running 触发唯一索引冲突时抛 ValueError(busy 语义).

    pending 行的 project 是申请阶段的原始项目名,这里同步更新为执行链路的
    project_key(与直通/回滚路径 start_deploy_record 的写入口径一致).同时写入
    runner / heartbeat_at(多副本/多 worker 隔离).
    """
    ensure_heartbeat()
    approval_id = int(approval_id or 0)
    if not approval_id:
        return 0
    with db.conn() as conn:
        row = conn.execute(
            "SELECT id FROM cd_deploy_logs WHERE approval_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (approval_id,),
        ).fetchone()
        if not row:
            return 0
        try:
            cur = conn.execute(
                "UPDATE cd_deploy_logs SET status='running', lock_key=?, project=?, runner=?, heartbeat_at=? "
                "WHERE id=? AND status='pending'",
                (project, project, INSTANCE_ID, _now_padded(), row["id"]),
            )
        except Exception as e:
            if _is_integrity_error(e):
                raise ValueError(
                    f"A deployment is already running for project '{project}'; wait for it to finish or cancel it before retrying"
                ) from e
            raise
        return row["id"] if (getattr(cur, "rowcount", 0) or 0) > 0 else 0


def reset_pending_deploy_record(db, approval_id: int) -> None:
    """审批单终态回退(如重启恢复/busy)时把关联的 running 记录退回 pending,释放项目锁."""
    approval_id = int(approval_id or 0)
    if not approval_id:
        return
    with db.conn() as conn:
        conn.execute(
            "UPDATE cd_deploy_logs SET status='pending', lock_key=NULL WHERE approval_id=? AND status='running'",
            (approval_id,),
        )


def mark_approval_log_terminal(db, approval_id: int, status: str) -> None:
    """审批单被驳回/撤销(尚未执行)时,关联 pending 记录标记为 rejected/cancelled."""
    approval_id = int(approval_id or 0)
    if not approval_id or status not in ("rejected", "cancelled"):
        return
    with db.conn() as conn:
        conn.execute(
            "UPDATE cd_deploy_logs SET status=?, lock_key=NULL WHERE approval_id=? AND status='pending'",
            (status, approval_id),
        )


def finish_deploy_record(
    db,
    deploy_id: int,
    *,
    status: str,
    target: str = "",
    output: str = "",
    duration_ms: int = 0,
    stage_times: list | None = None,
    note: str | None = None,
    project: str = "",
) -> None:
    """把 running 记录更新为最终状态(ok / failed / partial / terminated).

    deploy_id 即部署记录的自增主键 id.
    note 非 None 时一并回写 deploy_note(用于执行后才能确定的信息,如原生回滚的目标 revision).
    """
    normalized_status = normalize_deploy_status(status)
    output_truncated = (output or "")[: settings.log_truncate_chars]
    stage_times_json = json.dumps(stage_times or [], ensure_ascii=False)

    where_clause = "WHERE id=?" if normalized_status == "terminated" else "WHERE id=? AND status='running'"
    note_clause = ", deploy_note=?" if note is not None else ""
    note_value = (note or "")[:512] if note is not None else None

    with db.conn() as conn:
        if deploy_id:
            params = [normalized_status, target, output_truncated, duration_ms, stage_times_json]
            if note_value is not None:
                params.append(note_value)
            params.append(deploy_id)
            conn.execute(
                f"UPDATE cd_deploy_logs SET status=?, target=?, output=?, duration_ms=?, stage_times=?{note_clause}, "  # nosec
                f"lock_key=NULL {where_clause}",
                params,
            )
        else:
            params = [normalized_status, target, output_truncated, duration_ms, stage_times_json]
            if note_value is not None:
                params.append(note_value)
            where = "WHERE status='running' AND project=?" if project else "WHERE status='running'"
            if project:
                params.append(project)
            conn.execute(
                f"UPDATE cd_deploy_logs SET status=?, target=?, output=?, duration_ms=?, stage_times=?{note_clause}, "  # nosec
                f"lock_key=NULL {where}",
                params,
            )


def find_running_deploy(db, project: str) -> dict | None:
    """查找指定项目当前正在进行的部署记录,用于并发锁."""
    with db.conn() as conn:
        return conn.execute(
            "SELECT id AS deploy_id, tag, created_at FROM cd_deploy_logs "
            "WHERE project=? AND status='running' ORDER BY id DESC LIMIT 1",
            (project,),
        ).fetchone()


def mark_deploy_cancelled(db, deploy_id: int) -> dict:
    """把 running 记录标记为 terminated,并置位内存取消信号.返回结果 dict."""
    deploy_run_manager.cancel(deploy_id)
    with db.conn() as conn:
        cur = conn.execute(
            "UPDATE cd_deploy_logs SET status='terminated', lock_key=NULL WHERE id=? AND status='running'",
            (deploy_id,),
        )
        affected = getattr(cur, "rowcount", 0) or 0
    if affected:
        return {"success": True, "message": "Deployment cancelled"}
    return {"success": False, "message": "No running deployment found (may already be finished)"}


def normalize_db_status_for_query(status: str | None) -> str:
    """Alias of normalize_deploy_status for callers passing non-canonical status strings."""
    return normalize_deploy_status(status)


def recover_stale_running(db, stale_seconds: int = 120) -> int:
    """进程重启恢复:把崩溃遗留的 running 部署记录标记为 interrupted 并清空 lock_key.

    返回恢复的记录数.进程在部署中途崩溃时 cd_deploy_logs 会残留 status='running'
    且 lock_key 非空,启动时调用此函数清理.

    多副本/多 worker 隔离:只恢复'无实例标识或心跳已过期'的记录,其他进程正在执行的
    部署(心跳新鲜)不动.

    心跳超时判定:持锁进程每 15s 续写一次心跳,超过 stale_seconds(默认 120s)未续写
    即视为已崩溃/被硬杀.
    """
    stale_before = f"{int(time.time()) - stale_seconds:013d}"
    with db.conn() as conn:
        cur = conn.execute(
            "UPDATE cd_deploy_logs SET status='interrupted', lock_key=NULL "
            "WHERE status='running' AND (runner IS NULL OR runner='' "
            "OR heartbeat_at IS NULL OR heartbeat_at='' OR heartbeat_at < ?)",
            (stale_before,),
        )
        return getattr(cur, "rowcount", 0) or 0
