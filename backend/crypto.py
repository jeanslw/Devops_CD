"""敏感字段加密 - password / ssh_key 入库前加密,出库后解密.

加密格式: enc:<base64(ciphertext)>
"""

import base64
import hashlib
import logging
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from backend.config import BASE_DIR, settings

# ── 密钥管理 ──

# SECRET_KEY 读取优先级: 环境变量 > CD 项目根目录的 .cd_secret_key 文件 > 自动生成并写入文件

_INSECURE_DEFAULT_KEYS = frozenset({"devops_cd_2026", "change_me_to_secret"})

# 兼容解密旧数据的固定盐
_LEGACY_SALT = b"cd-service-v1-salt"


def _resolve_secret() -> str:
    """返回派生 Fernet 密钥的原始秘密:env SECRET_KEY > 密钥文件 > 自动生成并写入文件."""
    raw = settings.secret_key.strip()
    if raw in _INSECURE_DEFAULT_KEYS:
        print(
            "[WARN] SECRET_KEY is set to a public sample default value; it has been ignored and a random key is used instead."
        )
        print("[WARN] Configure a random SECRET_KEY in .env (openssl rand -base64 32);")
        print("[WARN]       otherwise saved server passwords / private keys must be re-entered.")
        raw = ""
    if raw:
        return raw

    key_file = _key_file_path()
    if key_file.exists():
        try:
            stored = key_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"Key file {key_file} exists but could not be read ({exc}). "
                "Check file permissions and contents, or back up and delete the file and configure SECRET_KEY."
            ) from exc
        if stored:
            return stored

    new_key = Fernet.generate_key().decode()
    try:
        key_file.write_text(new_key, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"SECRET_KEY is unset and the key file {key_file} cannot be written "
            "(read-only filesystem or unwritable directory). "
            "Set a random SECRET_KEY in .env (openssl rand -base64 32)."
        ) from exc
    print(f"[WARN] SECRET_KEY is unset; a random key was generated and saved to {key_file}")
    print("[WARN] Keep this file safe; existing data cannot be decrypted if it is lost.")
    return new_key


def _get_secret_key() -> bytes:
    """派生主 Fernet 密钥(盐从 SECRET_KEY 派生)."""
    return _derive_key(_resolve_secret())


def _key_file_path() -> Path:
    """密钥文件位置:恒为 CD 项目根目录(BASE_DIR),与 DB_PATH 无关."""
    return BASE_DIR / ".cd_secret_key"


def _derive_salt(secret_raw: str) -> bytes:
    """从 SECRET_KEY 派生 PBKDF2 盐:无需文件写入,跨重启稳定,按部署唯一."""
    return hashlib.sha256(b"cd-service-pbkdf2-salt-v2:" + secret_raw.encode("utf-8")).digest()[:16]


def _derive_key(raw: str, salt: bytes | None = None) -> bytes:
    """将任意字符串派生为 32 字节 base64url Fernet 密钥.

    salt 缺省从 raw 派生;显式传 _LEGACY_SALT 用于兼容解密旧数据.
    """
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_derive_salt(raw) if salt is None else salt,
        iterations=100000,
    )
    return base64.urlsafe_b64encode(kdf.derive(raw.encode("utf-8")))


def _salt_file_paths() -> list[Path]:
    """盐文件候选位置:仅 CD 项目根目录(与密钥文件同目录)."""
    return [_key_file_path().with_name(".cd_secret_key.salt")]


def _read_salt(salt_file: Path) -> bytes | None:
    """读取单个盐文件;不存在 / 读取失败 / 为空 / 非法 base64 时返回 None."""
    try:
        stored = salt_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not stored:
        return None
    try:
        return base64.b64decode(stored)
    except ValueError:
        return None


def _stored_salts() -> list[bytes]:
    """汇总现存的盐文件内容(去重,只读)."""
    salts: list[bytes] = []
    for salt_file in _salt_file_paths():
        salt = _read_salt(salt_file)
        if salt and salt not in salts:
            salts.append(salt)
    return salts


_secret_raw = _resolve_secret()
_fernet = Fernet(_derive_key(_secret_raw))
_legacy_fernet = Fernet(_derive_key(_secret_raw, _LEGACY_SALT))
_salt_file_fernets = [Fernet(_derive_key(_secret_raw, salt)) for salt in _stored_salts()]

# ── 公开 API ──

ENCRYPT_PREFIX = "enc:"


def encrypt(value: str) -> str:
    """加密字符串,返回 enc:<base64> 格式.空值不加密."""
    if not value:
        return value
    if value.startswith(ENCRYPT_PREFIX):
        return value
    token = _fernet.encrypt(value.encode("utf-8"))
    return ENCRYPT_PREFIX + token.decode("utf-8")


def decrypt(value: str) -> str:
    """解密字符串.

    - 空值直接返回;
    - 无 enc: 前缀的值按明文原样返回;
    - enc: 前缀时先按主密钥解,失败后依次回退兼容密钥(历史固定盐、盐文件盐);
    - 仍失败时返回空字符串并记录告警.
    """
    if not value:
        return value
    if not value.startswith(ENCRYPT_PREFIX):
        return value
    token = value[len(ENCRYPT_PREFIX) :].encode("utf-8")
    try:
        return _fernet.decrypt(token).decode("utf-8")
    except InvalidToken:
        for fallback in (_legacy_fernet, *_salt_file_fernets):
            try:
                return fallback.decrypt(token).decode("utf-8")
            except InvalidToken:
                continue
        logging.getLogger(__name__).warning(
            "decrypt failed: SECRET_KEY was changed or the ciphertext was tampered with; treating the field as empty"
        )
        return ""
    except ValueError:
        logging.getLogger(__name__).error(
            "decrypt failed: malformed ciphertext (invalid base64); treating the field as empty"
        )
        return ""


class DecryptError(Exception):
    """解密失败:密钥已更换 / 密文被篡改 / 密文格式损坏.

    用于 SSH 等会把密文当凭据的路径:失败时不再静默返回空串(空密码去连 SSH 会表现为
    认证失败且密钥配错不报错),而是抛异常由调用方转 500/503.
    """

    def __init__(self, message: str, error_key: str = "errors.decrypt_failed"):
        super().__init__(message)
        self.error_key = error_key


def decrypt_strict(value: str) -> str:
    """解密字符串,失败时抛 DecryptError(用于 SSH 等会拿密文当凭据的路径).

    - 空值直接返回;
    - 无 enc: 前缀的值按明文原样返回(历史数据);
    - enc: 前缀解密失败(密钥错误 / 密文损坏 / 被篡改)抛 DecryptError,不返回空串.
    """
    if not value:
        return value
    if not value.startswith(ENCRYPT_PREFIX):
        return value
    token = value[len(ENCRYPT_PREFIX) :].encode("utf-8")
    try:
        return _fernet.decrypt(token).decode("utf-8")
    except InvalidToken:
        for fallback in (_legacy_fernet, *_salt_file_fernets):
            try:
                return fallback.decrypt(token).decode("utf-8")
            except InvalidToken:
                continue
        raise DecryptError(
            "Credential decryption failed: SECRET_KEY was changed or the ciphertext was tampered with"
        ) from None
    except ValueError as exc:
        raise DecryptError(
            f"Credential decryption failed: malformed ciphertext (invalid base64): {exc}",
            error_key="errors.decrypt_format_invalid",
        ) from exc


def decrypt_server_row(row: dict) -> dict:
    """对服务器记录字典中的 password / ssh_key 字段就地解密."""
    if "password" in row:
        row["password"] = decrypt(row.get("password") or "")
    if "ssh_key" in row:
        row["ssh_key"] = decrypt(row.get("ssh_key") or "")
    return row
