"""明文 HTTP 镜像仓库的目标机放行处理.

模块提供 Docker 与 Podman 的目标机配置检测、指引生成与自动写入.
ensure_insecure_registry 按 cli 参数选择对应引擎分支,返回 InsecureCheckResult(ok, auto_fixed, detail).
is_plain_http_registry_error 识别两类引擎拉取输出中的明文 HTTP 仓库故障签名.
"""

import ipaddress
import json
import logging
import shlex
from typing import NamedTuple

from .base import _exec_on

logger = logging.getLogger(__name__)

DAEMON_DIR = "/etc/docker"
DAEMON_JSON = f"{DAEMON_DIR}/daemon.json"
DAEMON_DROPIN_GLOB = f"{DAEMON_DIR}/daemon.json.d/*.json"
DAEMON_BACKUP = f"{DAEMON_JSON}.cd-bak"

_DAEMON_MARKER = "===CDDAEMON:"

_DUMP_CMD = (
    f"for f in {DAEMON_JSON} {DAEMON_DROPIN_GLOB}; do "
    f'[ -f "$f" ] && {{ echo "{_DAEMON_MARKER}$f"; cat "$f" 2>/dev/null; }}; done; exit 0'
)

_REGISTRIES_MARKER = "===CDREGISTRIES:"
_REGISTRIES_MARKERS = (_REGISTRIES_MARKER, "===CDREGISTRY:", "===CDREG:")
_REGISTRIES_USER = "$HOME/.config/containers/registries.conf"
_REGISTRIES_USER_BACKUP = f"{_REGISTRIES_USER}.cd-bak"
_REGISTRIES_DUMP_CMD = (
    f'for f in "{_REGISTRIES_USER}" /etc/containers/registries.conf '
    "/etc/containers/registries.conf.d/*.conf "
    "$HOME/.config/containers/registries.conf.d/*.conf; do "
    f'[ -f "$f" ] && {{ echo "{_REGISTRIES_MARKER}$f"; cat "$f" 2>/dev/null; }}; done; exit 0'
)

_PLAIN_HTTP_SIGNATURES = (
    "http response to https client",
    "tls: first record does not look like a tls handshake",
)


class InsecureCheckResult(NamedTuple):
    """放行检测结果:ok=是否可继续拉取,auto_fixed=是否由 CD 自动写完配置,detail=失败时的指引."""

    ok: bool
    auto_fixed: bool
    detail: str


def parse_daemon_configs(dump: str) -> dict[str, str]:
    """按 ===CDDAEMON: 标记把 dump 输出切成 {配置路径: 文件内容}."""
    files: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in (dump or "").splitlines():
        if line.startswith(_DAEMON_MARKER):
            if current is not None:
                files[current] = "\n".join(buf)
            current = line[len(_DAEMON_MARKER) :].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        files[current] = "\n".join(buf)
    return files


def parse_registries_configs(dump: str) -> dict[str, str]:
    """按 registries 标记把 dump 输出切成 {配置路径: 文件内容}."""
    files: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in (dump or "").splitlines():
        marker = next((item for item in _REGISTRIES_MARKERS if line.startswith(item)), None)
        if marker is not None:
            if current is not None:
                files[current] = "\n".join(buf)
            current = line[len(marker) :].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        files[current] = "\n".join(buf)
    return files


def _strip_toml_comment(line: str) -> str:
    """去掉 TOML 行中引号外的 # 注释."""
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote == '"':
            escaped = True
            continue
        if char in ("'", '"'):
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            continue
        if char == "#" and not quote:
            return line[:index]
    return line


def _toml_string(raw: str) -> str | None:
    """解析 TOML 单引号或双引号字符串,其他值返回 None."""
    text = (raw or "").strip()
    if len(text) < 2 or text[0] not in ("'", '"') or text[-1] != text[0]:
        return None
    if text[0] == '"':
        try:
            value = json.loads(text)
        except (ValueError, TypeError):
            return text[1:-1]
        return value if isinstance(value, str) else text[1:-1]
    return text[1:-1]


def _toml_scalar(raw: str) -> object:
    """解析 TOML 标量、字符串或布尔值."""
    text = (raw or "").strip()
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    value = _toml_string(text)
    return text if value is None else value


def _toml_string_array(raw: str) -> list[str]:
    """解析 TOML 字符串数组,非字符串项按原文本保留."""
    text = (raw or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    values: list[str] = []
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        value = _toml_string(item)
        values.append(item if value is None else value)
    return values


def _bracket_depth(line: str) -> int:
    """返回 TOML 行内数组括号的净深度,忽略引号内的括号."""
    depth = 0
    quote = ""
    escaped = False
    for char in line:
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote == '"':
            escaped = True
            continue
        if char in ("'", '"'):
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            continue
        if quote:
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
    return depth


def _commit_registry_entry(entries: list, kind: str | None, block: dict) -> None:
    """按块类型把键值加入 entries 并清空 block."""
    if kind and block:
        entries.append((kind, dict(block)))
    block.clear()


def parse_registries_blocks(text: str) -> list[tuple[str, dict]]:
    """解析 registries.conf 文本,返回 (块类型, 键值) 列表."""
    entries: list[tuple[str, dict]] = []
    kind: str | None = None
    block: dict = {}
    pending_key: str | None = None
    array_buf: list[str] = []
    depth = 0
    for raw in (text or "").splitlines():
        line = _strip_toml_comment(raw).strip()
        if not line:
            continue
        if pending_key is not None:
            array_buf.append(line)
            depth += _bracket_depth(line)
            if depth <= 0:
                block[pending_key] = _toml_string_array(" ".join(array_buf))
                pending_key = None
                array_buf = []
                depth = 0
            continue
        if line.startswith("[[") and line.endswith("]]"):
            _commit_registry_entry(entries, kind, block)
            kind = "registry" if line[2:-2].strip() == "registry" else None
            continue
        if line.startswith("[") and line.endswith("]"):
            _commit_registry_entry(entries, kind, block)
            kind = "legacy" if line[1:-1].strip() == "registries.insecure" else None
            continue
        if kind is None or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        key = key.strip("'\"")
        if key not in ("prefix", "location", "insecure", "registries"):
            continue
        if value.startswith("["):
            brackets = _bracket_depth(value)
            if brackets > 0:
                pending_key = key
                array_buf = [value]
                depth = brackets
                continue
            block[key] = _toml_string_array(value)
            continue
        block[key] = _toml_scalar(value)
    if pending_key is not None:
        block[pending_key] = _toml_string_array(" ".join(array_buf))
    _commit_registry_entry(entries, kind, block)
    return entries


def _entry_matches(entry: str, registry: str) -> bool:
    """返回 insecure-registries 条目是否覆盖 registry(host[:port] 或 CIDR)."""
    e = (entry or "").strip().lower()
    r = (registry or "").strip().lower()
    if not e or not r:
        return False
    if e == r:
        return True
    if "/" not in e:
        return False
    host = r.rsplit(":", 1)[0].strip("[]") if ":" in r else r
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network(e, strict=False)
    except ValueError:
        return False


def _prefix_matches(entry: str, registry: str) -> bool:
    """返回 registry 是否等于 entry 或以 entry 加 / 或 : 开头."""
    e = (entry or "").strip().lower().rstrip("/")
    r = (registry or "").strip().lower().rstrip("/")
    if not e or not r:
        return False
    return e == r or r.startswith(e + "/") or r.startswith(e + ":")


def insecure_configured(files: dict[str, str], registry: str) -> bool:
    """返回目标机 daemon 配置是否已放行 registry."""
    for text in files.values():
        try:
            cfg = json.loads(text)
        except (ValueError, TypeError):
            continue
        entries = cfg.get("insecure-registries") if isinstance(cfg, dict) else None
        if not isinstance(entries, list):
            continue
        if any(_entry_matches(e, registry) for e in entries if isinstance(e, str)):
            return True
    return False


def insecure_registry_configured(files: dict[str, str], registry: str) -> bool:
    """返回目标机 registries 配置是否已放行 registry."""
    for text in files.values():
        for kind, block in parse_registries_blocks(text):
            values: list[object] | tuple[object, ...]
            if kind == "registry":
                if block.get("insecure") is not True:
                    continue
                values = (block.get("prefix"), block.get("location"))
            else:
                values = block.get("registries") or ()
            if any(isinstance(value, str) and _prefix_matches(value, registry) for value in values):
                return True
    return False


def merge_insecure_entry(text: str, registry: str) -> str | None:
    """把 registry 追加进 daemon.json 的 insecure-registries,返回新文本;不能安全改写时返回 None."""
    cfg: dict = {}
    if (text or "").strip():
        try:
            cfg = json.loads(text)
        except (ValueError, TypeError):
            return None
        if not isinstance(cfg, dict):
            return None
    entries = cfg.get("insecure-registries")
    if not isinstance(entries, list):
        entries = []
    kept = [e for e in entries if isinstance(e, str)]
    if not any(_entry_matches(e, registry) for e in kept):
        kept.append(registry)
    cfg["insecure-registries"] = kept
    return json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"


def _podman_block(registry: str) -> str:
    """生成追加到用户级 registries.conf 的 [[registry]] 块文本."""
    value = (registry or "").strip().replace("\\", "\\\\").replace('"', '\\"')
    return f'\n[[registry]]\nprefix = "{value}"\nlocation = "{value}"\ninsecure = true\n'


def is_plain_http_registry_error(text: str) -> bool:
    """返回拉取输出是否命中两类引擎的明文 HTTP 仓库故障签名."""
    lowered = (text or "").lower()
    return any(signature in lowered for signature in _PLAIN_HTTP_SIGNATURES)


def guidance(registry: str, cli: str = "docker", reason: str = "") -> str:
    """按 cli 生成修复指引,reason 非空时附加原因行."""
    if (cli or "").strip().lower() == "podman":
        lines = [
            f"[plain-HTTP registry] target podman does not allow {registry}.",
            f"Target podman does not allow plain HTTP registry {registry}; configure registries.conf and pull again.",
        ]
        if reason:
            lines.append(f"Reason: {reason}")
        lines += [
            "Edit the user-level config ~/.config/containers/registries.conf on the target host:",
            "  [[registry]]",
            f'  prefix = "{registry}"',
            f'  location = "{registry}"',
            "  insecure = true",
            f"  Verify: podman pull {registry}/<repo>:<tag>",
            "With REGISTRY_INSECURE_AUTO=true, CD backs up the file and appends the block above; no service restart needed.",
        ]
        return "\n".join(lines)

    lines = [
        f"[plain-HTTP registry] target docker daemon does not allow {registry}.",
        f"Target dockerd does not allow plain HTTP registry {registry}; registries not in insecure-registries are tried over HTTPS only and will fail.",
    ]
    if reason:
        lines.append(f"Reason: {reason}")
    lines += [
        f"Run the following on the target host (the docker host for {registry}, requires root/sudo):",
        "  1) Merge configuration (preserve existing daemon.json content):",
        "     sudo python3 - <<'PY'",
        "     import json, os, shutil",
        f'     p = "{DAEMON_JSON}"',
        "     cfg = {}",
        "     if os.path.exists(p):",
        f'         shutil.copy(p, "{DAEMON_BACKUP}")',
        "         with open(p) as f: cfg = json.load(f)",
        f'     os.makedirs("{DAEMON_DIR}", exist_ok=True)',
        '     inc = cfg.get("insecure-registries") or []',
        f'     if "{registry}" not in inc: inc.append("{registry}")',
        '     cfg["insecure-registries"] = inc',
        '     with open(p, "w") as f: json.dump(cfg, f, indent=2)',
        "     PY",
        "  2) Apply (reload support for insecure-registries varies by docker version; restart if reload is ineffective; restart will restart all containers on the host):",
        "     sudo systemctl reload docker || sudo systemctl restart docker",
        f"  3) Verify: docker pull {registry}/<repo>:<tag>",
        "Alternative: add TLS to the registry (contract registry_url provides https://) and redeploy; no CD configuration needed.",
        f"To let CD perform steps 1)/2) automatically (requires target host root and restarts dockerd), set REGISTRY_INSECURE_AUTO=true and redeploy.",
    ]
    return "\n".join(lines)


def _ensure_docker_insecure_registry(ssh, registry: str, allow_auto: bool) -> InsecureCheckResult:
    """检测 daemon 配置,按 allow_auto 决定是否备份并写入 daemon.json 后重载 dockerd."""
    files = parse_daemon_configs(_exec_on(ssh, _DUMP_CMD)[0])
    if insecure_configured(files, registry):
        return InsecureCheckResult(ok=True, auto_fixed=False, detail="")

    if not allow_auto:
        return InsecureCheckResult(ok=False, auto_fixed=False, detail=guidance(registry, cli="docker"))

    merged = merge_insecure_entry(files.get(DAEMON_JSON, ""), registry)
    if merged is None:
        return InsecureCheckResult(
            ok=False,
            auto_fixed=False,
            detail=guidance(
                registry,
                cli="docker",
                reason=f"{DAEMON_JSON} is not a valid JSON object; automatic rewrite skipped to preserve manual configuration",
            ),
        )

    write_cmd = (
        f"mkdir -p {DAEMON_DIR}; "
        f"if [ -f {DAEMON_JSON} ]; then cp -p {DAEMON_JSON} {DAEMON_BACKUP}; fi; "
        f"printf %s {shlex.quote(merged)} > {DAEMON_JSON}"
    )
    out, err, ec = _exec_on(ssh, write_cmd)
    if ec != 0:
        return InsecureCheckResult(
            ok=False,
            auto_fixed=False,
            detail=guidance(
                registry, cli="docker", reason=f"Failed to write {DAEMON_JSON} (requires root/sudo): {err or out}"
            ),
        )
    logger.info("daemon.json updated for insecure registry %s (backup: %s)", registry, DAEMON_BACKUP)

    out, err, ec = _exec_on(ssh, "systemctl reload docker 2>&1 || systemctl restart docker 2>&1")
    if ec != 0:
        return InsecureCheckResult(
            ok=False,
            auto_fixed=True,
            detail=guidance(
                registry, cli="docker", reason=f"Configuration written but dockerd reload failed: {err or out}"
            ),
        )
    return InsecureCheckResult(ok=True, auto_fixed=True, detail="")


def _ensure_podman_insecure_registry(ssh, registry: str, allow_auto: bool) -> InsecureCheckResult:
    """检测用户级与系统级 registries 配置,按 allow_auto 决定是否备份并追加用户级块."""
    files = parse_registries_configs(_exec_on(ssh, _REGISTRIES_DUMP_CMD)[0])
    if insecure_registry_configured(files, registry):
        return InsecureCheckResult(ok=True, auto_fixed=False, detail="")

    if not allow_auto:
        return InsecureCheckResult(ok=False, auto_fixed=False, detail=guidance(registry, cli="podman"))

    write_cmd = (
        'mkdir -p "$HOME/.config/containers"; '
        f'if [ -f "{_REGISTRIES_USER}" ]; then cp -p "{_REGISTRIES_USER}" "{_REGISTRIES_USER_BACKUP}"; fi; '
        f'printf %s {shlex.quote(_podman_block(registry))} >> "{_REGISTRIES_USER}"'
    )
    out, err, ec = _exec_on(ssh, write_cmd)
    if ec != 0:
        return InsecureCheckResult(
            ok=False,
            auto_fixed=False,
            detail=guidance(registry, cli="podman", reason=f"Failed to write {_REGISTRIES_USER}: {err or out}"),
        )
    logger.info("registries.conf updated for insecure registry %s (backup: %s)", registry, _REGISTRIES_USER_BACKUP)
    return InsecureCheckResult(ok=True, auto_fixed=True, detail="")


def ensure_insecure_registry(ssh, registry: str, allow_auto: bool = False, cli: str = "docker") -> InsecureCheckResult:
    """拉取前确认目标机已放行 registry(host[:port]);allow_auto=True 时按 cli 写入对应引擎配置."""
    if (cli or "").strip().lower() == "podman":
        return _ensure_podman_insecure_registry(ssh, registry, allow_auto)
    return _ensure_docker_insecure_registry(ssh, registry, allow_auto)
