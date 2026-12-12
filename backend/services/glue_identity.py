"""Glue 身份与权限客户端 + 进程内 TTL 缓存 + 惰性复核

OIDC 模式下 CD 在请求路径上不读任何共享表:
  · 身份(role / systems / status)来自 GET /api/rbac/users/{username}
  · 权限(perm_key)来自 GET /api/rbac/roles/{role}/permissions
其余判据都来自自有 cd_* 表.缓存只存进程内(单进程 uvicorn:不写数据库,零 DDL).
"""

import logging
import threading
import time
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from backend.config import settings
from backend.exceptions import AppException

logger = logging.getLogger("glue_identity")

_USERS_PATH = "/api/rbac/users/{username}"
_ROLE_PERMS_PATH = "/api/rbac/roles/{role}/permissions"
_HTTP_TIMEOUT = 10
_WARN_INTERVAL = 60

_USERNAME_MAX_LEN = 128


class GlueIdentityError(AppException):
    """Glue 身份/权限不可用.

    error_key 直接下发到前端(回登录页时按 errors.* 翻译):
      · errors.identity_unavailable -- 账号已消失 / 角色悬空(明确否定,fail-closed)
      · errors.service_unavailable   -- Glue 不可达且超出软失败窗口
    """


class _GlueUnavailable(Exception):
    """内部信号:Glue 不可达 / 返回非 2xx 的**暂时性**错误(可进软失败窗口).

    与 GlueIdentityError 的区别是'暂时 vs 明确':网络抖动与 5xx 属于前者,
    账号 404 / 角色 404 属于后者 -- 后者永远不软失败.
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# ── 进程内状态(键为 username / role)──

_lock = threading.RLock()
_identity_cache: dict[str, dict] = {}
_perm_cache: dict[str, dict] = {}
_role_negative: dict[str, float] = {}
_last_warn: dict[str, float] = {}

_session = requests.Session()
_retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
_session.mount("http://", HTTPAdapter(max_retries=_retry))
_session.mount("https://", HTTPAdapter(max_retries=_retry))


def _warn_throttled(key: str, message: str, *args: Any) -> None:
    """按 key 限流地打 WARN:同一问题在一个窗口内只留一条日志."""
    with _lock:
        now = time.time()
        if now - _last_warn.get(key, 0.0) < _WARN_INTERVAL:
            return
        _last_warn[key] = now
    logger.warning(message, *args)


def _glue_get(path: str) -> tuple[int, Any]:
    """GET Glue(Bearer dg_ 服务 token).

    硬约束:**不加 ?format=json**(加了响应会被包成 {"data":...}),
    **不解析 message** 判错(message 是已翻译文本,不是稳定 key) -- 调用方只看状态码.
    """
    base = (settings.ci_api_url or "").rstrip("/")
    if not base:
        raise _GlueUnavailable("CI_API_URL is not configured; oidc mode requires a Glue address as identity source")
    if not settings.ci_api_token:
        raise _GlueUnavailable("CI_API_TOKEN is not configured; all Glue calls in oidc mode use the dg_ service token")
    try:
        resp = _session.get(
            f"{base}{path}",
            headers={"Authorization": f"Bearer {settings.ci_api_token}"},
            timeout=_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise _GlueUnavailable(f"Glue unreachable: {exc}") from exc
    if resp.status_code != 200:
        return resp.status_code, None
    try:
        return 200, resp.json()
    except ValueError as exc:
        raise _GlueUnavailable("Glue response is not valid JSON") from exc


# ── 角色权限 ──


def role_permissions(role: str) -> list[str]:
    """取角色的权限清单(按角色缓存,窗口 = OIDC_REVALIDATE_SECONDS).

    · 404 即 fail-closed(GlueIdentityError):角色名写错 / 角色行被删,不是'没有权限';
      同时写负缓存(窗口内不再打 Glue)并打一条含角色名的限流 WARN,便于定位'角色悬空';
      `super_admin` 由 Glue 返回 ["*"],CD 侧按通配放行.
    · 200 但 permissions 为空数组 即 真实事实(角色存在但零权限)即 正常返回 [],由调用方按 deny 处理.
    · 非 200/404 即 暂时性失败(_GlueUnavailable),交给软失败窗口.
    """
    role = (role or "").strip()
    if not role:
        return []

    now = time.time()
    window = max(settings.oidc_revalidate_seconds, 1)
    with _lock:
        cached = _perm_cache.get(role)
        if cached and now - cached["checked_at"] < window:
            return list(cached["permissions"])
        if _role_negative.get(role, 0.0) > now:
            raise GlueIdentityError(
                f"Role {role!r} does not exist (404 negative cache, window {window}s)",
                status_code=401,
                error_key="errors.identity_unavailable",
            )

    code, body = _glue_get(_ROLE_PERMS_PATH.format(role=quote(role, safe="")))
    if code == 404:
        with _lock:
            _role_negative[role] = time.time() + window
        _warn_throttled(
            f"role404:{role}",
            "Glue role-permissions endpoint returned 404: role %r is absent from the roles table; "
            "rejecting (fail-closed). Recovers automatically within %ss after the role row is restored",
            role,
            window,
        )
        raise GlueIdentityError(
            f"Role {role!r} does not exist: identity unavailable (ask an administrator to check the Glue role configuration)",
            status_code=401,
            error_key="errors.identity_unavailable",
        )
    if code != 200:
        raise _GlueUnavailable(f"Role-permissions endpoint returned HTTP {code}")
    perms = body.get("permissions") if isinstance(body, dict) else None
    if not isinstance(perms, list):
        raise _GlueUnavailable("Role-permissions response has an unexpected shape (missing permissions array)")
    resolved = [str(p) for p in perms]
    with _lock:
        _perm_cache[role] = {"permissions": resolved, "checked_at": time.time()}
        _role_negative.pop(role, None)
    return list(resolved)


# ── 身份 ──


def _fetch_identity(username: str) -> dict:
    """GET /api/rbac/users/{username} → {username, role, systems, status}.

    · username 先 strip().lower()(Glue 侧 strtolower 归一);
    · role 原样透传(不 lower);
    · 404 即 身份已消失(明确否定,与角色 404 同等对待).
    """
    code, body = _glue_get(_USERS_PATH.format(username=quote(username, safe="")))
    if code == 404:
        raise GlueIdentityError(
            f"Account {username!r} does not exist in Glue (it may have been deleted)",
            status_code=401,
            error_key="errors.identity_unavailable",
        )
    if code != 200:
        raise _GlueUnavailable(f"User endpoint returned HTTP {code}")
    if not isinstance(body, dict):
        raise _GlueUnavailable(
            "User endpoint response has an unexpected shape (expected a bare object without a data wrapper)"
        )
    return {
        "username": str(body.get("username") or username).strip().lower(),
        "role": body.get("role") or "",
        "systems": body.get("systems"),
        "status": body.get("status"),
    }


def _soft_fail_or_raise(key: str, cached: dict | None, exc: _GlueUnavailable) -> dict:
    """Glue 不可达时的统一策略:软失败窗口内用 last-known-good 放行,否则 fail-closed.

    窗口以 last_ok_at 计(= 上次**成功**复核的时间),所以窗口不会被失败请求无限续期;
    OIDC_STALE_GRACE_SECONDS=0 表示立即 fail-closed.
    """
    grace = settings.oidc_stale_grace_seconds
    if cached and cached["usable"] and grace > 0 and time.time() - cached["last_ok_at"] <= grace:
        _warn_throttled(
            f"softfail:{key}",
            "Glue unreachable: account %r is using its last-known-good identity within the soft-fail window (%ss) (%s)",
            key,
            grace,
            exc.message,
        )
        return dict(cached)
    raise GlueIdentityError(
        f"Glue unreachable beyond the soft-fail window; access denied: {exc.message}",
        status_code=503,
        error_key="errors.service_unavailable",
    ) from exc


def get_identity(username: str, *, force: bool = False) -> dict:
    """取账号身份 + 权限(带惰性复核缓存).返回:

        {username, role, systems, status, permissions, usable, checked_at, last_ok_at}

    · 窗口内命中(< OIDC_REVALIDATE_SECONDS)即 零 Glue 调用,直接放行;
    · 超窗口 即 复核 /api/rbac/users/{username} + 刷新该角色权限:
      身份 1 次调用/账号/窗口,权限按角色缓存,N 个同角色用户每窗口共摊 1 次;
    · 复核发现 status=0 / systems 不含 cd 即 由调用方判拒并删会话行;
      本函数只负责'身份事实',不做准入判断.
    """
    key = (username or "").strip().lower()
    if not key or len(key) > _USERNAME_MAX_LEN:
        raise GlueIdentityError("Invalid username", status_code=401, error_key="errors.identity_unavailable")

    now = time.time()
    window = max(settings.oidc_revalidate_seconds, 1)
    with _lock:
        cached = dict(_identity_cache[key]) if key in _identity_cache else None

    if cached is not None and not force and now - cached["checked_at"] < window:
        if cached["usable"]:
            return cached
        raise GlueIdentityError(
            f"Identity for account {key!r} is currently unavailable (dangling role; see WARN logs)",
            status_code=401,
            error_key="errors.identity_unavailable",
        )

    try:
        ident = _fetch_identity(key)
    except GlueIdentityError:
        invalidate(key)
        raise
    except _GlueUnavailable as exc:
        return _soft_fail_or_raise(key, cached, exc)

    try:
        permissions = role_permissions(ident["role"])
    except GlueIdentityError:
        with _lock:
            _identity_cache[key] = {
                **ident,
                "permissions": None,
                "usable": False,
                "checked_at": now,
                "last_ok_at": (cached or {}).get("last_ok_at", 0.0),
            }
        raise
    except _GlueUnavailable as exc:
        return _soft_fail_or_raise(key, cached, exc)

    now = time.time()
    entry = {**ident, "permissions": permissions, "usable": True, "checked_at": now, "last_ok_at": now}
    with _lock:
        _identity_cache[key] = entry
    return dict(entry)


def invalidate(username: str) -> None:
    """丢弃某账号的身份缓存(账号被删 / 需要立即重查时用)."""
    with _lock:
        _identity_cache.pop((username or "").strip().lower(), None)


def reset_cache() -> None:
    """清空全部进程内缓存(登出批量失效 / 测试用)."""
    with _lock:
        _identity_cache.clear()
        _perm_cache.clear()
        _role_negative.clear()
        _last_warn.clear()
