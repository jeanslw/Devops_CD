"""部署器抽象基类"""

import logging
import os
import re
import tempfile
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Callable, TypeVar

from backend.deploy_run import DeployCancelled, get_cancel_checker

logger = logging.getLogger(__name__)


def split_image_ref(image: str) -> tuple[str, str]:
    """把镜像引用拆成 (repo, tag):从最后一个冒号切分,无 tag 时返回 (image, '')."""
    repo, sep, tag = image.rpartition(":")
    if not sep:
        return image, ""
    return repo, tag


_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


class InvalidTag(ValueError):
    """镜像 tag 不符合 OCI 命名规范(可能含 shell 元字符)."""


def validate_tag(tag: str) -> str:
    """校验镜像 tag,合法则原样返回,非法抛 InvalidTag.

    合法字符仅字母/数字/下划线/点/连字符,长度 1-128,首字符不能是点或连字符.
    """
    if not isinstance(tag, str) or not _TAG_RE.match(tag):
        raise InvalidTag(
            "Invalid image tag: only letters, digits, underscores, dots and hyphens (1-128 characters, "
            "starting with a letter, digit or underscore) are allowed, per the OCI/Docker tag specification"
        )
    return tag


class KnownHostsError(Exception):
    """known_hosts 本地读写失败(权限不足等),区别于网络错误."""


def _project_cd_service() -> str:
    """返回项目内 .cd_service 目录(进程可写,作为 ~/.cd_service 的回退)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".cd_service")


def _write_ssh_key_temp(ssh_key: str) -> str:
    """ssh_key 落临时文件(权限 600),优先 %TEMP%,不可写回退项目内 .cd_service,返回路径."""
    for d in (None, _project_cd_service()):
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False, dir=d) as tmp:
                tmp.write(ssh_key)
                tmp_file = tmp.name
            os.chmod(tmp_file, 0o600)
            return tmp_file
        except OSError as e:
            logger.warning("Failed to write temporary key file (dir=%s): %s", d, e)
    raise KnownHostsError("Failed to write temporary key file (local permission denied)")


def _known_hosts_file() -> str:
    """返回 known_hosts 路径,优先 ~/.cd_service,不可写回退项目内 .cd_service."""
    home_dir = os.path.join(os.path.expanduser("~"), ".cd_service")
    try:
        os.makedirs(home_dir, exist_ok=True)
        return os.path.join(home_dir, "known_hosts")
    except OSError as e:
        logger.warning(
            "Home known_hosts directory not writable (%s); falling back to project .cd_service: %s", home_dir, e
        )
    proj_dir = _project_cd_service()
    try:
        os.makedirs(proj_dir, exist_ok=True)
    except OSError as e:
        raise KnownHostsError(
            f"Neither known_hosts directory is writable: home ({home_dir}) and project ({proj_dir}); check local write permissions"
        ) from e
    return os.path.join(proj_dir, "known_hosts")


def _save_first_host_key(host: str, port: int, timeout: int) -> None:
    """通过 Transport 层取远端 host key 并存入 known_hosts(无 AutoAddPolicy).

    仅用于 trust=True 场景(用户主动点'测试连接/信任').不验证凭据,
    只取 host key.调用方需要在保存后重新发起 SSH 连接.
    """
    import socket

    import paramiko

    sock: socket.socket | None = None
    transport: paramiko.Transport | None = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=timeout)
        key = transport.get_remote_server_key()
        if not key:
            raise RuntimeError("Could not retrieve the remote SSH host key")

        kh_file = _known_hosts_file()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        if os.path.exists(kh_file):
            client.load_host_keys(kh_file)
        host_keys = client.get_host_keys()
        host_keys.add(host, key.get_name(), key)
        if f"[{host}]:{port}" != host:
            host_keys.add(f"[{host}]:{port}", key.get_name(), key)
        try:
            client.save_host_keys(kh_file)
        except OSError as e:
            raise KnownHostsError(f"known_hosts write failed (permission or disk issue): {e}") from e
        client.close()
    finally:
        if transport is not None:
            with suppress(Exception):
                transport.close()
        if sock is not None:
            with suppress(Exception):
                sock.close()


def trust_ssh_host(
    host: str, port: int, username: str = "", password: str = "", ssh_key: str = "", timeout: int = 30
) -> dict:
    """信任 SSH 主机,获取并保存主机密钥.返回 {success, key_fingerprint, message}

    使用 Transport 层直接握手取 host key,不使用 AutoAddPolicy.
    流程:
      1. 匿名 Transport 层握手 → 取 host key(无需凭据)
      2. 保存 host key 到 known_hosts
      3. 有凭据则顺便验证可登录;无凭据或凭据失败仅附加 warning(不影响信任成功)
    """
    import base64
    import socket
    from hashlib import sha256

    import paramiko

    key = None
    sock = None
    transport = None
    tmp_file = None
    ssh = None
    try:
        # 步骤 1:通过 Transport 层直接握手获取远端 host key(无需凭据,无 AutoAddPolicy)
        sock = socket.create_connection((host, port), timeout=timeout)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=timeout)
        key = transport.get_remote_server_key()
        transport.close()
        transport = None
        sock = None

        if not key:
            raise RuntimeError("Could not retrieve the remote SSH host key")

        fp = sha256(key.asbytes()).digest()
        fingerprint = base64.b64encode(fp).decode().rstrip("=")

        # 步骤 2:写入 known_hosts(使用 RejectPolicy + 手动 load_host_keys,不使用 AutoAddPolicy)
        kh_file = _known_hosts_file()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        if os.path.exists(kh_file):
            client.load_host_keys(kh_file)
        host_key_entry = client.get_host_keys()
        host_key_entry.add(host, key.get_name(), key)
        if f"[{host}]:{port}" != host:
            host_key_entry.add(f"[{host}]:{port}", key.get_name(), key)
        try:
            client.save_host_keys(kh_file)
        except OSError as e:
            raise KnownHostsError(f"known_hosts write failed (permission or disk issue): {e}") from e
        client.close()

        # 步骤 3:有凭据则顺便验证可连通;失败只记警告(信任本身已成功)
        warning = ""
        warning_key = ""
        if ssh_key or password:
            try:
                connect_kwargs = {
                    "hostname": host,
                    "port": port,
                    "timeout": timeout,
                    "allow_agent": False,
                    "look_for_keys": False,
                }
                if ssh_key:
                    tmp_file = _write_ssh_key_temp(ssh_key)
                    connect_kwargs["key_filename"] = tmp_file
                    connect_kwargs["username"] = username or "root"
                else:  # password
                    connect_kwargs["username"] = username or "root"
                    connect_kwargs["password"] = password

                ssh = paramiko.SSHClient()
                ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
                ssh.load_host_keys(kh_file)
                ssh.connect(**connect_kwargs)  # type: ignore[arg-type]
            except Exception as e:
                if isinstance(e, paramiko.AuthenticationException):
                    logger.warning("trust_ssh_host: credential check failed (auth) for %s@%s:%s", username, host, port)
                    warning = (
                        " (host key saved, but credential verification failed; check the username, password or key)"
                    )
                    warning_key = "errors.trustCredentialCheckFailed"
                elif isinstance(e, KnownHostsError):
                    logger.error(
                        "trust_ssh_host: local temp key write failed for %s@%s:%s — %s", username, host, port, e
                    )
                    warning = " (local temporary key file write failed; permission denied)"
                    warning_key = "errors.trustTempKeyWriteFailed"
                elif isinstance(e, (TimeoutError, OSError)):
                    logger.warning("trust_ssh_host: credential check failed (unreachable) for %s:%s", host, port)
                    warning = " (host key saved, but connection verification failed; server unreachable)"
                    warning_key = "errors.trustUnreachable"
                else:
                    logger.warning("trust_ssh_host: credential check failed for %s:%s — %s", host, port, e)
                    warning = " (host key saved, but connection verification failed; check host reachability and configuration)"
                    warning_key = "errors.trustConnectionCheckFailed"

        return {
            "success": True,
            "key_fingerprint": f"SHA256:{fingerprint}",
            "message": f"Host {host}:{port} trusted, fingerprint: SHA256:{fingerprint}{warning}",
            "message_key": "servers.hostTrusted",
            "message_params": {"host": host, "port": port, "fingerprint": fingerprint, "warning": warning},
            "warning": warning,
            "warning_key": warning_key,
        }
    except Exception as e:
        if isinstance(e, paramiko.AuthenticationException):
            logger.warning("SSH trust auth failed: %s@%s:%s", username, host, port)
            msg = "Credential verification failed. Check the username, password or SSH key."
            msg_key = "errors.ssh_auth_failed"
        elif isinstance(e, (paramiko.SSHException,)):
            logger.warning("SSH trust protocol error: %s:%s — %s", host, port, e)
            msg = "SSH protocol error. Check the server configuration."
            msg_key = "errors.ssh_protocol_error"
        elif isinstance(e, KnownHostsError):
            logger.error("SSH trust failed: local known_hosts error: %s:%s — %s", host, port, e)
            msg = "Local known_hosts write failed (permission denied); check ~/.cd_service or project directory permissions"
            msg_key = "errors.knownHostsWriteFailed"
        elif isinstance(e, OSError):
            logger.warning("SSH trust unreachable: %s:%s — %s", host, port, e)
            msg = "Connection failed. Check the host address, port and network reachability."
            msg_key = "errors.connection_check_failed"
        elif isinstance(e, RuntimeError):
            logger.warning("SSH trust host key failed: %s:%s — %s", host, port, e)
            msg = "Failed to retrieve the host key. Check the server SSH service."
            msg_key = "errors.hostKeyFetchFailed"
        else:
            logger.error("SSH host trust failed", exc_info=e)
            msg = "Connection failed. Check the host configuration."
            msg_key = "errors.connection_failed_check"
        return {"success": False, "message": msg, "message_key": msg_key}
    finally:
        if tmp_file:
            with suppress(FileNotFoundError):
                os.unlink(tmp_file)
        if transport is not None:
            with suppress(Exception):
                transport.close()
        if sock is not None:
            with suppress(Exception):
                sock.close()
        if ssh is not None:
            with suppress(Exception):
                ssh.close()


def ssh_connect(target: "DeployTarget", timeout: int, trust: bool = False):
    """统一的 SSH 连接:优先级 ssh_key > password > system 默认 key.

    全程使用 RejectPolicy + known_hosts,不使用 AutoAddPolicy.
    """
    import paramiko

    from backend.config import settings

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.RejectPolicy())

    # 加载已信任的主机密钥(trust=True 和 正常部署路径都用 known_hosts)
    kh_file = _known_hosts_file()
    if os.path.exists(kh_file):
        ssh.load_host_keys(kh_file)

    kwargs = {"hostname": target.host, "port": target.port, "username": target.user, "timeout": timeout}
    tmp_file = None

    if target.ssh_key:
        tmp_file = _write_ssh_key_temp(target.ssh_key)
        kwargs["key_filename"] = tmp_file
    elif target.password:
        kwargs["password"] = target.password

    try:
        try:
            ssh.connect(**kwargs)  # type: ignore[arg-type]
        except paramiko.SSHException as e:
            if trust and "not found in known_hosts" in str(e).lower():
                _save_first_host_key(target.host, target.port, timeout)
                ssh.close()
                ssh = paramiko.SSHClient()
                ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
                kh_file = _known_hosts_file()
                if os.path.exists(kh_file):
                    ssh.load_host_keys(kh_file)
                ssh.connect(**kwargs)  # type: ignore[arg-type]
            else:
                raise

        if settings.ssh_keepalive > 0:
            transport = ssh.get_transport()
            if transport:
                transport.set_keepalive(settings.ssh_keepalive)
    finally:
        if tmp_file:
            with suppress(FileNotFoundError):
                os.unlink(tmp_file)
    return ssh


@contextmanager
def ssh_session(target: "DeployTarget", timeout: int):
    """SSH 会话上下文管理器,复用同一连接执行多条命令"""
    ssh = ssh_connect(target, timeout)
    try:
        yield ssh
    finally:
        ssh.close()


def run_remote_probe(target: "DeployTarget", cmd: str, timeout: int = 30) -> tuple[bool, str]:
    """在目标机侧执行验收命令(可选),exit code 非 0 视为失败.

    独立建连执行,避免复用部署器的连接状态;命令由用户显式提供,原样执行.
    """
    try:
        with ssh_session(target, timeout) as ssh:
            out, err, ec = _exec_on(ssh, cmd, timeout=timeout)
            return ec == 0, (out or err or f"exit code {ec}")
    except DeployCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _exec_on(ssh, cmd: str, timeout: int = 130) -> tuple[str, str, int]:
    """在已建立的 SSH 连接上执行单条命令,返回 (stdout, stderr, exit_code).

    timeout 为 SSH 通道读超时(秒),默认 130s;远端挂死时 read() 抛 socket.timeout.
    """
    _, stdout, stderr = ssh.exec_command(cmd, timeout=timeout)
    o = stdout.read().decode(errors="replace").strip()
    e = stderr.read().decode(errors="replace").strip()
    try:
        exit_code = stdout.channel.recv_exit_status()
    except Exception:
        exit_code = 1
    return o, e, exit_code


@dataclass(frozen=True)
class ContainerEngine:
    """目标机容器引擎:cli 为引擎命令,compose 为 Compose 命令."""

    cli: str
    compose: str


_ENGINE_PROBE_SCRIPT = (
    "if command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then echo CD_ENGINE_PODMAN=1; fi; "
    "if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then echo CD_ENGINE_DOCKER=1; fi; "
    "if command -v docker-compose >/dev/null 2>&1; then echo CD_COMPOSE_V1=1; "
    "elif docker compose version >/dev/null 2>&1; then echo CD_COMPOSE_V2=1; fi; "
    "if podman compose version >/dev/null 2>&1; then echo CD_COMPOSE_PODMAN=1; "
    "elif command -v podman-compose >/dev/null 2>&1; then echo CD_COMPOSE_PODMAN_BIN=1; fi"
)


def _engine_flags(ssh) -> dict[str, str]:
    """在目标机探测容器引擎与 Compose 提供者,返回标记字典."""
    out, _, _ = _exec_on(ssh, _ENGINE_PROBE_SCRIPT)
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def probe_container_engines(ssh) -> list[str]:
    """返回目标机可用的容器引擎列表,顺序为 docker、podman."""
    flags = _engine_flags(ssh)
    return [
        name for name, key in (("docker", "CD_ENGINE_DOCKER"), ("podman", "CD_ENGINE_PODMAN")) if flags.get(key) == "1"
    ]


def _select_container_cli(flags: dict[str, str], preferred: str = "") -> str:
    """根据探测标记选择容器 CLI,不要求目标机安装 Compose."""
    has_docker = flags.get("CD_ENGINE_DOCKER") == "1"
    has_podman = flags.get("CD_ENGINE_PODMAN") == "1"
    preferred = (preferred or "").strip().lower()
    if preferred and preferred not in ("docker", "podman"):
        raise RuntimeError(f"Unknown container engine type: {preferred}")
    if preferred == "docker" and not has_docker:
        raise RuntimeError("Target host docker is unavailable")
    if preferred == "podman" and not has_podman:
        raise RuntimeError("Target host podman is unavailable")
    if preferred:
        return preferred
    if has_docker and has_podman:
        raise RuntimeError("Both docker and podman are available on the target; select the server type explicitly")
    if has_docker:
        return "docker"
    if has_podman:
        return "podman"
    raise RuntimeError("No docker or podman engine was detected on the target host")


def detect_container_cli(ssh, preferred: str = "") -> str:
    """选择监控和告警使用的容器 CLI,不检查 Compose 提供者."""
    return _select_container_cli(_engine_flags(ssh), preferred)


def detect_container_engine(ssh, preferred: str = "") -> ContainerEngine:
    """按 preferred 或目标机探测结果确定容器引擎与 Compose 命令."""
    flags = _engine_flags(ssh)
    cli = _select_container_cli(flags, preferred)
    if cli == "docker":
        if flags.get("CD_COMPOSE_V1") == "1":
            compose = "docker-compose"
        elif flags.get("CD_COMPOSE_V2") == "1":
            compose = "docker compose"
        else:
            raise RuntimeError("Target host has neither docker-compose nor docker compose installed")
    else:
        if flags.get("CD_COMPOSE_PODMAN") == "1":
            compose = "podman compose"
        elif flags.get("CD_COMPOSE_PODMAN_BIN") == "1":
            compose = "podman-compose"
        else:
            raise RuntimeError("Target host has no podman compose provider or podman-compose installed")
    return ContainerEngine(cli=cli, compose=compose)


def _ssh_cmd(ssh, cmd: str, timeout: int = 130) -> str:
    """执行 SSH 命令,返回 stdout+stderr 合并字符串(去重 fallback)"""
    o, e, _ = _exec_on(ssh, cmd, timeout=timeout)
    return o or e


_RetryResult = TypeVar("_RetryResult", bound=tuple)


def retry_idempotent(
    func: Callable[[], _RetryResult],
    attempts: int = 3,
    delay: float = 2.0,
    log_fn: Callable[[int], None] | None = None,
) -> _RetryResult:
    """幂等命令的有限重试入口(仅用于可安全重跑的命令).

    - func: 无参可调用,返回 tuple,其**最后一个元素**必须是 exit_code(0=成功).
    - attempts: 含首次在内的最大执行次数(=1 即关闭重试).
    - delay: 两次尝试之间的间隔秒数.
    - log_fn: 可选回调 log_fn(retry_number),在每次重试前触发(供 SSE 输出提示).

    全部失败时返回最后一次结果(不抛异常),由调用方判定成败.
    """
    last: _RetryResult | None = None
    for attempt in range(1, attempts + 1):
        if attempt > 1 and log_fn is not None:
            log_fn(attempt)
        result = func()
        last = result
        exit_code = result[-1] if result else 1
        if exit_code == 0:
            return result
        if attempt < attempts:
            time.sleep(delay)
    assert last is not None, "retry_idempotent: attempts must be >= 1"
    return last


_PROGRESS_BAR = re.compile(r"\[[=> ]+\]")


def ssh_exec_stream(ssh, cmd: str, log_fn) -> tuple[str, int]:
    """实时流式执行命令,批量推送输出.返回 (output, exit_code).

    有数据时全速读,没数据时才 sleep,保证高吞吐.
    log_fn 签名: log_fn(message: str)
    """
    ANSI_RE = re.compile(chr(27) + r"\[[0-9;?]*[A-Za-z]")
    BATCH = 50
    channel = ssh.get_transport().open_session()
    try:
        channel.exec_command(cmd)  # nosec
        all_output = []
        buffer: list[str] = []
        buf_size = 65536

        def _clean(line: str) -> str:
            line = ANSI_RE.sub("", line)
            if "\r" not in line:
                return line
            segments = [p.strip() for p in line.split("\r") if p.strip()]
            if not segments:
                return ""
            if len(segments) == 1:
                return segments[0]
            kept: list[str] = []
            for seg in segments:
                if not kept:
                    kept.append(seg)
                    continue
                prev = kept[-1]
                if _PROGRESS_BAR.search(seg) and _PROGRESS_BAR.search(prev):
                    kept[-1] = seg
                else:
                    kept.append(seg)
            return "\n".join(kept) if kept else ""

        def _flush():
            if buffer:
                log_fn("\n".join(buffer))
                buffer.clear()

        check_cancel = get_cancel_checker()
        while not channel.exit_status_ready():
            if check_cancel is not None and check_cancel():
                log_fn("\n[deploy cancelled by user]")
                raise DeployCancelled()
            had_data = False
            if channel.recv_ready():
                data = channel.recv(buf_size).decode("utf-8", errors="replace")
                for line in data.split("\n"):
                    line = _clean(line)
                    if line:
                        all_output.append(line)
                        buffer.append(line)
                        if len(buffer) >= BATCH:
                            _flush()
                had_data = True
            if channel.recv_stderr_ready():
                err_data = channel.recv_stderr(buf_size).decode("utf-8", errors="replace")
                for line in err_data.split("\n"):
                    line = _clean(line)
                    if line:
                        all_output.append(line)
                        buffer.append(line)
                        if len(buffer) >= BATCH:
                            _flush()
                had_data = True
            if not had_data:
                time.sleep(0.005)

        try:
            exit_code = channel.recv_exit_status()
        except Exception:
            exit_code = 1

        for _ in range(5):
            had = False
            while channel.recv_ready():
                data = channel.recv(buf_size).decode("utf-8", errors="replace")
                for line in data.split("\n"):
                    line = _clean(line)
                    if line:
                        all_output.append(line)
                        buffer.append(line)
                had = True
            while channel.recv_stderr_ready():
                err_data = channel.recv_stderr(buf_size).decode("utf-8", errors="replace")
                for line in err_data.split("\n"):
                    line = _clean(line)
                    if line:
                        all_output.append(line)
                        buffer.append(line)
                had = True
            if not had:
                break
            time.sleep(0.01)
        _flush()
        return "\n".join(all_output), exit_code
    finally:
        channel.close()


@dataclass
class DeployTarget:
    """部署目标配置

    SSH 模式 (mode):
      - docker:   docker pull/stop/rm/run (默认)
      - commands: options['commands'] 自定义脚本,{image} {tag} {project} 会被替换
      - ansible:  ansible-playbook {path} -e image={image} tag={tag} project={project}

    Compose 模式:
      - remote: cd {path} && IMAGE_TAG={tag} <compose> up -d (默认)
      - commands: options['commands']
    engine: docker / podman,空值表示由目标机探测

    K8s 模式:
      - apply: kubectl apply -f {path} (默认,有 path 时)
      - setimage: kubectl set image (无 path 时使用)
    """

    host: str = ""
    port: int = 22
    user: str = "root"
    password: str = ""
    ssh_key: str = ""
    path: str = ""
    mode: str = ""
    engine: str = ""
    options: dict = field(default_factory=dict)


@dataclass
class DeployResult:
    image: str
    status: str
    output: str = ""


class Deployer(ABC):
    """部署器抽象基类 -- 所有部署策略实现此接口"""

    @abstractmethod
    def name(self) -> str:
        """唯一标识符:ssh | compose | k8s"""
        ...

    @abstractmethod
    def deploy(
        self,
        target: DeployTarget,
        image: str,
        project: str,
        tag: str,
        callback=None,
    ) -> DeployResult:
        """执行部署,同步方法(由调用方负责线程池包装)
        callback: 可选回调函数,用于实时推送部署进度,签名: callback(message)
        """
        ...

    def validate(self, _target: DeployTarget) -> str | None:
        """校验目标参数是否有效,返回 None 通过,否则返回错误信息"""
        return None

    def supports(self, deploy_type: str) -> bool:
        """是否匹配部署类型"""
        return deploy_type == self.name()

    def stop(self, target: DeployTarget, project: str, **kwargs) -> dict:
        """停止服务.返回 {'success': bool, 'output': str}.
        默认抛出 NotImplementedError,子类按需覆盖.
        """
        raise NotImplementedError(f"{self.name()} deployer does not support stop")

    def _log(self, callback, message):
        """辅助方法:调用回调输出日志,如果 callback 为 None 则忽略"""
        if callable(callback):
            callback(message)
