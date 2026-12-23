"""审批服务 - 规则评估 + 审批单状态机(申请 → 批准 → 申请人手动执行).

1. 规则评估:cd_approval_rules 按项目('*' 为全局默认)配置是否需要审批,
   哪些环境(require_envs,命中目标服务器 tags 才审批),审批人
   (approvers 显式用户名优先,其次 approver_role 角色).
2. 审批单状态机:
     pending → approved → deploying → deployed / failed
     pending → rejected / cancelled
     approved → cancelled(申请人撤销)
   批准只把 pending 原子改成 approved(写入数据库即不丢);部署何时执行由申请人
   凭已批准单手动触发(execute / execute-stream 接口),严格限本人,一次性.
3. 崩溃恢复:进程重启后 recover_on_startup 清僵尸 running 部署锁,并把
   deploying 审批单重置回 approved,由申请人重新执行(参数快照不丢).
"""

import json
import logging
import threading
from contextlib import nullcontext, suppress
from datetime import datetime

from backend.time_utils import utc_now_str

from fastapi import HTTPException

from backend.auth import WILDCARD_PERM, enforce_deploy_perm, load_user_context
from backend.config import settings
from backend.deploy_run import (
    create_pending_deploy_record,
    mark_approval_log_terminal,
    reset_pending_deploy_record,
)
from backend.exceptions import AppException, ConflictError, NotFoundError, ValidationError
from backend.services.ci_service import CiService
from backend.services.deploy_executor import execute_from_params
from backend.services.deploy_service import resolve_target_servers
from backend.services.notification import bot_lang, notify_approval
from backend.services.registry_provider import registry_base_url

logger = logging.getLogger(__name__)

# 审批单状态
PENDING = "pending"
APPROVED = "approved"
DEPLOYING = "deploying"
DEPLOYED = "deployed"
FAILED = "failed"
REJECTED = "rejected"
CANCELLED = "cancelled"

# 未终态(可恢复/可展示的活跃单据)
ACTIVE_STATUSES = (PENDING, APPROVED, DEPLOYING)

_APPROVE_PERM = "cd.deploy.approve"


def _parse_csv(s) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _now() -> str:
    return utc_now_str()


def _parse_scheduled_at(s: str) -> str:
    """解析并规范化定时执行时间.入参必须已是 UTC 墙钟,空 → ''(立即,不定时).

    接受 'YYYY-MM-DD HH:MM[:SS]'(前端 datetime-local 的 'T' 分隔自动归一为空格),
    不做时区转换.非法格式抛 ValidationError.
    """
    s = (s or "").strip().replace("T", " ")
    if not s:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    raise ValidationError(
        "Invalid schedule time, expected YYYY-MM-DD HH:MM[:SS]",
        error_key="errors.approval_invalid_schedule",
    )


# ── 规则评估 ──


def list_all_rules(db) -> list[dict]:
    """取全部审批规则(ORDER BY id),供列表页批量匹配(替代逐行查库)."""
    with db.conn() as conn:
        rows = conn.execute("SELECT * FROM cd_approval_rules ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def match_rule(rules: list[dict], project: str) -> dict | None:
    """在规则列表中匹配项目规则.规则 project 支持逗号分隔多项目(如 'php/devops-glue,static')或 '*' 全局默认.

    匹配优先级:精确项目命中 > '*' 全局默认;同优先级多条命中时取列表序最前(即 id 最小/最早创建).
    """
    exact = None
    fallback = None
    for rule in rules:
        targets = _parse_csv(rule.get("project") or "")
        if not targets:
            continue
        if project in targets:
            if exact is None:
                exact = rule
        elif "*" in targets and fallback is None:
            fallback = rule
    return exact or fallback


def get_rule(db, project: str) -> dict | None:
    """查项目审批规则(便捷入口:全量取规则后匹配;列表页请用 list_all_rules + match_rule 批量)."""
    return match_rule(list_all_rules(db), project)


def resolve_target_envs(db, server_ids: str = "", deploy_type: str = "") -> set[str]:
    """解析严格校验后的目标环境标签;非法、缺失或类型不符的 ID 一律拒绝."""
    rows = resolve_target_servers(db, server_ids, deploy_type)
    envs: set[str] = set()
    for row in rows:
        envs.update(_parse_csv(row.get("tags") or ""))
    return envs


def approval_required(
    db, project: str, server_ids: str = "", for_rollback: bool = False, deploy_type: str = ""
) -> dict | None:
    """判断部署是否需要审批,需要则返回规则 dict,否则 None.

    require_envs 为空 → 所有部署都需审批;否则仅目标环境命中 require_envs 时需审批.
    """
    rule = get_rule(db, project)
    if not rule or not rule.get("enabled"):
        return None
    if for_rollback and not rule.get("require_rollback_approval"):
        return None
    require_envs = set(_parse_csv(rule.get("require_envs") or ""))
    if not require_envs:
        return rule
    envs = resolve_target_envs(db, server_ids, deploy_type)
    if require_envs & envs:
        return rule
    return None


# ── 审批单 CRUD / 状态机 ──


def create_approval(
    db,
    *,
    project,
    tag,
    image,
    deploy_type,
    envs,
    params_json,
    requester,
    scheduled_at="",
    status=PENDING,
    approver="",
    conn=None,
) -> int:
    """创建审批单,返回审批单 id.

    scheduled_at 由申请人在提交部署时指定(空=立即).默认创建 pending 待审批单;
    无审批规则但指定了定时时,调用方传入 status=APPROVED 直接写入一张'已批准'定时单
    (无人工审批人,approver 留空),由后台调度器到点自动执行.
    """
    with nullcontext(conn) if conn is not None else db.conn() as active_conn:
        cur = active_conn.execute(
            "INSERT INTO cd_approvals "
            "(project, tag, image, deploy_type, envs, params_json, status, requester, approver, scheduled_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                project,
                tag,
                image,
                deploy_type,
                ",".join(sorted(envs)),
                params_json,
                status,
                requester,
                approver,
                scheduled_at,
            ),
        )
        return getattr(cur, "lastrowid", 0) or 0


def _transition(db, approval_id, from_statuses, to_status, **fields) -> bool:
    """原子状态迁移(WHERE status IN from_statuses 保证仅单次生效).返回是否成功."""
    sets = [f"{k}=?" for k in fields]
    sets.append("status=?")
    sets.append("updated_at=?")
    ph = ",".join("?" * len(from_statuses))
    sql = f"UPDATE cd_approvals SET {', '.join(sets)} WHERE id=? AND status IN ({ph})"  # nosec
    params = [*fields.values(), to_status, _now(), approval_id, *from_statuses]
    with db.conn() as conn:
        cur = conn.execute(sql, params)
        return (getattr(cur, "rowcount", 0) or 0) > 0


def _get(db, approval_id) -> dict | None:
    with db.conn() as conn:
        row = conn.execute("SELECT * FROM cd_approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row) if row else None


def get_by_id(db, approval_id) -> dict | None:
    """按 id 查审批单(对外公共入口,路由层用这个而不是 _get)."""
    return _get(db, approval_id)


def list_approvals(
    db,
    status: str = "",
    project: str = "",
    requester: str = "",
    deploy_kind: str = "",
    page: int = 1,
    page_size: int = 20,
    active: bool = False,
) -> dict:
    page = max(page, 1)
    page_size = max(min(page_size, 100), 1)
    offset = (page - 1) * page_size
    where = []
    args: list = []
    if active:
        ph = ",".join("?" * len(ACTIVE_STATUSES))
        where.append(f"status IN ({ph})")
        args.extend(ACTIVE_STATUSES)
    elif status:
        where.append("status=?")
        args.append(status)
    if project:
        where.append("project=?")
        args.append(project)
    if requester:
        where.append("requester=?")
        args.append(requester)
    kind = (deploy_kind or "").strip().lower()
    if kind in ("ssh", "compose"):
        where.append("deploy_type=?")
        args.append(kind)
    elif kind == "k8s":
        where.append("(deploy_type='k8s' OR deploy_type LIKE ?)")
        args.append("k8s/%")
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    if active:
        order_sql = (
            "ORDER BY CASE status "
            f"WHEN '{DEPLOYING}' THEN 0 WHEN '{APPROVED}' THEN 1 WHEN '{PENDING}' THEN 2 ELSE 3 END, id DESC"
        )
    else:
        order_sql = "ORDER BY id DESC"
    with db.conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM cd_approvals{where_sql}", args).fetchone()["cnt"]  # nosec
        rows = conn.execute(
            f"SELECT * FROM cd_approvals{where_sql} {order_sql} LIMIT ? OFFSET ?",  # nosec
            [*args, page_size, offset],
        ).fetchall()
    return {
        "items": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max((total + page_size - 1) // page_size, 1),
    }


# ── 授权 ──


def _is_super(user: dict) -> bool:
    """超管判定:角色名命中 settings.super_admin_role,或持通配 "*".

    OIDC 下 Glue 只给 super_admin 通配,CD 必须认这个通配;与接口层 require_perm 判据一致.
    local 模式的权限永不含 "*",对既有行为零影响.
    """
    return (user.get("role") or "") == settings.super_admin_role or WILDCARD_PERM in (user.get("permissions") or [])


def can_approve(approval: dict, rule: dict, user: dict) -> bool:
    """审批权限:super_admin(含通配 "*",见 _is_super)或持 cd.deploy.approve 或 ∈ approvers 或 role == approver_role.

    通配与 cd.deploy.approve 同级放行,与接口层 require_perm 同口径.
    """
    role = user.get("role") or ""
    username = user.get("username") or ""
    if _is_super(user):
        return True
    if _APPROVE_PERM in (user.get("permissions") or []):
        return True
    approvers = _parse_csv(rule.get("approvers") or "")
    if approvers and username in approvers:
        return True
    approver_role = (rule.get("approver_role") or "").strip()
    return bool(approver_role and role == approver_role)


def can_cancel(approval: dict, user: dict) -> bool:
    """撤销权限:super_admin(含通配 "*",见 _is_super)或申请人本人;仅 pending/approved(执行前)可撤销."""
    if not _is_super(user) and (user.get("username") or "") != (approval.get("requester") or ""):
        return False
    return approval.get("status") in (PENDING, APPROVED)


def can_execute(approval: dict, user: dict) -> bool:
    """执行权限:仅申请人本人(super_admin 也不例外),且单据已批准待执行."""
    if (user.get("username") or "") != (approval.get("requester") or ""):
        return False
    return approval.get("status") == APPROVED


# ── 审批动作 ──


def _ensure_not_requester(approval: dict, user: dict) -> None:
    """职责分离(四眼原则):任何人(含 super_admin)都不能审批/驳回自己发起的部署单."""
    requester = (approval.get("requester") or "").strip()
    current = (user.get("username") or "").strip()
    if requester and current and requester == current:
        raise AppException(
            "You cannot approve or reject a deployment request submitted by yourself; ask another approver",
            status_code=403,
            error_key="errors.self_approval_forbidden",
        )


def approve(db, approval_id, user: dict) -> dict:
    approval = _get(db, approval_id)
    if not approval:
        raise NotFoundError("Approval request not found", error_key="errors.approval_not_found")
    _ensure_not_requester(approval, user)
    rule = get_rule(db, approval["project"]) or {}
    if not can_approve(approval, rule, user):
        raise AppException(
            "You do not have approval permission (requires cd.deploy.approve, listed approver or matching role)",
            status_code=403,
            error_key="errors.approve_perm_denied",
        )
    ok = _transition(db, approval_id, [PENDING], APPROVED, approver=user.get("username", ""), approved_at=_now())
    if not ok:
        return {
            "success": False,
            "message": "Request already processed",
            "message_key": "approvals.alreadyProcessed",
        }
    sched = (approval.get("scheduled_at") or "").strip()
    _notify_result(db, rule, approval, "approved", approver=user.get("username", ""))
    logger.info(
        "approval %s approved by %s, awaiting requester %s to execute%s",
        approval_id,
        user.get("username", ""),
        approval.get("requester", ""),
        f" (scheduled at {sched})" if sched else "",
    )
    return {
        "success": True,
        "message": (
            "Approved, awaiting requester execution" if not sched else f"Approved; scheduled to auto-execute at {sched}"
        ),
        "message_key": "approvals.approveSuccess" if not sched else "approvals.approveScheduled",
        "message_params": {} if not sched else {"time": sched},
    }


def reject(db, approval_id, user: dict, note: str = "") -> dict:
    approval = _get(db, approval_id)
    if not approval:
        raise NotFoundError("Approval request not found", error_key="errors.approval_not_found")
    _ensure_not_requester(approval, user)
    rule = get_rule(db, approval["project"]) or {}
    if not can_approve(approval, rule, user):
        raise AppException(
            "You do not have approval permission (requires cd.deploy.approve, listed approver or matching role)",
            status_code=403,
            error_key="errors.approve_perm_denied",
        )
    ok = _transition(
        db, approval_id, [PENDING], REJECTED, approver=user.get("username", ""), approve_note=note, approved_at=_now()
    )
    if not ok:
        return {
            "success": False,
            "message": "Request already processed",
            "message_key": "approvals.alreadyProcessed",
        }
    mark_approval_log_terminal(db, approval_id, "rejected")
    _notify_result(db, rule, approval, "rejected", approver=user.get("username", ""), note=note)
    return {
        "success": True,
        "message": "Rejected",
        "message_key": "approvals.rejectSuccess",
    }


def cancel(db, approval_id, user: dict) -> dict:
    approval = get_by_id(db, approval_id)
    if not approval:
        raise NotFoundError("Approval request not found", error_key="errors.approval_not_found")
    is_owner = (user.get("username") or "") == (approval.get("requester") or "")
    is_super = _is_super(user)
    if not is_owner and not is_super:
        raise AppException(
            "Only the requester or a super administrator can cancel this request",
            status_code=403,
            error_key="errors.approval_cancel_perm",
        )
    ok = _transition(db, approval_id, [PENDING, APPROVED], CANCELLED)
    if not ok:
        return {
            "success": False,
            "message": "Only pending or approved requests can be cancelled",
            "message_key": "errors.approval_cancel_not_allowed",
        }
    mark_approval_log_terminal(db, approval_id, "cancelled")
    rule = get_rule(db, approval.get("project") or "") or {}
    _notify_result(db, rule, approval, "cancelled", approver=user.get("username", ""))
    return {
        "success": True,
        "message": "Cancelled",
        "message_key": "approvals.cancelSuccess",
    }


# ── 部署审批闸门(供 deploy / k8s_deploy 路由调用)──


def gate_deploy(
    db, *, project, tag, deploy_type, server_ids, params, requester, for_rollback=False, scheduled_at=""
) -> dict | None:
    """部署审批闸门.返回 None 表示直接执行;否则返回 {'pending': True, 'approval_id', 'scheduled', 'message'}.

    for_rollback=True 时按 require_rollback_approval 规则判断(回滚是否需要审批).
    scheduled_at 由申请人在提交部署时指定(可选定时发布);非法格式抛 ValidationError.
    - 需要审批 → 创建 pending 审批单(定时字段随单写入数据库,批准后到点自动执行).
    - 无需审批但指定了定时 → 直接创建'已批准'定时单(无人工审批人),由后台调度器到点执行,
      定时发布在无审批规则的项目同样生效.
    """
    sched = _parse_scheduled_at(scheduled_at)
    params = dict(params or {})
    targets = resolve_target_servers(db, server_ids, deploy_type)
    if targets:
        server_ids = ",".join(str(row["id"]) for row in targets)
        if deploy_type.startswith("k8s/"):
            params["cluster_id"] = targets[0]["id"]
        else:
            params["server_ids"] = server_ids
    rule = approval_required(db, project, server_ids, for_rollback=for_rollback, deploy_type=deploy_type)
    if not rule and not sched:
        return None
    image = _resolve_display_image(db, project, tag)
    envs = resolve_target_envs(db, server_ids, deploy_type)
    params_json = json.dumps(params, ensure_ascii=False)
    with db.conn() as conn:
        approval_id = create_approval(
            db,
            project=project,
            tag=tag,
            image=image,
            deploy_type=deploy_type,
            envs=envs,
            params_json=params_json,
            requester=requester,
            scheduled_at=sched,
            status=PENDING if rule else APPROVED,
            conn=conn,
        )
        create_pending_deploy_record(
            db,
            deploy_type=deploy_type,
            project=project,
            tag=tag,
            image=image,
            triggered_by=requester,
            deploy_note=str(params.get("deploy_note") or ""),
            params_json=params_json,
            rollback_type=str(params.get("rollback_type") or "manual"),
            approval_id=approval_id,
            conn=conn,
        )
    if rule:
        _notify_request(db, rule, project, tag, requester, envs)
        message = (
            f"Deployment request submitted for approval, scheduled to auto-execute at {sched}"
            if sched
            else "Deployment request submitted for approval"
        )
        return {
            "pending": True,
            "approval_id": approval_id,
            "scheduled": bool(sched),
            "message": message,
            "message_key": "deploy.submitPendingScheduled" if sched else "deploy.submitPending",
            "message_params": {"time": sched} if sched else {},
        }
    return {
        "pending": True,
        "approval_id": approval_id,
        "scheduled": True,
        "message": f"Scheduled release created, will auto-execute at {sched}",
        "message_key": "deploy.scheduledCreatedAt",
        "message_params": {"time": sched},
    }


def _resolve_display_image(db, project: str, tag: str) -> str:
    try:
        repo = CiService(db).resolve_harbor_repo(project)
        if repo:
            return f"{registry_base_url()}/{repo}:{tag}"
    except Exception:
        pass
    return ""


# ── 手动执行:领取 + 执行 + 崩溃恢复 ──


def _enforce_execute_perm(params: dict, user: dict) -> None:
    """按审批单快照复核执行人当前权限.

    回滚快照要求 cd.deploy-manage(与普通部署同口径:super_admin / 通配 "*" / blanket 权限均放行);
    普通部署按 deploy_type 映射子权限(enforce_deploy_perm 同时允许 cd.deploy-manage blanket 与 super_admin).
    """
    if bool(params.get("_rollback")):
        if _is_super(user) or "cd.deploy-manage" in (user.get("permissions") or []):
            return
        raise AppException(
            "No rollback execution permission (requires cd.deploy-manage)",
            status_code=403,
            error_key="errors.approval_execute_perm",
        )

    try:
        enforce_deploy_perm(user, params.get("deploy_type", ""))
    except HTTPException as e:
        raise AppException(
            "The current account no longer has permission to execute this deployment type",
            status_code=e.status_code,
            error_key="errors.approval_execute_perm",
        ) from e


def claim_for_execution(db, approval_id, user: dict) -> tuple[dict, dict]:
    """校验并原子领取审批单(approved → deploying).

    仅单据 requester 本人可领取;领取前实时重建申请人身份并按快照复核权限.
    返回 (审批单, 执行身份).失败抛 NotFoundError/AppException/ConflictError.
    """
    approval = _get(db, approval_id)
    if not approval:
        raise NotFoundError("Approval request not found", error_key="errors.approval_not_found")
    if (approval.get("requester") or "") != (user.get("username") or ""):
        raise AppException(
            "Only the requester can execute this approval request",
            status_code=403,
            error_key="errors.approval_execute_self_only",
        )
    if approval.get("status") != APPROVED:
        raise ConflictError(
            "This approval request is not executable in its current state (only approved requests can run)",
            error_key="errors.approval_not_executable",
        )
    exec_user = load_user_context(db, approval["requester"] or "")
    try:
        params = json.loads(approval.get("params_json") or "{}")
    except (TypeError, ValueError) as e:
        raise ValidationError(
            "Approval execution parameters are corrupted", error_key="errors.approval_params_invalid"
        ) from e
    _enforce_execute_perm(params, exec_user)
    if not _transition(db, approval_id, [APPROVED], DEPLOYING):
        raise ConflictError(
            "Approval request is being executed or its state has changed",
            error_key="errors.approval_not_executable",
        )
    logger.info("approval %s claimed for execution by %s", approval_id, user.get("username", ""))
    return _get(db, approval_id) or approval, exec_user


def run_approval(db, approval_id: int, user: dict, callback=None) -> dict:
    """执行已领取(deploying)审批单的部署/回滚,并按结果推进单据终态.

    必须在 claim_for_execution 成功后调用.返回 execute_from_params 风格
    {'status': ok|failed|busy|cancelled, 'deploy_id', 'output'}:
    busy(项目锁冲突)退回 approved,单据不消耗,可稍后重试.
    """
    row = _get(db, approval_id)
    if not row or row.get("status") != DEPLOYING:
        return {"status": "failed", "deploy_id": 0, "output": "approval status changed before execution"}
    params = json.loads(row.get("params_json") or "{}")
    rollback = bool(params.pop("_rollback", False))
    approval_id_in_params = int(params.pop("_approval_id", 0) or 0)
    if approval_id_in_params and approval_id_in_params != approval_id:
        logger.warning("approval %s snapshot carries mismatched _approval_id=%s", approval_id, approval_id_in_params)
    result = execute_from_params(db, params, user, callback=callback, rollback=rollback, approval_id=approval_id)
    status = result.get("status")
    deploy_id = result.get("deploy_id", 0)
    if status == "ok":
        _transition(db, approval_id, [DEPLOYING], DEPLOYED, deploy_id=deploy_id)
    elif status == "busy":
        _transition(db, approval_id, [DEPLOYING], APPROVED)
        try:
            reset_pending_deploy_record(db, approval_id)
        except Exception:
            logger.warning("approval %s: reset pending deploy record failed on busy", approval_id, exc_info=True)
    elif status == "cancelled":
        _transition(db, approval_id, [DEPLOYING], CANCELLED)
    else:
        _transition(db, approval_id, [DEPLOYING], FAILED, deploy_id=deploy_id)
    return result


def _converge_terminal_approvals(db) -> tuple[int, int]:
    """按关联部署记录终态收敛 deploying 审批单,返回 (deployed, failed) 数量."""
    with db.conn() as conn:
        cur = conn.execute(
            "UPDATE cd_approvals SET status=?, updated_at=?, deploy_id=("
            "SELECT id FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='ok' ORDER BY id DESC LIMIT 1) "
            "WHERE status=? "
            "AND NOT EXISTS (SELECT 1 FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='running') "
            "AND id IN (SELECT approval_id FROM cd_deploy_logs WHERE approval_id>0 AND status='ok')",
            (DEPLOYED, _now(), DEPLOYING),
        )
        converged_deployed = getattr(cur, "rowcount", 0) or 0
        cur = conn.execute(
            "UPDATE cd_approvals SET status=?, updated_at=?, deploy_id=("
            "SELECT id FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='failed' ORDER BY id DESC LIMIT 1) "
            "WHERE status=? "
            "AND NOT EXISTS (SELECT 1 FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='running') "
            "AND id IN (SELECT approval_id FROM cd_deploy_logs WHERE approval_id>0 AND status='failed')",
            (FAILED, _now(), DEPLOYING),
        )
        converged_failed = getattr(cur, "rowcount", 0) or 0
    return converged_deployed, converged_failed


def recover_on_startup(db):
    """进程重启恢复:清僵尸 running 部署锁 + deploying 审批单收敛/回退.

    - 关联部署记录已终态(ok/failed)→ 审批单收敛到对应终态(deployed/failed,含 deploy_id 回填),
      覆盖"部署记录已写终态但审批单还没更新"的崩溃窗口;
    - 其余(部署记录已被标记 interrupted)→ 审批单退回 approved 等待申请人重跑,
      interrupted 行退回 pending 以便申请人重新执行时能再次领取.
    """
    from backend.deploy_run import recover_stale_running

    recovered_logs = recover_stale_running(db)
    converged_deployed, converged_failed = _converge_terminal_approvals(db)
    with db.conn() as conn:
        cur = conn.execute(
            "UPDATE cd_approvals SET status=?, updated_at=? WHERE status=? "
            "AND NOT EXISTS (SELECT 1 FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='running')",
            (APPROVED, _now(), DEPLOYING),
        )
        recovered_approvals = getattr(cur, "rowcount", 0) or 0
        conn.execute(
            "UPDATE cd_deploy_logs SET status='pending', lock_key=NULL WHERE approval_id>0 AND status='interrupted'"
        )
    if recovered_logs or recovered_approvals or converged_deployed or converged_failed:
        logger.info(
            "startup recovery: interrupted_deploys=%s, approvals_reset_to_approved=%s, "
            "approvals_converged_deployed=%s, approvals_converged_failed=%s",
            recovered_logs,
            recovered_approvals,
            converged_deployed,
            converged_failed,
        )


def recover_terminal_approvals(db):
    """定时巡检:清僵尸锁 + 收敛/回退崩溃单据,不碰活跃执行."""
    from backend.deploy_run import recover_stale_running

    recovered_logs = recover_stale_running(db)
    converged_deployed, converged_failed = _converge_terminal_approvals(db)
    with db.conn() as conn:
        cur = conn.execute(
            "UPDATE cd_approvals SET status=?, updated_at=? WHERE status=? "
            "AND EXISTS (SELECT 1 FROM cd_deploy_logs WHERE approval_id=cd_approvals.id AND status='interrupted')",
            (APPROVED, _now(), DEPLOYING),
        )
        recovered_approvals = getattr(cur, "rowcount", 0) or 0
        conn.execute(
            "UPDATE cd_deploy_logs SET status='pending', lock_key=NULL WHERE approval_id>0 AND status='interrupted'"
        )
    if recovered_logs or recovered_approvals or converged_deployed or converged_failed:
        logger.info(
            "terminal recovery: interrupted_deploys=%s, approvals_reset_to_approved=%s, "
            "approvals_converged_deployed=%s, approvals_converged_failed=%s",
            recovered_logs,
            recovered_approvals,
            converged_deployed,
            converged_failed,
        )


# ── 菜单红点计数(与 bot 通知互补的站内提醒)──


def count_todo(db, user: dict) -> dict:
    """侧边栏审批菜单红点计数.

    - to_approve:pending 且当前用户可审批(can_approve 同口径),
      排除本人发起的单(四眼原则,自己的单不能自己审批);
    - to_execute:本人发起,已批准待执行(申请人手动执行模型下的行动项).

    轻量:pending 一次查询(LIMIT 200 上限)+ 待执行一次 count + 一次规则列表,内存判定.
    """
    username = (user or {}).get("username") or ""
    with db.conn() as conn:
        row = conn.execute(
            "SELECT count(*) AS c FROM cd_approvals WHERE status=? AND requester=?",
            (APPROVED, username),
        ).fetchone()
        to_execute = row["c"] if row else 0
        pending = conn.execute(
            "SELECT project, requester FROM cd_approvals WHERE status=? ORDER BY id DESC LIMIT 200",
            (PENDING,),
        ).fetchall()
    rules = list_all_rules(db)
    to_approve = 0
    for p in pending:
        if (p.get("requester") or "") == username:
            continue
        rule = match_rule(rules, p.get("project") or "") or {}
        if can_approve(dict(p), rule, user):
            to_approve += 1
    return {"to_approve": to_approve, "to_execute": to_execute}


# ── 通知 ──


def _notify_request(db, rule, project, tag, requester, envs):
    bot_id = rule.get("notify_bot_id") or 0
    if not bot_id:
        return
    lang = bot_lang(db, bot_id)
    env_label = ", ".join(sorted(envs)) or ("全部" if lang == "zh" else "all")
    if lang == "zh":
        msg = f"[审批请求] {project} 部署 {tag} 待审批\n申请人: {requester}\n环境: {env_label}"
    else:
        msg = f"[Approval Request] {project} deploy {tag} pending\nRequester: {requester}\nEnvs: {env_label}"
    notify_approval(db, bot_id, msg)


def _notify_result(db, rule, approval, result, approver="", note=""):
    bot_id = rule.get("notify_bot_id") or 0
    if not bot_id:
        return
    lang = bot_lang(db, bot_id)
    project = approval.get("project", "")
    tag = approval.get("tag", "")
    if lang == "zh":
        if result == "approved":
            msg = f"[审批通过] {project} {tag} 已批准，待申请人执行部署\n审批人: {approver}"
        elif result == "rejected":
            msg = f"[审批驳回] {project} {tag} 已驳回\n审批人: {approver}\n备注: {note or '无'}"
        else:
            msg = f"[审批撤销] {project} {tag} 已撤销\n操作人: {approver}"
    else:
        if result == "approved":
            msg = f"[Approval Approved] {project} {tag} approved, pending deployment by the requester\nApprover: {approver}"
        elif result == "rejected":
            msg = f"[Approval Rejected] {project} {tag} rejected\nApprover: {approver}\nNote: {note or 'none'}"
        else:
            msg = f"[Approval Cancelled] {project} {tag} cancelled\nOperator: {approver}"
    notify_approval(db, bot_id, msg)


# ── 定时发布调度器 ──
# 到点以申请人身份自动执行已批准的定时单据:claim_for_execution 内部实时重建
# 申请人身份并按快照复核权限,审计链(谁申请/谁批/谁执行)与手动执行完全一致.

_SCHED_POLL_INTERVAL = 30  # 秒
_sched_runner = None
_sched_stop = threading.Event()


def run_due_scheduled(db) -> int:
    """执行所有到点的定时审批单(approved 且 scheduled_at <= now).返回成功执行数(status=ok).

    每单独立隔离:
    - ConflictError(项目锁占用/并发领取)→ 保留定时,下一轮重试;
    - 权限缺失/账号被删等永久性失败 → 清空 scheduled_at(单据保持 approved,
      申请人可手动执行),不再每轮重试;
    - 意外异常(领取成功但执行抛异常)→ 单据退回 approved 并释放项目锁.
    """
    now = _now()
    with db.conn() as conn:
        rows = conn.execute(
            "SELECT id, requester FROM cd_approvals "
            "WHERE status=? AND scheduled_at != '' AND scheduled_at <= ? ORDER BY scheduled_at",
            (APPROVED, now),
        ).fetchall()

    executed = 0
    for row in rows:
        aid = row["id"]
        requester = row["requester"] or ""
        try:
            _, exec_user = claim_for_execution(db, aid, {"username": requester})
            result = run_approval(db, aid, exec_user)
            if result.get("status") == "ok":
                executed += 1
            logger.info(
                "scheduled approval %s executed for requester %s (status=%s)",
                aid,
                requester,
                result.get("status"),
            )
        except ConflictError:
            logger.info("scheduled approval %s busy, will retry next tick", aid)
        except (AppException, NotFoundError) as e:
            logger.warning("scheduled approval %s cannot execute (%s), clearing schedule", aid, e)
            with db.conn() as conn:
                conn.execute(
                    "UPDATE cd_approvals SET scheduled_at='', updated_at=? WHERE id=? AND status=?",
                    (_now(), aid, APPROVED),
                )
        except Exception:
            logger.exception("scheduled approval %s execution failed unexpectedly", aid)
            with suppress(Exception):
                _transition(db, aid, [DEPLOYING], APPROVED)
            with suppress(Exception):
                reset_pending_deploy_record(db, aid)
    return executed


def _sched_run_loop():
    from backend.database import Database
    from backend.dlock import acquire, release

    while not _sched_stop.is_set():
        try:
            if acquire(Database(), "scheduled_executor", ttl_seconds=120):
                try:
                    db = Database()
                    run_due_scheduled(db)
                    recover_terminal_approvals(db)
                finally:
                    release(Database(), "scheduled_executor")
        except Exception:
            logger.exception("scheduled executor loop error")
        _sched_stop.wait(_SCHED_POLL_INTERVAL)


def start_scheduled_executor():
    """启动定时发布调度器后台线程(幂等)."""
    global _sched_runner
    if _sched_runner and _sched_runner.is_alive():
        return
    _sched_stop.clear()
    _sched_runner = threading.Thread(target=_sched_run_loop, daemon=True)
    _sched_runner.start()
    logger.info("scheduled deploy executor started (interval=%ss)", _SCHED_POLL_INTERVAL)


def stop_scheduled_executor():
    """停止定时发布调度器后台线程."""
    _sched_stop.set()
    if _sched_runner:
        _sched_runner.join(timeout=5)
