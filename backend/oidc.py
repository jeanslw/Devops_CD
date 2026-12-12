"""OIDC 客户端(BFF 机密客户端):discovery,JWKS,authorize URL 组装,token 兑换 + id_token 验签.

id_token 只用于确定 username;role / systems / status 以 Glue 的 /api/rbac 端点为准.
"""

import base64
import json
import logging
import threading
import time
from typing import Any
from urllib.parse import urlencode

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from backend.config import settings
from backend.exceptions import AppException

logger = logging.getLogger("oidc")

_DISCOVERY_TTL = 3600
_JWKS_TTL = 3600
_HTTP_TIMEOUT = 10


class OidcError(AppException):
    """OIDC 流程异常.

    status_code 映射为回调路由的响应码(502 = Glue 侧不可用或协议不符).
    invalid_grant=True 专指 token 端点的 invalid_grant,回调路由据此静默重走一次 start.
    """

    def __init__(self, message: str, status_code: int = 502, error_key: str | None = None, invalid_grant: bool = False):
        super().__init__(message, status_code, None, error_key)
        self.invalid_grant = invalid_grant


class _TtlCache:
    """进程内 TTL 缓存(单进程 uvicorn;时钟与缓存不写入数据库)."""

    def __init__(self, name: str):
        self._name = name
        self._lock = threading.Lock()
        self._value: Any = None
        self._expires = 0.0

    def get(self) -> Any:
        with self._lock:
            if self._value is not None and time.time() < self._expires:
                return self._value
        return None

    def set(self, value: Any, ttl: int) -> None:
        with self._lock:
            self._value = value
            self._expires = time.time() + ttl

    def clear(self) -> None:
        with self._lock:
            self._value = None
            self._expires = 0.0


_discovery_cache = _TtlCache("discovery")
_jwks_cache = _TtlCache("jwks")

_session = requests.Session()
_retry = requests.adapters.Retry(total=2, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
_session.mount("http://", requests.adapters.HTTPAdapter(max_retries=_retry))
_session.mount("https://", requests.adapters.HTTPAdapter(max_retries=_retry))


def _b64url_decode(data: str) -> bytes:
    """base64url → bytes(JWT/JWKS 不带 padding,需自行补齐)."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def reset_caches() -> None:
    """清空 discovery / JWKS 缓存(测试与排查用;生产无需调用)."""
    _discovery_cache.clear()
    _jwks_cache.clear()


# ── discovery ──


def _fetch_discovery() -> dict:
    """拉取并校验 /.well-known/openid-configuration(结果缓存 1 小时).

    discovery 的 issuer 与配置的 OIDC_ISSUER 不一致即拒绝,日志同时打印两侧取值.
    """
    url = f"{settings.oidc_issuer}/.well-known/openid-configuration"
    try:
        resp = _session.get(url, timeout=_HTTP_TIMEOUT)
    except requests.RequestException as exc:
        raise OidcError(f"Failed to reach OIDC discovery: {exc}") from exc
    if resp.status_code != 200:
        raise OidcError(f"OIDC discovery returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OidcError("OIDC discovery response is not valid JSON") from exc
    if not isinstance(data, dict):
        raise OidcError("Unexpected OIDC discovery response structure")

    issuer = str(data.get("issuer") or "").rstrip("/")
    if issuer != settings.oidc_issuer:
        logger.error(
            "OIDC issuer mismatch: discovery=%r, OIDC_ISSUER=%r (confirm the configured Glue public address)",
            issuer,
            settings.oidc_issuer,
        )
        raise OidcError(
            f"OIDC issuer mismatch: discovery={issuer!r}, configured={settings.oidc_issuer!r} "
            "(OIDC_ISSUER must match the discovery issuer exactly)"
        )

    missing = [k for k in ("authorization_endpoint", "token_endpoint", "jwks_uri") if not data.get(k)]
    if missing:
        raise OidcError(f"OIDC discovery is missing fields: {', '.join(missing)}")
    algs = data.get("id_token_signing_alg_values_supported")
    if isinstance(algs, list) and algs and "RS256" not in algs:
        raise OidcError(f"OIDC provider does not declare the RS256 signing algorithm: {algs}")
    return data


def discovery() -> dict:
    """取 discovery(带缓存)."""
    cached = _discovery_cache.get()
    if cached is not None:
        return cached
    data = _fetch_discovery()
    _discovery_cache.set(data, _DISCOVERY_TTL)
    return data


# ── JWKS ──


def _fetch_jwks() -> dict:
    """拉取 /.well-known/jwks.json(结果缓存 1 小时)."""
    url = discovery()["jwks_uri"]
    try:
        resp = _session.get(url, timeout=_HTTP_TIMEOUT)
    except requests.RequestException as exc:
        raise OidcError(f"Failed to reach OIDC JWKS: {exc}") from exc
    if resp.status_code != 200:
        raise OidcError(f"OIDC JWKS returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OidcError("OIDC JWKS response is not valid JSON") from exc
    keys = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(keys, list) or not keys:
        raise OidcError("No usable public key in OIDC JWKS")
    return {"keys": keys}


def jwks(force_refresh: bool = False) -> dict:
    """取 JWKS(带缓存);force_refresh=True 时强制重新拉取(签名密钥轮换场景)."""
    if not force_refresh:
        cached = _jwks_cache.get()
        if cached is not None:
            return cached
    data = _fetch_jwks()
    _jwks_cache.set(data, _JWKS_TTL)
    return data


def _find_key(kid: str) -> dict | None:
    """按 kid 找 RSA 签名公钥;未知 kid 强制刷新 JWKS 一次再查."""
    for key in jwks().get("keys", []):
        if key.get("kid") == kid and key.get("kty") == "RSA":
            return key
    for key in jwks(force_refresh=True).get("keys", []):
        if key.get("kid") == kid and key.get("kty") == "RSA":
            return key
    return None


# ── authorize URL ──


def authorize_url(state: str, nonce: str) -> str:
    """组装 /oauth/authorize 跳转地址(端点取自 discovery,不硬编码路径)."""
    params = {
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": settings.oidc_redirect_uri,
        "scope": settings.oidc_scopes,
        "state": state,
        "nonce": nonce,
    }
    return f"{discovery()['authorization_endpoint']}?{urlencode(params)}"


# ── token 兑换 ──


def exchange_code(code: str) -> dict:
    """用授权码兑换 token(HTTP Basic 客户端认证).

    三个硬约束:
    1. 必须回传 redirect_uri(Glue 用 consumeCode($code,$clientId,$redirectUri) 精确比对,
       漏传或不一致都表现为 invalid_grant);
    2. 不带 ?format=json;
    3. 不回传 code_verifier(Glue 侧是机密客户端,非 PKCE 流).
    """
    endpoint = discovery()["token_endpoint"]
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.oidc_redirect_uri,
        "scope": settings.oidc_scopes,
    }
    try:
        resp = _session.post(
            endpoint,
            data=body,
            auth=(settings.oidc_client_id, settings.oidc_client_secret),
            timeout=_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise OidcError(f"Token endpoint is unreachable: {exc}") from exc

    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError as exc:
            raise OidcError("Token endpoint response is not valid JSON") from exc
        if not isinstance(payload, dict) or not payload.get("id_token"):
            raise OidcError("Token endpoint did not return id_token (confirm OIDC_SCOPES includes openid)")
        return payload

    err_code = ""
    try:
        err_code = str((resp.json() or {}).get("error") or "")
    except ValueError:
        err_code = ""
    if err_code == "invalid_grant":
        raise OidcError("Authorization code is invalid or expired (invalid_grant)", status_code=400, invalid_grant=True)
    if resp.status_code in (400, 401):
        raise OidcError(
            f"Token endpoint rejected the exchange (HTTP {resp.status_code}); "
            "check CD_OIDC_SECRET and CD_OIDC_REDIRECT_URI"
        )
    raise OidcError(
        f"Token endpoint returned HTTP {resp.status_code} "
        "(Devops-Glue server error; check /oauth/token ERROR records in the Glue container logs)",
        error_key="errors.sso_upstream_error",
    )


# ── id_token 校验 ──


def _verify_signature(header: dict, signature: bytes, signing_input: bytes) -> None:
    """RS256 验签(cryptography 手写,不引 PyJWT)."""
    if header.get("alg") != "RS256":
        raise OidcError(f"Unsupported id_token signing algorithm: {header.get('alg')!r} (only RS256 is accepted)")
    kid = header.get("kid")
    key = _find_key(kid) if kid else None
    if key is None:
        raise OidcError(f"id_token kid={kid!r} is not in JWKS (refreshed once)")
    try:
        n = int.from_bytes(_b64url_decode(key["n"]), "big")
        e = int.from_bytes(_b64url_decode(key["e"]), "big")
        public_key = rsa.RSAPublicNumbers(e, n).public_key()
    except (KeyError, ValueError, TypeError) as exc:
        raise OidcError("Unexpected JWKS public key structure (missing n/e or invalid base64url)") from exc
    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise OidcError("id_token signature verification failed (signature mismatch)") from exc


def _verify_claims(claims: dict, nonce: str) -> str:
    """校验 iss / aud / exp / iat / nonce,返回 username."""
    iss = str(claims.get("iss") or "").rstrip("/")
    if iss != settings.oidc_issuer:
        raise OidcError(f"id_token iss mismatch: {iss!r} != {settings.oidc_issuer!r}")

    aud = claims.get("aud")
    auds = [aud] if isinstance(aud, str) else list(aud or [])
    if settings.oidc_client_id not in auds:
        raise OidcError(f"id_token aud mismatch: {aud!r} does not contain {settings.oidc_client_id!r}")

    now = time.time()
    skew = settings.oidc_id_token_max_skew
    try:
        exp = float(claims["exp"])
        iat = float(claims.get("iat", now))
    except (KeyError, TypeError, ValueError) as exc:
        raise OidcError("id_token is missing a valid exp/iat") from exc
    if now - skew > exp:
        raise OidcError("id_token has expired (exp is earlier than the current time, beyond clock skew tolerance)")
    if iat - skew > now:
        raise OidcError("id_token iat is in the future (clock skew between parties exceeds tolerance)")

    if not nonce or str(claims.get("nonce") or "") != nonce:
        raise OidcError("id_token nonce mismatch (possible replay request)")

    username = str(claims.get("preferred_username") or claims.get("sub") or "").strip().lower()
    if not username:
        raise OidcError("No usable username in id_token (both preferred_username and sub are empty)")
    return username


def verify_id_token(id_token: str, nonce: str) -> str:
    """验签 + 全量校验 id_token,返回 username.

    任一失败都抛 OidcError(fail-closed):签名 / iss / aud / exp / iat / nonce 全部必验.
    """
    parts = (id_token or "").split(".")
    if len(parts) != 3:
        raise OidcError("Malformed id_token structure (expected header.payload.signature)")
    header_b64, payload_b64, signature_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except (ValueError, TypeError) as exc:
        raise OidcError("Cannot decode id_token (invalid base64url or JSON)") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OidcError("Unexpected id_token structure (header / payload are not objects)")

    signing_input = f"{header_b64}.{payload_b64}".encode()
    _verify_signature(header, signature, signing_input)
    return _verify_claims(claims, nonce)
