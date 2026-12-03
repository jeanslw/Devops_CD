"""容器 Compose 部署器 - IMAGE/TAG 双变量,支持 --env-file"""

import logging
import shlex

from backend.config import settings
from backend.deploy_log import S
from backend.services.registry_provider import registry_base_url, registry_is_insecure

from .base import (
    Deployer,
    DeployResult,
    DeployTarget,
    _exec_on,
    detect_container_engine,
    retry_idempotent,
    split_image_ref,
    ssh_exec_stream,
    ssh_session,
    validate_tag,
)
from .registry_insecure import ensure_insecure_registry, guidance, is_plain_http_registry_error

logger = logging.getLogger(__name__)


class ComposeDeployer(Deployer):
    """Compose 部署:.env 写入 IMAGE + TAG,与 K8s 变量对齐"""

    def name(self) -> str:
        return "compose"

    def deploy(
        self,
        target: DeployTarget,
        image: str,
        project: str,
        tag: str,
        callback=None,
    ) -> DeployResult:
        if not target.host:
            return DeployResult(image=image, status="failed", output="Missing target host")

        mode = target.mode or "remote"
        image_name = split_image_ref(image)[0]  # hub.abc.com/project/app
        validate_tag(tag)

        if mode == "commands":
            template = target.options.get("commands", "")
            if not template:
                return DeployResult(image=image, status="failed", output="Missing custom commands")
            cmd = (
                template.replace("{image}", shlex.quote(image))
                .replace("{image_name}", shlex.quote(image_name))
                .replace("{tag}", shlex.quote(tag))
                .replace("{project}", shlex.quote(project))
            )
            try:
                with ssh_session(target, settings.ssh_timeout) as ssh:
                    self._log(callback, S("deploy_log.starting_deploy"))
                    output, exit_code = self._ssh_exec_stream(ssh, cmd, callback)
                    status = "ok" if exit_code == 0 else "failed"
                    return DeployResult(image=image, status=status, output=output)
            except Exception as e:
                logger.error("Compose commands deploy failed", exc_info=e)
                self._log(callback, S("deploy_log.deploy_error", error=str(e)))
                return DeployResult(image=image, status="failed", output=str(e))

        # ── remote 模式:标准 Compose 流程 ──
        if not target.path:
            return DeployResult(image=image, status="failed", output="Missing compose path")

        yaml_content = target.options.get("yaml_content", "")
        env_file = target.options.get("env_file", "")

        try:
            project_short = project.split("/")[-1]
            path_q = shlex.quote(target.path)
            with ssh_session(target, settings.ssh_timeout) as ssh:
                engine = detect_container_engine(ssh, target.engine)
                cli = engine.cli
                compose = engine.compose
                auth_flag = "--authfile $HOME/.config/containers/auth.json " if cli == "podman" else ""
                auth_env = "REGISTRY_AUTH_FILE=$HOME/.config/containers/auth.json " if cli == "podman" else ""
                self._log(callback, S("deploy_log.verifying_path"))
                path_check = self._ssh_run(ssh, f"test -d {path_q} && echo 'OK' || echo 'NOT_FOUND'", image)
                if path_check.output.strip() != "OK":
                    self._log(callback, S("deploy_log.path_not_found", path=target.path))
                    return DeployResult(
                        image=image, status="failed", output=f"Deploy failed: path not found - {target.path}"
                    )
                self._log(callback, S("deploy_log.path_ok", path=target.path))

                if yaml_content:
                    self._log(callback, S("deploy_log.uploading_yaml"))
                    content = (
                        yaml_content.replace("{image}", image)
                        .replace("{image_name}", image_name)
                        .replace("{tag}", tag)
                        .replace("{project}", project)
                    )
                    err = self._upload_file(ssh, target, content)
                    if err:
                        self._log(callback, S("deploy_log.yaml_upload_fail", error=err))
                        return DeployResult(image=image, status="failed", output=f"YAML upload failed: {err}")
                    self._log(callback, S("deploy_log.yaml_upload_ok"))

                self._log(callback, S("deploy_log.writing_env", image=image_name, tag=tag))
                if env_file:
                    env_flag = f"--env-file {shlex.quote(env_file)}"
                else:
                    env_file = ".env"
                    env_flag = ""
                env_file_q = shlex.quote(env_file)

                def _rewrite_env(image_ref: str) -> str:
                    payload = shlex.quote(f"IMAGE={image_ref}\nTAG={tag}\n")
                    return (
                        f"cd {path_q} && touch {env_file_q} && "
                        f"(grep -v -e '^IMAGE=' -e '^TAG=' {env_file_q} 2>/dev/null || true) > {env_file_q}.tmp && "
                        f"printf %s {payload} >> {env_file_q}.tmp && "
                        f"mv {env_file_q}.tmp {env_file_q}"
                    )

                self._ssh_run(ssh, _rewrite_env(image_name), image)

                out, _, _ = _exec_on(ssh, f"cd {path_q} && cat {env_file_q}")
                if image_name not in out or tag not in out:
                    self._log(callback, S("deploy_log.env_write_fail"))
                    return DeployResult(image=image, status="failed", output=f".env write failed:\n{out}")

                registry = registry_base_url()
                has_creds = bool(
                    getattr(settings, "registry_user", None) and getattr(settings, "registry_password", None)
                )

                is_private = bool(registry) and image_name.startswith(registry + "/")
                dh_image = image_name[len(registry) + 1 :] if is_private else image_name
                plain_http = is_private and registry_is_insecure()
                tls_flag = "--tls-verify=false " if cli == "podman" and plain_http else ""

                def _image_exists(img):
                    r = self._ssh_run(
                        ssh,
                        f"{cli} image inspect {shlex.quote(img + ':' + tag)} > /dev/null 2>&1 "
                        "&& echo 'EXISTS' || echo 'NOT_FOUND'",
                        img,
                    )
                    return r.output.strip() == "EXISTS"

                def _remote_manifest_digest(img):
                    """获取远程 registry 的 manifest digest(仅拉 manifest,不下载层)"""
                    r = self._ssh_run(
                        ssh,
                        f"timeout 10 {cli} manifest inspect {tls_flag}{shlex.quote(img + ':' + tag)} 2>&1 "
                        "| grep -oE 'sha256:[a-f0-9]{64}' | head -1",
                        img,
                    )
                    d = r.output.strip()
                    return d if d and d.startswith("sha256:") and len(d) == 71 else ""

                def _local_has_digest(img, digest):
                    """本地镜像是否包含指定的 registry digest"""
                    r = self._ssh_run(
                        ssh,
                        f"{cli} image inspect {shlex.quote(img + ':' + tag)} "
                        "--format '{{.RepoDigests}}' 2>/dev/null",
                        img,
                    )
                    return f"@{digest}" in r.output

                def _needs_pull(img):
                    """决定是否需要 pull:
                    - 本地没镜像 → 拉
                    - remote digest 与本地一致 → 跳过
                    - 其余情况 → 拉
                    """
                    if not _image_exists(img):
                        self._log(callback, S("deploy_log.image_not_local_will_pull"))
                        return True
                    remote = _remote_manifest_digest(img)
                    if not remote:
                        self._log(callback, S("deploy_log.no_remote_digest_will_pull"))
                        return True
                    if _local_has_digest(img, remote):
                        self._log(callback, S("deploy_log.image_up_to_date"))
                        return False
                    return True

                if plain_http:
                    self._log(callback, S("deploy_log.registry_insecure_check", registry=registry))
                    check = ensure_insecure_registry(ssh, registry, allow_auto=settings.registry_insecure_auto, cli=cli)
                    if not check.ok:
                        self._log(callback, S("deploy_log.registry_insecure_blocked", registry=registry))
                        return DeployResult(
                            image=image,
                            status="failed",
                            output=(
                                f"Registry {registry} is declared as plain HTTP by the Glue contract "
                                f"(registry_url starts with http://) and the target {cli} runtime does not "
                                f"allow it.\n\n{check.detail}"
                            ),
                        )
                    if check.auto_fixed:
                        self._log(callback, S("deploy_log.registry_insecure_auto_fixed", registry=registry))
                    else:
                        self._log(callback, S("deploy_log.registry_insecure_ok", registry=registry))

                if is_private and has_creds:
                    self._log(callback, S("deploy_log.registry_login", registry=registry))
                    login_out = self._ssh_run(
                        ssh,
                        f"echo {shlex.quote(settings.registry_password)} | {cli} login {tls_flag}{auth_flag}{shlex.quote(registry)} -u {shlex.quote(settings.registry_user or '')} --password-stdin 2>&1",
                        image,
                    )
                    if "Login Succeeded" in login_out.output:
                        self._log(callback, S("deploy_log.registry_login_ok"))
                    else:
                        self._log(callback, S("deploy_log.registry_login_fail"))
                elif is_private and not has_creds:
                    self._log(callback, S("deploy_log.registry_no_creds"))

                if _needs_pull(image_name):
                    self._log(callback, S("deploy_log.pulling_image"))
                    pull_text, _ = self._ssh_exec_stream(
                        ssh,
                        f"cd {path_q} && COLUMNS=512 timeout 600 {auth_env}{compose} pull {shlex.quote(project_short)} 2>&1",
                        callback,
                    )
                else:
                    pull_text = ""
                pull_ok = _image_exists(image_name)

                if not pull_ok and is_private and is_plain_http_registry_error(pull_text):
                    self._log(callback, S("deploy_log.registry_insecure_blocked", registry=registry))
                    return DeployResult(
                        image=image,
                        status="failed",
                        output=(
                            f"Image pull failed: registry {registry} is plain HTTP but not allowed by the "
                            f"target {cli} runtime (no Docker Hub fallback for this failure).\n\n"
                            f"{pull_text}\n\n{guidance(registry, cli=cli)}"
                        ),
                    )

                if not pull_ok and is_private:
                    self._log(callback, S("deploy_log.fallback_dockerhub", image=dh_image))
                    self._ssh_run(ssh, _rewrite_env(dh_image), image)
                    if _needs_pull(dh_image):
                        self._log(callback, S("deploy_log.pulling_image"))
                        dh_pull, _ = self._ssh_exec_stream(
                            ssh,
                            f"cd {path_q} && COLUMNS=512 timeout 600 {auth_env}{compose} pull {shlex.quote(project_short)} 2>&1",
                            callback,
                        )
                        pull_text += "\n" + dh_pull
                    pull_ok = _image_exists(dh_image)
                    if not pull_ok:
                        self._log(callback, S("deploy_log.pull_failed_all"))
                        return DeployResult(
                            image=image,
                            status="failed",
                            output=f"Image pull failed (both private registry and Docker Hub):\n\n{pull_text}",
                        )

                if not pull_ok:
                    self._log(callback, S("deploy_log.pull_failed"))
                    return DeployResult(image=image, status="failed", output=f"Image pull failed:\n\n{pull_text}")

                pull_lines = [line for line in pull_text.split("\n") if line.strip()]
                pull_clean = []
                img_digest = ""
                img_status = ""
                try:
                    inspect_image = dh_image if _image_exists(dh_image) else image_name
                    inspect_q = shlex.quote(inspect_image)
                    dig, _, _ = _exec_on(
                        ssh, f"{cli} image inspect --format '{{{{index .RepoDigests 0}}}}' {inspect_q} 2>/dev/null"
                    )
                    if dig.strip():
                        img_digest = dig.strip()
                    tag_full, _, _ = _exec_on(
                        ssh, f"{cli} image inspect --format '{{{{index .RepoTags 0}}}}' {inspect_q} 2>/dev/null"
                    )
                    if tag_full.strip():
                        img_status = tag_full.strip()
                except Exception:
                    pass
                if img_digest:
                    self._log(callback, S("deploy_log.image_digest", digest=img_digest))
                    pull_clean.append(f"Digest: {img_digest}")
                if img_status:
                    self._log(callback, S("deploy_log.image_status", status=img_status))
                    pull_clean.append(f"Status: Downloaded newer image for {img_status}")
                for line in pull_lines:
                    low = line.lower()
                    if "digest:" in low or "status:" in low:
                        continue
                    pull_clean.append(line)
                pull_summary = "\n".join(pull_clean)

                self._log(callback, S("deploy_log.checking_version"))
                before = self._ssh_run(
                    ssh,
                    f"cd {path_q} && {cli} ps --format '{{{{.Names}}}} {{{{.Image}}}}' 2>/dev/null "
                    f"| grep -F -- {shlex.quote(project_short)}",
                    image,
                )
                self._log(callback, S("deploy_log.current_version"))
                self._log(callback, before.output or S("deploy_log.no_output"))

                self._log(callback, S("deploy_log.starting_deploy"))
                up_cmd = f"cd {path_q} && {compose} {env_flag} up -d --force-recreate {shlex.quote(project_short)} 2>&1"
                deploy_text, up_ec = retry_idempotent(
                    lambda: self._ssh_exec_stream(ssh, up_cmd, callback),
                    attempts=settings.deploy_retry_attempts,
                    delay=settings.deploy_retry_delay,
                    log_fn=lambda n: self._log(
                        callback,
                        S("deploy_log.retry_attempt", attempt=n, max_attempts=settings.deploy_retry_attempts),
                    ),
                )

                self._log(callback, S("deploy_log.waiting_container"))
                self._ssh_run(ssh, "sleep 3", image)

                running = self._ssh_run(
                    ssh,
                    f"cd {path_q} && {cli} ps --format '{{{{.Names}}}} {{{{.Image}}}}' 2>/dev/null "
                    f"| grep -F -- {shlex.quote(project_short)}",
                    image,
                )
                if not running.output.strip():
                    running = self._ssh_run(
                        ssh,
                        f"{cli} ps --format '{{{{.Names}}}} {{{{.Image}}}}' 2>/dev/null | grep -F -- {shlex.quote(project_short)}",
                        image,
                    )

                if up_ec == 0 and running.output and tag in running.output:
                    self._log(callback, S("deploy_log.container_started"))
                    result = DeployResult(
                        image=image,
                        status="ok",
                        output=f"Pull output:\n{pull_summary}\n---\nBefore version:\n{before.output or '(none)'}\n\nDeploy output:\n{deploy_text}\n\nAfter version:\n{running.output}\n\nVerification: ✅ Deploy succeeded!",
                    )
                    self._log(callback, S("deploy_log.after_version"))
                    self._log(callback, running.output)
                    self._log(callback, S("deploy_log.verify_ok"))
                elif not running.output.strip():
                    self._log(callback, S("deploy_log.container_failed"))
                    result = DeployResult(
                        image=image,
                        status="failed",
                        output=f"Before version:\n{before.output or '(none)'}\n\nDeploy output:\n{deploy_text}\n\nAfter version: (no running container)\n\nVerification: ❌ Deploy failed! (container not started)",
                    )
                    self._log(callback, S("deploy_log.after_version_none"))
                    self._log(callback, S("deploy_log.verify_fail_container"))
                elif all(s not in deploy_text.lower() for s in ["up", "starting", "started", "created"]):
                    self._log(callback, S("deploy_log.container_failed"))
                    result = DeployResult(
                        image=image,
                        status="failed",
                        output=f"Before version:\n{before.output or '(none)'}\n\nDeploy output:\n{deploy_text}\n\nAfter version:\n{running.output or '(none)'}\n\nVerification: ❌ Deploy failed!",
                    )
                    self._log(callback, S("deploy_log.after_version"))
                    self._log(callback, running.output or S("deploy_log.no_output"))
                    self._log(callback, S("deploy_log.verify_fail"))
                else:
                    self._log(callback, S("deploy_log.container_failed"))
                    result = DeployResult(
                        image=image,
                        status="failed",
                        output=f"Before version:\n{before.output or '(none)'}\n\nDeploy output:\n{deploy_text}\n\nAfter version:\n{running.output}\n\nVerification: ❌ Deploy failed! (version mismatch)",
                    )
                    self._log(callback, S("deploy_log.after_version"))
                    self._log(callback, running.output)
                    self._log(callback, S("deploy_log.verify_fail_version"))
        except Exception as e:
            logger.error("Compose deploy failed", exc_info=e)
            self._log(callback, S("deploy_log.deploy_error", error=str(e)))
            return DeployResult(image=image, status="failed", output=str(e))
        return result

    def _upload_file(self, ssh, target: DeployTarget, content: str) -> str | None:
        """SFTP 写文件.返回 None=成功,返回 str=错误信息"""
        try:
            ssh.exec_command(f"mkdir -p {shlex.quote(target.path)}")
            sftp = ssh.open_sftp()
            try:
                with sftp.file(f"{target.path}/docker-compose.yml", "w") as f:
                    f.write(content)
            finally:
                sftp.close()
            return None
        except Exception as e:
            logger.error("Compose _upload_file failed", exc_info=e)
            return "文件上传失败"

    def _ssh_run(self, ssh, cmd: str, image: str) -> DeployResult:
        try:
            out, err, _ = _exec_on(ssh, cmd)
            return DeployResult(
                image=image,
                status="ok",
                output=(out or err)[: settings.log_truncate_chars],
            )
        except Exception as e:
            logger.error("Compose _ssh_run failed", exc_info=e)
            return DeployResult(image=image, status="failed", output="命令执行失败")

    def _ssh_exec_stream(self, ssh, cmd: str, callback) -> tuple[str, int]:
        """实时流式执行命令(委托给共享实现),返回 (output, exit_code)"""
        return ssh_exec_stream(ssh, cmd, lambda msg: self._log(callback, msg))

    def stop(self, target: DeployTarget, project: str, **kwargs) -> dict:
        """停止服务:Compose down"""
        target_path = kwargs.get("target_path", "")
        if not target_path:
            return {"success": False, "output": "Compose stop: missing target_path"}
        try:
            with ssh_session(target, settings.ssh_timeout) as ssh:
                engine = detect_container_engine(ssh, target.engine)
                cmd = f"cd {shlex.quote(target_path)} && {engine.compose} down"
                _, stdout, stderr = ssh.exec_command(cmd, timeout=settings.ssh_timeout)
                out = stdout.read().decode(errors="replace").strip()
                err = stderr.read().decode(errors="replace").strip()
                exit_code = stdout.channel.recv_exit_status()
                return {"success": exit_code == 0, "output": (out or err)[: settings.log_truncate_chars]}
        except Exception as ex:
            logger.error("Compose stop failed", exc_info=ex)
            return {"success": False, "output": "Stop service failed, please contact administrator"}

    def validate(self, target: DeployTarget) -> str | None:
        if not target.host:
            return "SSH target host is required"
        if target.mode == "commands":
            if not target.options.get("commands"):
                return "Custom commands are required"
        else:
            if not target.path:
                return "Compose path is required"
        return None
