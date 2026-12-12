"""CI 构建管理路由 - 代理 CI API,CD 前端统一入口"""

import logging
import traceback

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from backend.auth import require_perm
from backend.exceptions import ServiceUnavailableError
from backend.models import BuildTriggerRequest
from backend.services.ci_client import CiClientError, get_ci_client
from backend.services.ci_service import invalidate_projects_cache

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ci", tags=["ci-build"])


def _client():
    """获取 CI 客户端,未配置时返回明确错误"""
    try:
        return get_ci_client()
    except CiClientError as e:
        logger.error("CI client unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e


# ── 项目列表 ──
@router.get("/projects")
def list_projects(_user: str = Depends(require_perm("cd.build-manage"))):
    """获取 CI 项目列表 → CI GET /api/build/jobs/list"""
    try:
        return _client().list_projects()
    except CiClientError as e:
        logger.error("CI service unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e


@router.get("/projects/{project:path}/builds")
def get_builds(project: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取项目构建历史 → CI GET /api/build/{path}/pipelines.custom_push 项目同走该接口."""
    try:
        return _client().get_builds(project)
    except CiClientError as e:
        logger.error("CI service unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e
    except Exception as e:
        tb = traceback.format_exc()
        print(f"[ci_build get_builds] {tb}", flush=True)
        raise ServiceUnavailableError(f"{type(e).__name__}: {e}", error_key="errors.ci_service_unavailable") from e


# ── 触发构建 ──
@router.post("/projects/{project:path}/build")
def trigger_build(project: str, req: BuildTriggerRequest, _user: dict = Depends(require_perm("ci.trigger"))):
    """触发一次构建 → CI POST /api/build/{path}/trigger.
    ref 仅 GitLab CI 模式必填;Jenkins 模式可省略."""
    try:
        ref = req.ref or ""
        variables = req.variables or None
        result = _client().trigger_build(project, ref, variables)
        # 使首页项目列表缓存(30s)中的 latest_tag / latest_pipeline 立即失效
        invalidate_projects_cache()
        return result
    except CiClientError as e:
        raise ServiceUnavailableError(f"CI trigger failed: {e}", error_key="errors.ci_trigger_failed") from e


# ── 构建日志 ──
@router.get("/projects/{project:path}/builds/{id}/log")
def get_build_log(project: str, id: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取构建日志 → CI GET /api/build/{path}/logs/{id}(id=job id)"""
    try:
        log = _client().get_build_log(project, id)
        return PlainTextResponse(log)
    except CiClientError as e:
        raise ServiceUnavailableError(f"CI log fetch failed: {e}", error_key="errors.ci_log_failed") from e


# ── 流水线日志(Gitea 专属:run id → 全部 job 日志拼接)──
@router.get("/projects/{project:path}/builds/{id}/pipeline-log")
def get_pipeline_log(project: str, id: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取流水线日志 → CI GET /api/build/{path}/pipelines/{id}/logs(id=run id)"""
    try:
        log = _client().get_pipeline_log(project, id)
        return PlainTextResponse(log)
    except CiClientError as e:
        raise ServiceUnavailableError(f"CI log fetch failed: {e}", error_key="errors.ci_log_failed") from e


# ── 构建变量 ──
@router.get("/projects/{project:path}/variables")
def get_variables(project: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取项目构建变量 → CI GET /api/build/{path}/variables"""
    try:
        return _client().get_variables(project)
    except CiClientError as e:
        logger.error("CI service unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e


# ── 分支列表 ──
@router.get("/projects/{project:path}/branches")
def get_branches(project: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取项目分支列表 → CI GET /api/build/{path}/branches(返回纯字符串数组)

    保留给旧前端 / 排障用;构建页的 ref 下拉改用 /refs(分支 + Tag).
    """
    try:
        return _client().get_branches(project)
    except CiClientError as e:
        logger.error("CI service unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e


# ── ref 候选值(分支 + Tag)──
@router.get("/projects/{project:path}/refs")
def get_refs(project: str, _user: str = Depends(require_perm("cd.build-manage"))):
    """获取项目 ref 候选值 → CI GET /api/git/{path}/refs(返回 {"branches": [...], "tags": [...]}).

    构建页的 ref 下拉据此渲染"分支 / Tag"两组(名称可能重名,故前端用 optgroup 分组);
    Glue 版本过旧(无该路由)时 ci_client 自动回退 /api/build/{path}/branches(tags 为空).
    """
    try:
        return _client().get_refs(project)
    except CiClientError as e:
        logger.error("CI service unavailable", exc_info=e)
        raise ServiceUnavailableError(
            "CI service unavailable. Please contact the administrator", error_key="errors.ci_service_unavailable"
        ) from e


# ── 重试 Pipeline(仅 GitLab CI)──
@router.post("/projects/{project:path}/builds/{id}/retry")
def retry_pipeline(project: str, id: str, _user: dict = Depends(require_perm("ci.trigger"))):
    """重试 Pipeline → CI POST /api/build/{path}/pipelines/{id}/retry"""
    try:
        result = _client().retry_pipeline(project, id)
        invalidate_projects_cache()
        return result
    except CiClientError as e:
        raise ServiceUnavailableError(f"CI retry failed: {e}", error_key="errors.ci_retry_failed") from e


# ── 取消 Pipeline(仅 GitLab CI)──
@router.post("/projects/{project:path}/builds/{id}/cancel")
def cancel_pipeline(project: str, id: str, _user: dict = Depends(require_perm("ci.trigger"))):
    """取消 Pipeline → CI POST /api/build/{path}/pipelines/{id}/cancel"""
    try:
        result = _client().cancel_pipeline(project, id)
        invalidate_projects_cache()
        return result
    except CiClientError as e:
        raise ServiceUnavailableError(f"CI cancel failed: {e}", error_key="errors.ci_cancel_failed") from e


# ── 健康检查 ──
@router.get("/health")
def ci_health(_user: str = Depends(require_perm("cd.build-manage"))):
    """检查 CI 服务连通性"""
    try:
        _client().list_projects()
        return {"status": "ok", "message": "CI service connection OK", "message_key": "ci.connectionOk"}
    except CiClientError as e:
        logger.error("CI health check failed", exc_info=e)
        return {
            "status": "error",
            "message": "CI service connection failed. Please contact the administrator.",
            "message_key": "ci.connectionFailed",
        }
