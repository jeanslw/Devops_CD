"""K8S 部署执行核心 - 供路由与审批/回滚执行器共用.

包含:
- K8sDeployRequest 请求模型
- 集群 / 镜像解析
- 部署核心流程(并发锁 + running 记录 + 取消 + 耗时 + 参数快照)
- 通知
"""

import json
import logging
import time

from pydantic import BaseModel

from backend.config import settings
from backend.crypto import decrypt_strict, DecryptError
from backend.deploy_run import (
    DeployCancelled,
    cancel_checker_for,
    clear_cancel_checker,
    claim_pending_deploy_record,
    deploy_run_manager,
    find_running_deploy,
    finish_deploy_record,
    set_cancel_checker,
    start_deploy_record,
)
from backend.deployers.base import InvalidTag, validate_tag
from backend.deployers.registry import deployer_registry
from backend.exceptions import AppException, NotFoundError, ValidationError
from backend.services.ci_service import CiService
from backend.services.notification import notify_deploy
from backend.services.registry_provider import (
    RegistryConfigError,
    registry_base_url,
    resolve_artifact_digest,
)

logger = logging.getLogger(__name__)


class K8sDeployRequest(BaseModel):
    project: str
    tag: str
    cd_type: str = "kubectl"
    cluster_id: int = 0
    path: str = ""
    api_url: str = ""
    k8s_ns: str = ""
    image_mode: str = ""
    container: str = ""
    target_app: str = ""
    k8s_deploy: str = ""
    flux_kind: str = ""
    helm_repo_key: str = ""
    helm_tag_key: str = ""
    use_digest: bool = False
    stop_mode: str = ""
    deploy_note: str = ""
    scheduled_at: str = ""
    bot_id: int = 0
    lang: str = "en"


def _resolve_cluster(db, req) -> tuple[str, int, str, str, str]:
    """解析集群信息,返回 (host, port, user, pwd, ssh_key) 或抛异常"""
    if req.cluster_id:
        with db.conn() as conn:
            srv = conn.execute("SELECT * FROM cd_servers WHERE id=?", (req.cluster_id,)).fetchone()
        if not srv:
            raise NotFoundError("Cluster not found", error_key="errors.cluster_not_found")
        host = str(srv["host"])
        port = int(srv["port"])
        user = str(srv["user"])
        try:
            pwd = decrypt_strict(srv["password"] or "")
            ssh_key = decrypt_strict(srv["ssh_key"] or "")
        except DecryptError as e:
            raise AppException(
                f"Failed to decrypt credentials for cluster '{srv['name']}': check the password/key and SECRET_KEY: {e}",
                status_code=500,
                error_key=getattr(e, "error_key", "errors.decrypt_failed"),
                error_params=getattr(e, "error_params", None),
            ) from e
        return host, port, user, pwd, ssh_key
    raise ValidationError("Please select a target cluster", error_key="errors.select_cluster")


def _resolve_image(db, req):
    """解析镜像地址,返回 (image, project_key, project_short, digest) 或抛异常"""
    svc = CiService(db)
    harbor_repo = svc.resolve_harbor_repo(req.project)
    if not harbor_repo:
        raise ValidationError(
            f"Project '{req.project}' has no registry_repository configured",
            error_key="errors.no_harbor_repo",
            error_params={"project": req.project},
        )
    try:
        registry = registry_base_url()
    except RegistryConfigError as e:
        # 仓库地址缺失:按参数校验失败返回(error_key=None → 前端展示 message)
        raise ValidationError(str(e), error_key=None) from e
    use_digest = bool(getattr(req, "use_digest", False))
    digest = resolve_artifact_digest(harbor_repo, req.tag) if use_digest else ""
    if use_digest:
        if req.cd_type != "kubectl":
            raise ValidationError(
                "Digest pinning currently supports kubectl mode only; Helm/Argo/Flux use different image parameters",
                error_key="errors.digest_mode_unsupported",
            )
        if not digest:
            raise ValidationError(
                f"Could not resolve the digest for tag '{req.tag}' (registry not synced or unreachable); cannot deploy by digest",
                error_key="errors.digest_unresolved",
                error_params={"tag": req.tag},
            )
        image = f"{registry}/{harbor_repo}@{digest}"
    else:
        image = f"{registry}/{harbor_repo}:{req.tag}"
    project_key = svc.resolve_project_key(req.project) or req.project
    project_short = project_key.split("/")[-1]
    return image, project_key, project_short, digest


def _deploy_k8s_core(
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
    callback=None,
    rollback=False,
    approval_id=0,
    artifact_digest="",
):
    """执行 K8S 部署核心流程:并发锁 + running 记录 + 取消 + 耗时 + 参数快照"""
    # ── tag 白名单(同步/流式/审批重放/回滚重放的统一收口)──
    try:
        validate_tag(req.tag)
    except InvalidTag as e:
        raise ValidationError(str(e), error_key="errors.deploy_validation") from e

    # ── kubectl 参数校验:set image 必须有容器名,apply 必须有 YAML 路径 ──
    # 回滚走 rollout undo,不依赖这两项,跳过校验以兼容历史参数快照.
    if req.cd_type == "kubectl" and not rollback:
        mode = (req.image_mode or "").strip().lower()
        if mode not in ("apply", "setimage"):
            mode = "apply" if req.path else "setimage"
        if mode == "setimage" and not (req.container or "").strip():
            raise ValidationError(
                "set image mode requires a container name", error_key="errors.setimage_container_required"
            )
        if mode == "apply" and not req.path:
            raise ValidationError("YAML apply mode requires a YAML path or URL", error_key="errors.yaml_path_required")
        if mode == "apply" and getattr(req, "use_digest", False):
            raise ValidationError(
                "Digest pinning supports set image mode only; YAML apply image placeholders cannot carry a digest",
                error_key="errors.digest_apply_unsupported",
            )

    # ── Flux 参数校验:资源名必填,不再按镜像名扫描猜测目标 ──
    if req.cd_type == "fluxcd" and not rollback:
        if not (req.target_app or "").strip():
            raise ValidationError(
                "Flux deployment requires a resource name (HelmRelease / Kustomization metadata.name)",
                error_key="errors.flux_resource_required",
            )
        if (req.flux_kind or "").strip().lower() not in ("", "helmrelease", "kustomization"):
            raise ValidationError(
                "Flux resource kind must be helmrelease or kustomization",
                error_key="errors.flux_kind_invalid",
            )

    # ── 并发锁:同一项目同时只允许一个进行中部署 ──
    running = find_running_deploy(db, project_key)
    if running:
        raise ValidationError(
            f"Project '{project_key}' already has a deployment in progress (deploy #{running['deploy_id']}); wait or cancel it first",
            error_key="errors.deploy_busy",
        )

    deployer = deployer_registry.create(f"k8s/{req.cd_type}")
    if deployer is None:
        raise ValidationError(f"Unsupported CD type: {req.cd_type}", error_key="errors.unsupported_cd_type")

    deploy_type = f"k8s/{req.cd_type}"
    # 参数快照(含 deploy_type 路由判别),供回滚重放
    params_json = json.dumps({"deploy_type": deploy_type, **req.model_dump()}, ensure_ascii=False)
    # 经审批单执行:复用申请阶段的 pending 记录(无记录时回退新建)
    try:
        deploy_id = claim_pending_deploy_record(db, project=project_key, approval_id=int(approval_id or 0))
        if not deploy_id:
            deploy_id = start_deploy_record(
                db,
                deploy_type=deploy_type,
                project=project_key,
                tag=req.tag,
                image=image,
                triggered_by=user.get("username", ""),
                deploy_note=req.deploy_note,
                target=host,
                params_json=params_json,
                approval_id=int(approval_id or 0),
                artifact_digest=artifact_digest,
            )
    except ValueError as e:
        raise ValidationError(str(e), error_key="errors.deploy_busy") from e
    deploy_run_manager.register(deploy_id)
    set_cancel_checker(cancel_checker_for(db, deploy_id))
    started = time.time()

    try:
        if rollback:
            result = deployer.rollback(req, project_short, host, port, user_srv, pwd, ssh_key, callback=callback)
        else:
            result = deployer.deploy(req, image, project_short, host, port, user_srv, pwd, ssh_key, callback=callback)
        ok = bool(result.get("success"))
        status = "ok" if ok else "failed"
        duration_ms = int((time.time() - started) * 1000)
        # 原生回滚执行后才知道实际回滚目标(如 ArgoCD history id + revision),写入说明列
        note = None
        summary = result.get("rollback_summary")
        if rollback and summary:
            existing_note = (req.deploy_note or "").strip()
            note = f"{summary} {existing_note}".strip()
        finish_deploy_record(
            db,
            deploy_id,
            status=status,
            target=host,
            output=result.get("output", "") or "",
            duration_ms=duration_ms,
            stage_times=[{"host": host, "status": status, "duration_ms": duration_ms}],
            note=note,
            project=project_key,
        )
        result["deploy_id"] = deploy_id
        return result
    except DeployCancelled:
        duration_ms = int((time.time() - started) * 1000)
        finish_deploy_record(
            db,
            deploy_id,
            status="terminated",
            target=host,
            output="Deployment cancelled by user",
            duration_ms=duration_ms,
            stage_times=[{"host": host, "status": "terminated", "duration_ms": duration_ms}],
            project=project_key,
        )
        return {"success": False, "output": "Deployment cancelled by user", "cancelled": True, "deploy_id": deploy_id}
    except Exception as e:
        logger.error("K8s deploy core failed", exc_info=e)
        duration_ms = int((time.time() - started) * 1000)
        finish_deploy_record(
            db,
            deploy_id,
            status="failed",
            target=host,
            output=str(e)[: settings.log_truncate_chars],
            duration_ms=duration_ms,
            stage_times=[{"host": host, "status": "failed", "duration_ms": duration_ms}],
            project=project_key,
        )
        raise
    finally:
        deploy_run_manager.unregister(deploy_id)
        clear_cancel_checker()


def _notify_k8s(db, bot_id, tag, project_key, host, cd_type, image, ok, lang="en"):
    status = "✅ Success" if ok else "❌ Failed"
    notify_deploy(db, bot_id, tag, project_key, image, status, cd_type, [f"k8s[{host}]"], lang=lang)
