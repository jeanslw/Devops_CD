"""部署器 mock 测试 -- 不依赖真实 SSH / K8s / ArgoCD / Docker / Ansible.

用 unittest.mock 伪造 SSH 连接,paramiko channel 与 requests,验证四个部署功能
(argocd / fluxcd / ansible(ssh) / docker(compose))的编排逻辑.

约定:
  - 已修复的 bug 用回归断言固化(修复后行为),防止回退.
  - 纯函数(YAML 渲染 / 参数解析 / 镜像切分)走正确性断言.

运行(纯标准库 unittest,无需 pytest):
    .venv/Scripts/python.exe backend/tests/test_deployers_mock.py
"""

import json
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# 允许 `python backend/tests/test_deployers_mock.py` 直接运行时找到 backend 包
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import shlex

from backend.deploy_run import normalize_deploy_status, normalize_rollback_type
from backend.deployers.base import DeployTarget, InvalidTag, retry_idempotent, split_image_ref, validate_tag
from backend.deployers.compose import ComposeDeployer
from backend.deployers.k8s_argocd import ArgoCDDeployer, _image_applied, _parse_rfc3339
from backend.deployers.k8s_fluxcd import (
    _build_flux_image_patch,
    _deploy_image_matches,
    _discover_flux_resource,
)
from backend.deployers.k8s_kubectl import KubectlDeployer
from backend.deployers.k8s_utils import _get_deployment_name, _render_k8s_yaml
from backend.deployers.ssh import SSHDeployer


# ─────────────────────────────────────────────────────────────
# Fake SSH / HTTP 对象
# ─────────────────────────────────────────────────────────────
class FakeChannel:
    def __init__(self, exit_code=0):
        self.exit_code = exit_code

    def recv_exit_status(self):
        return self.exit_code


class FakeStream:
    def __init__(self, data="", exit_code=0):
        self._data = data.encode() if isinstance(data, str) else (data or b"")
        self.channel = FakeChannel(exit_code)

    def read(self):
        return self._data


class FakeSSH:
    """handler(cmd) -> (stdout, stderr, exit_code)."""

    def __init__(self, handler=None, engine_flags=None):
        self._handler = handler
        self._engine_flags = engine_flags
        self.commands = []

    def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "CD_ENGINE_PODMAN" in cmd:
            flags = self._engine_flags if self._engine_flags is not None else "CD_ENGINE_DOCKER=1\nCD_COMPOSE_V1=1"
            out, err, ec = flags, "", 0
        else:
            out, err, ec = self._handler(cmd) if self._handler else ("", "", 0)
        return (None, FakeStream(out, ec), FakeStream(err, ec))

    def close(self):
        pass


class _Resp:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = text

    def json(self):
        return self._json


# ─────────────────────────────────────────────────────────────
# 纯函数正确性(回归保护)
# ─────────────────────────────────────────────────────────────
class TestPureHelpers(unittest.TestCase):
    def test_render_k8s_yaml_placeholders(self):
        # 仓库地址来自 Glue 契约(registry_base_url 已无本地 env 兜底),测试直接打桩契约取值
        with patch("backend.deployers.k8s_utils.registry_base_url", return_value="hub.example.com"):
            yaml = "image: {IMAGE_NAME}:{TAG}\nfull: {IMAGE}:{TAG}\nplain: {IMAGE}\ntag: {TAG}"
            out = _render_k8s_yaml(yaml, "hub.example.com/repo/app:v1.0", "v2.0")
        self.assertIn("image: hub.example.com/repo/app:v2.0", out)
        self.assertIn("full: hub.example.com/repo/app:v2.0", out)
        self.assertNotIn("{IMAGE", out)
        self.assertNotIn("{TAG", out)

    def test_render_k8s_yaml_ported_registry_rsplit(self):
        with patch("backend.deployers.k8s_utils.registry_base_url", return_value="hub.example.com:5000"):
            out = _render_k8s_yaml("i: {IMAGE}", "hub.example.com:5000/repo/app:v1.0", "v2.0")
        self.assertIn("hub.example.com:5000/repo/app:v2.0", out)

    def test_render_k8s_yaml_digest_is_not_tagged(self):
        # digest 引用已固定内容,不能再拼 tag,否则渲染出 repo@sha256:xxx:v2.0 非法引用
        with patch("backend.deployers.k8s_utils.registry_base_url", return_value="hub.example.com"):
            out = _render_k8s_yaml(
                "full: {IMAGE}:{TAG}\nname: {IMAGE_NAME}",
                "hub.example.com/repo/app@sha256:abc123",
                "v2.0",
            )
        self.assertIn("full: hub.example.com/repo/app@sha256:abc123", out)
        self.assertIn("name: hub.example.com/repo/app", out)
        self.assertNotIn("@sha256:abc123:v2.0", out)

    def test_get_deployment_name(self):
        yaml = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: myapp\n"
        self.assertEqual(_get_deployment_name(yaml), "myapp")

    def test_split_image_ref_ported_registry(self):
        # 带端口 registry:从最后一个冒号切分,仓库/标签都不被端口破坏
        self.assertEqual(
            split_image_ref("hub.example.com:5000/repo/app:v1.0"), ("hub.example.com:5000/repo/app", "v1.0")
        )

    def test_split_image_ref_no_tag(self):
        self.assertEqual(split_image_ref("hub.example.com/repo/app"), ("hub.example.com/repo/app", ""))

    def test_split_image_ref_plain(self):
        self.assertEqual(split_image_ref("app:v1.0"), ("app", "v1.0"))

    def test_parse_command_options_inventory(self):
        from backend.services.deploy_service import _parse_command_options

        opts = _parse_command_options("ansible-playbook site.yml|INV|prod/hosts")
        self.assertEqual(opts["commands"], "ansible-playbook site.yml")
        self.assertEqual(opts["inventory"], "prod/hosts")

    def test_parse_server_ids(self):
        from backend.exceptions import ValidationError
        from backend.services.deploy_service import _parse_server_ids

        self.assertEqual(_parse_server_ids(" 1, 2,2,3 "), [1, 2, 3])
        self.assertEqual(_parse_server_ids(""), [])
        for raw in ("1,abc,3", "1,,3", "0", "-1"):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                _parse_server_ids(raw)


# ─────────────────────────────────────────────────────────────
# Ansible / SSH 部署器(ssh.py)
# ─────────────────────────────────────────────────────────────
class TestSSHDeployer(unittest.TestCase):
    def _deploy(self, mode, commands="", path="", exit_code=0):
        target = DeployTarget(
            host="1.2.3.4",
            user="root",
            path=path,
            mode=mode,
            options={"commands": commands, "inventory": "prod/hosts"},
        )
        fake = FakeSSH()
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        with (
            patch("backend.deployers.ssh.ssh_session", return_value=session),
            patch("backend.deployers.ssh.ssh_exec_stream", return_value=("command output", exit_code)),
        ):
            return SSHDeployer().deploy(target, "hub.example.com/app:v1.0", "group/app", "v1.0")

    def test_commands_mode_exit_code_failure(self):
        # 修复后:远程命令 exit!=0 判为 failed
        r = self._deploy("commands", commands="exit 1", exit_code=1)
        self.assertEqual(r.status, "failed")

    def test_commands_mode_exit_code_success(self):
        r = self._deploy("commands", commands="echo ok", exit_code=0)
        self.assertEqual(r.status, "ok")

    def test_ansible_mode_exit_code_failure(self):
        # 修复后:ansible-playbook 失败(exit!=0)判为 failed
        r = self._deploy("ansible", path="/opt/ansible/deploy.yml", exit_code=2)
        self.assertEqual(r.status, "failed")

    def test_stop_checks_exit_code(self):
        # 修复后:stop 检查命令 exit code,非 0 报失败
        target = DeployTarget(host="1.2.3.4", user="root")
        fake = FakeSSH(handler=lambda cmd: ("", "stop failed", 1))
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        with patch("backend.deployers.ssh.ssh_session", return_value=session):
            r = SSHDeployer().stop(target, "group/app", commands="systemctl stop app", tag="v1.0")
        self.assertFalse(r["success"])
        self.assertIn("stop failed", r["output"])


# ─────────────────────────────────────────────────────────────
# Docker Compose 部署器(compose.py)
# ─────────────────────────────────────────────────────────────
class TestComposeDeployer(unittest.TestCase):
    def test_commands_mode_exit_code_failure(self):
        # 修复后:commands 模式以命令 exit code 判定成败
        target = DeployTarget(host="1.2.3.4", user="root", mode="commands", options={"commands": "exit 1"})
        fake = FakeSSH()
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", return_value=("command failed", 1)),
        ):
            r = ComposeDeployer().deploy(target, "hub.example.com/app:v1.0", "group/app", "v1.0")
        self.assertEqual(r.status, "failed")

    def test_ssh_run_prefers_stdout(self):
        # 修复后:_ssh_run 返回 (out or err),stdout 优先级高于 stderr.
        def handler(cmd):
            return ("STDOUT_REAL_RESULT", "STDERR_BENIGN_WARNING", 0)

        r = ComposeDeployer()._ssh_run(FakeSSH(handler), "cmd", "img")
        self.assertEqual(r.output, "STDOUT_REAL_RESULT")

    def test_stop_checks_exit_code(self):
        # 修复后:stop 检查 docker-compose down 的 exit code
        target = DeployTarget(host="1.2.3.4", user="root")
        fake = FakeSSH(handler=lambda cmd: ("", "compose file not found", 1))
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        with patch("backend.deployers.compose.ssh_session", return_value=session):
            r = ComposeDeployer().stop(target, "app", target_path="/bad/path")
        self.assertFalse(r["success"])
        self.assertIn("compose file not found", r["output"])

    def _run_remote(self, target, handler=None, engine_flags=None, stream_result=("Started", 0), registry=""):
        fake = FakeSSH(handler, engine_flags=engine_flags)
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        stream_cmds = []

        def fake_stream(ssh, cmd, *a, **k):
            stream_cmds.append(cmd)
            return stream_result

        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", side_effect=fake_stream),
            patch("backend.deployers.compose.registry_base_url", return_value=registry),
            patch("backend.deployers.compose.registry_is_insecure", return_value=False),
        ):
            result = ComposeDeployer().deploy(target, "hub.example.com/app:v1.0", "group/app", "v1.0")
        return result, fake.commands + stream_cmds

    def _remote_handler(self, cmd):
        if cmd.startswith("test -d"):
            return ("OK", "", 0)
        if "grep -v -e '^IMAGE='" in cmd:
            return ("", "", 0)
        if " cat " in cmd and ".env" in cmd:
            return ("IMAGE=hub.example.com/app\nTAG=v1.0\n", "", 0)
        if "login" in cmd:
            return ("Login Succeeded", "", 0)
        if "image inspect" in cmd and "echo 'EXISTS'" in cmd:
            return ("EXISTS", "", 0)
        if "manifest inspect" in cmd:
            return ("", "", 0)
        if "ps --format" in cmd:
            return ("app hub.example.com/app:v1.0", "", 0)
        return ("", "", 0)

    def test_remote_version_check_uses_ps_format(self):
        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        result, cmds = self._run_remote(target, self._remote_handler)
        self.assertEqual(result.status, "ok", result.output)
        ps_cmds = [c for c in cmds if "ps --format" in c]
        self.assertEqual(len(ps_cmds), 2)
        self.assertTrue(all("docker ps --format '{{.Names}} {{.Image}}'" in c for c in ps_cmds))
        self.assertFalse(any("xargs docker inspect" in c for c in cmds))

    def test_remote_with_podman_engine_uses_podman_commands(self):
        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app", engine="podman")
        flags = "CD_ENGINE_PODMAN=1\nCD_COMPOSE_PODMAN=1"
        result, cmds = self._run_remote(target, self._remote_handler, flags)
        self.assertEqual(result.status, "ok", result.output)
        normalized = "\n".join(" ".join(c.split()) for c in cmds)
        self.assertIn("podman image inspect", normalized)
        self.assertIn("podman compose pull", normalized)
        self.assertIn("podman compose up", normalized)
        self.assertIn("podman ps --format '{{.Names}} {{.Image}}'", normalized)
        self.assertNotIn("xargs docker inspect", normalized)
        self.assertFalse(any("docker image inspect" in c for c in cmds[1:]))

    def test_remote_with_both_engines_requires_explicit_type(self):
        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        flags = "CD_ENGINE_DOCKER=1\nCD_ENGINE_PODMAN=1\nCD_COMPOSE_V1=1\nCD_COMPOSE_PODMAN=1"
        result, cmds = self._run_remote(target, self._remote_handler, flags)
        self.assertEqual(result.status, "failed")
        self.assertIn("select the server type explicitly", result.output)
        self.assertEqual(len(cmds), 1)

    def test_remote_podman_compose_binary_login_uses_authfile(self):
        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app", engine="podman")
        flags = "CD_ENGINE_PODMAN=1\nCD_COMPOSE_PODMAN_BIN=1"
        with (
            patch("backend.config.settings.registry_user", "ci-user"),
            patch("backend.config.settings.registry_password", "ci-pass"),
        ):
            result, cmds = self._run_remote(target, self._remote_handler, flags, registry="hub.example.com")
        self.assertEqual(result.status, "ok", result.output)
        login = [c for c in cmds if "login" in c]
        self.assertEqual(len(login), 1)
        self.assertIn("podman login", login[0])
        self.assertIn("--authfile $HOME/.config/containers/auth.json", login[0])
        self.assertIn("podman-compose pull", " ".join(" ".join(c.split()) for c in cmds))


# ─────────────────────────────────────────────────────────────
# Argo CD 部署器(k8s_argocd.py)
# ─────────────────────────────────────────────────────────────
class TestArgoCD(unittest.TestCase):
    def _req(self):
        return types.SimpleNamespace(api_url="https://argocd:30443")

    def _deploy(self, image, app_spec) -> tuple[dict, dict]:
        app = {"spec": app_spec, "status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
        mock_get = MagicMock(return_value=_Resp(200, app))
        mock_put = MagicMock(return_value=_Resp(200))
        mock_post = MagicMock(return_value=_Resp(200))
        with (
            patch("requests.get", mock_get),
            patch("requests.put", mock_put),
            patch("requests.post", mock_post),
            patch("time.sleep", return_value=None),
        ):
            result = ArgoCDDeployer().deploy(self._req(), image, "group/app", "argocd-host", pwd="token")
        patch_body = mock_put.call_args.kwargs.get("json")
        # 这些用例的契约就是部署成功且发出 sync PUT;原生 assert 同时完成静态类型收窄
        assert result is not None
        assert patch_body is not None
        return result, patch_body

    def test_helm_branch_uses_last_colon_for_tag(self):
        result, patch_body = self._deploy("hub.example.com/repo/app:v1.0", {"source": {"helm": {"parameters": []}}})
        params = patch_body["spec"]["source"]["helm"]["parameters"]
        self.assertEqual({p["name"]: p["value"] for p in params}["image.tag"], "v1.0")
        self.assertTrue(result["success"])

    def test_kustomize_ported_registry_rsplit(self):
        # 修复后:registry 带端口时 newName/newTag 用 rsplit 正确切分
        _, patch_body = self._deploy("hub.example.com:5000/repo/app:v1.0", {"source": {"kustomize": {"images": []}}})
        images = patch_body["spec"]["source"]["kustomize"]["images"][0]
        self.assertEqual(images["newName"], "hub.example.com:5000/repo/app")
        self.assertEqual(images["newTag"], "v1.0")

    def test_stop_without_api_url_falls_back_to_host(self):
        # 修复后:DeployRequest 无 api_url 不再抛 AttributeError,回退 https://{host}
        from backend.models.requests import DeployRequest

        req = DeployRequest(project="group/app", tag="v1")
        mock_delete = MagicMock(return_value=_Resp(200))
        with patch("requests.delete", mock_delete):
            r = ArgoCDDeployer().stop(req=req, project="group/app", host="argocd-host", pwd="token")
        self.assertTrue(r["success"])
        self.assertIn("https://argocd-host", mock_delete.call_args.args[0])

    def test_stop_uses_api_url_when_provided(self):
        req = types.SimpleNamespace(api_url="https://argocd-custom:1234")
        mock_delete = MagicMock(return_value=_Resp(200))
        with patch("requests.delete", mock_delete):
            ArgoCDDeployer().stop(req=req, project="group/app", host="argocd-host", pwd="token")
        self.assertIn("https://argocd-custom:1234", mock_delete.call_args.args[0])

    def test_rollback_waits_until_revision_moves_off_previous_revision(self):
        req = self._req()
        initial = {
            "status": {
                "history": [{"id": 1, "revision": "old-commit"}, {"id": 2, "revision": "current-commit"}],
                "health": {"status": "Healthy"},
                "sync": {"status": "Synced", "revision": "current-commit"},
            }
        }
        still_on_previous = {
            "status": {
                "health": {"status": "Healthy"},
                "sync": {"status": "Synced", "revision": "old-commit"},
            }
        }
        moved_away = {
            "status": {
                "health": {"status": "Healthy"},
                "sync": {"status": "Synced", "revision": "new-commit"},
            }
        }
        with (
            patch(
                "requests.get", side_effect=[_Resp(200, initial), _Resp(200, still_on_previous), _Resp(200, moved_away)]
            ),
            patch("requests.post", return_value=_Resp(200)),
            patch("time.sleep", return_value=None),
        ):
            result = ArgoCDDeployer().rollback(req, "group/app", "argocd-host", pwd="token")
        self.assertTrue(result["success"])

    def test_requires_synced_status_before_marking_success(self):
        req = self._req()
        app = {
            "spec": {"source": {"kustomize": {"images": []}}},
            "status": {"health": {"status": "Healthy"}, "sync": {"status": "OutOfSync"}},
        }
        with (
            patch("requests.get", MagicMock(return_value=_Resp(200, app))),
            patch("requests.put", MagicMock(return_value=_Resp(200))),
            patch("requests.post", MagicMock(return_value=_Resp(200))),
            patch("time.sleep", return_value=None),
        ):
            result = ArgoCDDeployer().deploy(
                req, "hub.example.com/repo/app:v1.0", "group/app", "argocd-host", pwd="token"
            )
        self.assertFalse(result["success"])
        self.assertIn("Sync status", result["output"])

    def test_requires_revision_advance_or_target_image(self):
        # Healthy/Synced 但 revision 未推进且目标镜像未落地时,不能判成功
        app = {
            "spec": {"source": {"kustomize": {"images": []}}},
            "status": {
                "health": {"status": "Healthy"},
                "sync": {"status": "Synced", "revision": "same-commit"},
                "operationState": {"phase": "Succeeded", "operation": {"sync": {"revision": "same-commit"}}},
                "summary": {"images": ["hub.example.com/repo/app:v1.0"]},
            },
        }
        with (
            patch("requests.get", MagicMock(return_value=_Resp(200, app))),
            patch("requests.put", MagicMock(return_value=_Resp(200))),
            patch("requests.post", MagicMock(return_value=_Resp(200))),
            patch("time.sleep", return_value=None),
        ):
            result = ArgoCDDeployer().deploy(
                self._req(), "hub.example.com/repo/app:v2.0", "group/app", "argocd-host", pwd="token"
            )
        self.assertFalse(result["success"])
        self.assertIn("revision", result["output"])

    def test_summary_short_image_name_matches_full_target(self):
        # Argo summary.images 常省略 registry 前缀,应仍能证明目标镜像已落地
        app = {
            "spec": {"source": {"kustomize": {"images": []}}},
            "status": {
                "health": {"status": "Healthy"},
                "sync": {"status": "Synced", "revision": "same-commit"},
                "summary": {"images": ["app:v2.0"]},
            },
        }
        with (
            patch("requests.get", MagicMock(return_value=_Resp(200, app))),
            patch("requests.put", MagicMock(return_value=_Resp(200))),
            patch("requests.post", MagicMock(return_value=_Resp(200))),
            patch("time.sleep", return_value=None),
        ):
            result = ArgoCDDeployer().deploy(
                self._req(), "hub.example.com/repo/app:v2.0", "group/app", "argocd-host", pwd="token"
            )
        self.assertTrue(result["success"], result["output"])

    def test_sync_finished_same_second_with_fraction_is_accepted(self):
        requested = _parse_rfc3339("2026-11-23T10:00:00Z")
        finished = _parse_rfc3339("2026-11-23T10:00:00.500Z")
        assert requested is not None and finished is not None
        self.assertGreaterEqual(finished, requested)
        self.assertTrue(_image_applied("app:v2.0", "hub.example.com/repo/app:v2.0"))
        self.assertFalse(_image_applied("app:v1.0", "hub.example.com/repo/app:v2.0"))


# ─────────────────────────────────────────────────────────────
# Flux CD 部署器(k8s_fluxcd.py)
# ─────────────────────────────────────────────────────────────
class TestFluxCD(unittest.TestCase):
    def test_discover_flux_resource_exact_match(self):
        def handler(cmd):
            if "helmrelease myapp" in cmd and "-o name" in cmd:
                return ("helmrelease.apps.toolkit.fluxcd.io/myapp", "", 0)
            return ("", "", 0)

        name, kind = _discover_flux_resource(FakeSSH(handler), "myapp", kind="helmrelease")
        self.assertEqual((name, kind), ("myapp", "helmrelease"))

    def test_discover_flux_resource_fallback_empty(self):
        _, kind = _discover_flux_resource(FakeSSH(lambda cmd: ("", "", 0)), "myapp", kind="helmrelease")
        self.assertEqual(kind, "")

    def test_build_flux_image_patch_accepts_string_entries(self):
        # 字符串条目不再触发 dict() 异常;匹配到的条目更新 tag
        patch_data = _build_flux_image_patch(
            "hub.example.com/repo/app",
            "v2.0",
            ["hub.example.com/repo/app=v1.0", "other/image=v9"],
        )
        images = patch_data["spec"]["images"]
        self.assertEqual(images[0], {"name": "hub.example.com/repo/app", "newTag": "v2.0"})
        self.assertEqual(images[1], {"name": "other/image", "newTag": "v9"})

    def test_build_flux_image_patch_matches_short_name(self):
        # Kustomization 内是短名时更新已有条目,不再追加重复 override
        patch_data = _build_flux_image_patch(
            "hub.example.com/repo/app",
            "v2.0",
            [{"name": "app", "newTag": "v1.0"}],
        )
        self.assertEqual(patch_data["spec"]["images"], [{"name": "app", "newTag": "v2.0"}])

    def test_deploy_image_matches_ignores_registry_prefix(self):
        self.assertTrue(_deploy_image_matches("hub.example.com/repo/app:v2.0", "repo/app", "v2.0"))
        self.assertTrue(_deploy_image_matches("app:v2.0", "hub.example.com/repo/app", "v2.0"))
        self.assertFalse(_deploy_image_matches("app:v1.0", "repo/app", "v2.0"))

    def test_build_flux_image_patch_keeps_existing_overrides(self):
        patch_data = _build_flux_image_patch(
            "hub.example.com/repo/app",
            "v2.0",
            [{"name": "other/image", "newTag": "v9"}, {"name": "hub.example.com/repo/app", "newTag": "v1"}],
        )
        self.assertIn("other/image", str(patch_data))
        self.assertIn("hub.example.com/repo/app", str(patch_data))
        self.assertIn("newTag", str(patch_data))
        self.assertIn("v2.0", str(patch_data))


# ─────────────────────────────────────────────────────────────
# 镜像 tag 白名单(deployers/base.py)- 命令注入第一道关
# ─────────────────────────────────────────────────────────────
class TestTagValidation(unittest.TestCase):
    VALID = ["v1.2.3", "V1.2.3", "123", "a-b_c.x", "release_2026.01.01", "a" * 128, "latest", "_x"]
    INVALID = [
        "",
        "v1;id",  # 命令分隔
        "$(id)",  # 命令替换
        "a|whoami",  # 管道
        "a`id`",  # 反引号
        "v1 latest",  # 空格
        "v1\nx",  # 换行
        "-bad",  # 连字符开头
        ".bad",  # 点开头
        "../x",  # 路径穿越
        "v1:latest",  # 冒号
        "a" * 129,  # 超长
        "ca#fe",  # #
        "x=y",  # =
    ]

    def test_accepts_oci_tags(self):
        for tag in self.VALID:
            self.assertEqual(validate_tag(tag), tag, tag)

    def test_rejects_shell_metachar_tags(self):
        for tag in self.INVALID:
            with self.assertRaises(InvalidTag, msg=tag):
                validate_tag(tag)

    def test_compose_rejects_malicious_tag_before_any_shell(self):
        # commands 模式:validate_tag 在任何 SSH 会话建立之前就应拒绝
        target = DeployTarget(host="1.2.3.4", user="root", mode="commands", options={"commands": "echo hi"})
        session = MagicMock()
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session) as p,
            self.assertRaises(InvalidTag),
        ):
            ComposeDeployer().deploy(target, "hub.example.com/app:bad;id", "group/app", "bad;id")
        p.assert_not_called()

    def test_compose_remote_env_rewrite_commands_no_sed(self):
        """直接驱动 remote 流程断言 .env 重写命令内容(上一用例的可执行版本)."""
        image_name = "hub.example.com/group/app"
        tag = "v1.2.3"
        project_short = "app"
        state = {"exists": 0, "ps": 0}
        captured = {}
        stream_cmds = []

        def handler(cmd):
            if cmd.startswith("test -d"):
                return ("OK", "", 0)
            if "grep -v -e '^IMAGE='" in cmd:
                captured["rewrite"] = cmd
                return ("", "", 0)
            if " cat " in cmd and ".env" in cmd:
                return (f"IMAGE={image_name}\nTAG={tag}\n", "", 0)
            if "manifest inspect" in cmd:
                return ("", "", 0)
            if "docker image inspect" in cmd and "echo 'EXISTS'" in cmd:
                state["exists"] += 1
                return ("EXISTS" if state["exists"] >= 2 else "NOT_FOUND", "", 0)
            if "RepoDigests" in cmd or "RepoTags" in cmd:
                return ("", "", 0)
            if "docker ps --format" in cmd:
                state["ps"] += 1
                return ("", "", 0) if state["ps"] == 1 else (f"{project_short} {image_name}:{tag}", "", 0)
            return ("", "", 0)

        fake = FakeSSH(handler)
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False

        def fake_stream(ssh, cmd, *a, **k):
            stream_cmds.append(cmd)
            return ("Started", 0)

        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", side_effect=fake_stream),
            # 契约未下发地址(空)→ 走"镜像不是来自已配置私有仓库"分支
            patch("backend.deployers.compose.registry_base_url", return_value=""),
        ):
            result = ComposeDeployer().deploy(target, f"{image_name}:{tag}", "group/app", tag)

        self.assertEqual(result.status, "ok", result.output)
        rewrite = captured["rewrite"]
        # 必须用 printf 追加,grep 剔除旧行;不得出现 sed / echo 插值
        self.assertIn("printf %s", rewrite)
        self.assertIn("grep -v -e '^IMAGE=' -e '^TAG='", rewrite)
        self.assertNotIn("sed", rewrite)
        self.assertNotIn("echo IMAGE", rewrite)
        self.assertNotIn("echo TAG", rewrite)
        # IMAGE/TAG 内容经 shlex 处理(无特殊字符时 shlex.quote 原样返回)
        self.assertIn(shlex.quote(f"IMAGE={image_name}\nTAG={tag}\n"), rewrite)
        # pull/up 命令中 project 被引用
        self.assertTrue(all(project_short in c for c in stream_cmds), stream_cmds)


class TestComposePlainHttpRegistry(unittest.TestCase):
    """契约把仓库声明为明文 HTTP(http://)时的 compose 行为:拉取前校验目标机放行,失败不换源"""

    def _deploy_via_plain_http_registry(self, ensure_result, allow_auto=False):
        """驱动一次「契约把仓库声明为明文 HTTP」的 remote 部署.

        返回 (result, ensure_mock, 全部下发命令):仓库地址固定 192.168.137.5:5000,
        registry_is_insecure 打桩为 True,守护函数结果由调用方给出(不发真实 SSH 命令).
        """
        image_name = "192.168.137.5:5000/group/app"
        tag = "v1.2.3"
        stream_cmds = []

        def handler(cmd):
            if cmd.startswith("test -d"):
                return ("OK", "", 0)
            if "grep -v -e '^IMAGE='" in cmd:  # .env 重写(printf 追加 + grep 剔除旧行)
                return ("", "", 0)
            if " cat " in cmd and ".env" in cmd:  # 回读校验:必须含 IMAGE / TAG
                return (f"IMAGE={image_name}\nTAG={tag}\n", "", 0)
            return ("", "", 0)

        fake = FakeSSH(handler)
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False
        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch(
                "backend.deployers.compose.ssh_exec_stream",
                side_effect=lambda ssh, cmd, *a, **k: (stream_cmds.append(cmd), ("", 0))[1],
            ),
            patch("backend.deployers.compose.registry_base_url", return_value="192.168.137.5:5000"),
            patch("backend.deployers.compose.registry_is_insecure", return_value=True),
            patch("backend.deployers.compose.ensure_insecure_registry", return_value=ensure_result) as ensure,
            patch("backend.config.settings.registry_insecure_auto", allow_auto),
        ):
            result = ComposeDeployer().deploy(target, f"{image_name}:{tag}", "group/app", tag)
        return result, ensure, fake.commands + stream_cmds

    def test_compose_plain_http_registry_blocked_before_login_and_pull(self):
        """契约声明 http:// 且目标机未放行 → 拉取前中止:不登录、不拉取,并输出修复指引"""
        blocked = MagicMock(ok=False, auto_fixed=False, detail="GUIDANCE-TEXT")
        result, ensure, cmds = self._deploy_via_plain_http_registry(blocked)

        self.assertEqual(result.status, "failed")
        self.assertIn("plain HTTP", result.output)
        self.assertIn("GUIDANCE-TEXT", result.output)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[1], "192.168.137.5:5000")
        # 默认(REGISTRY_INSECURE_AUTO 未开)不得授权 CD 修改目标机
        self.assertFalse(ensure.call_args.kwargs["allow_auto"])
        joined = " ".join(cmds)
        self.assertNotIn("docker login", joined)
        self.assertNotIn("docker-compose pull", joined)

    def test_compose_plain_http_registry_pull_failure_does_not_fall_back(self):
        """明文 HTTP 未放行导致拉取失败 → 不回退 Docker Hub(避免部署同名公共镜像)"""
        image_name = "192.168.137.5:5000/group/app"
        tag = "v1.2.3"
        err_text = (
            'Error response from daemon: Get "https://192.168.137.5:5000/v2/": '
            "http: server gave HTTP response to HTTPS client"
        )
        state = {"pull": 0}
        rewrites = []

        def handler(cmd):
            if cmd.startswith("test -d"):
                return ("OK", "", 0)
            if "grep -v -e '^IMAGE='" in cmd:
                rewrites.append(cmd)
                return ("", "", 0)
            if " cat " in cmd and ".env" in cmd:
                return (f"IMAGE={image_name}\nTAG={tag}\n", "", 0)
            if "docker image inspect" in cmd:  # 拉取前后都不存在 → 需要拉取且拉取失败
                return ("NOT_FOUND", "", 0)
            return ("", "", 0)

        fake = FakeSSH(handler)
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False

        def fake_stream(ssh, cmd, *a, **k):
            state["pull"] += 1
            return (err_text, 1)

        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", side_effect=fake_stream),
            patch("backend.deployers.compose.registry_base_url", return_value="192.168.137.5:5000"),
            patch("backend.deployers.compose.registry_is_insecure", return_value=True),
            patch(
                "backend.deployers.compose.ensure_insecure_registry",
                return_value=MagicMock(ok=True, auto_fixed=False, detail=""),
            ),
        ):
            result = ComposeDeployer().deploy(target, f"{image_name}:{tag}", "group/app", tag)

        self.assertEqual(result.status, "failed")
        self.assertIn("no Docker Hub fallback", result.output)
        # 真实故障文本与修复指引都带上,便于运维直接照抄
        self.assertIn("server gave HTTP response to HTTPS client", result.output)
        self.assertIn("insecure-registries", result.output)
        # 只拉取一次:没有 Docker Hub 换源后的第二次 docker-compose pull
        self.assertEqual(state["pull"], 1)
        # .env 只在 4a 之前重写过一次(IMAGE 仍是私有仓库镜像名),没有被换成 Docker Hub 镜像名
        self.assertEqual(len(rewrites), 1, rewrites)
        self.assertIn(image_name, rewrites[0])


class TestComposePrivatePullFailure(unittest.TestCase):
    """私有仓库拉取失败时不换源到 Docker Hub,记录与运行镜像保持一致."""

    def test_private_pull_failure_does_not_switch_to_docker_hub(self):
        image_name = "192.168.137.5:5000/group/app"
        tag = "v1.2.3"
        rewrites = []
        pulls = []

        def handler(cmd):
            if cmd.startswith("test -d"):
                return ("OK", "", 0)
            if "grep -v -e '^IMAGE='" in cmd:
                rewrites.append(cmd)
                return ("", "", 0)
            if " cat " in cmd and ".env" in cmd:
                return (f"IMAGE={image_name}\nTAG={tag}\n", "", 0)
            if "docker image inspect" in cmd:
                return ("NOT_FOUND", "", 0)
            return ("", "", 0)

        fake = FakeSSH(handler)
        session = MagicMock()
        session.__enter__.return_value = fake
        session.__exit__.return_value = False

        def fake_stream(ssh, cmd, *a, **k):
            pulls.append(cmd)
            return ("denied: requested access to the resource is denied", 1)

        target = DeployTarget(host="1.2.3.4", user="root", path="/srv/app")
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", side_effect=fake_stream),
            patch("backend.deployers.compose.registry_base_url", return_value="192.168.137.5:5000"),
            patch("backend.deployers.compose.registry_is_insecure", return_value=False),
        ):
            result = ComposeDeployer().deploy(target, f"{image_name}:{tag}", "group/app", tag)

        self.assertEqual(result.status, "failed")
        self.assertIn("denied: requested access", result.output)
        self.assertEqual(len(pulls), 1)
        self.assertEqual(len(rewrites), 1)
        self.assertIn(image_name, rewrites[0])


class TestNoShellCommand(unittest.TestCase):
    """部署器命令不得包显式 shell(bash -c / sh -c),占位符必须 shlex.quote.

    SSH exec 通道在远端仍会经登录 shell 执行命令,因此安全边界是:
    1) 不再额外包一层 sh -c / bash -c(避免二次解释已转义的参数);
    2) 所有用户输入(image/project/tag/path/inventory)进命令前 shlex.quote.
    """

    def _assert_no_shell_wrapper(self, cmd: str) -> None:
        for wrapper in ("bash -c", "sh -c", "/bin/bash", "/bin/sh", "zsh -c", "dash -c"):
            self.assertNotIn(wrapper, cmd, f"命令不应包显式 shell，却出现 {wrapper!r}: {cmd}")

    def test_ssh_commands_mode_quotes_placeholders(self):
        target = DeployTarget(
            host="h", mode="commands", options={"commands": "docker pull {image} && echo {project}:{tag}"}
        )
        cmd = SSHDeployer()._build_commands(target, "hub.example.com/grp/app:v1.0", "grp/app", "v1.0")
        self.assertIn(shlex.quote("hub.example.com/grp/app:v1.0"), cmd)
        self.assertIn(shlex.quote("grp/app"), cmd)
        self.assertIn(shlex.quote("v1.0"), cmd)
        self._assert_no_shell_wrapper(cmd)

    def test_ssh_commands_mode_neutralizes_metachar_project(self):
        # project 含 shell 元字符时必须被 shlex.quote 包进单引号,不得裸拼
        project = "grp/app; rm -rf /tmp/x"
        target = DeployTarget(host="h", mode="commands", options={"commands": "echo {project}"})
        cmd = SSHDeployer()._build_commands(target, "img:v1", project, "v1")
        self.assertIn(shlex.quote(project), cmd)
        self._assert_no_shell_wrapper(cmd)

    def test_ssh_ansible_mode_quotes_path_and_vars(self):
        target = DeployTarget(host="h", mode="ansible", path="/srv/playbook.yml", options={"inventory": "inv.ini"})
        cmd = SSHDeployer()._build_ansible(target, "hub/app:v2", "grp/app", "v2")
        self.assertIn(shlex.quote("/srv/playbook.yml"), cmd)
        self.assertIn(shlex.quote("inv.ini"), cmd)
        self.assertIn(shlex.quote("hub/app:v2"), cmd)
        self._assert_no_shell_wrapper(cmd)

    def test_compose_commands_mode_no_shell_wrapper(self):
        captured = {}

        def fake_stream(ssh, cmd, callback):
            captured["cmd"] = cmd
            return ("started", 0)

        session = MagicMock()
        session.__enter__.return_value = MagicMock()
        session.__exit__.return_value = False
        target = DeployTarget(host="1.2.3.4", mode="commands", options={"commands": "docker pull {image}"})
        with (
            patch("backend.deployers.compose.ssh_session", return_value=session),
            patch("backend.deployers.compose.ssh_exec_stream", side_effect=fake_stream),
        ):
            result = ComposeDeployer().deploy(target, "hub.example.com/grp/app:v9", "grp/app", "v9")
        self.assertEqual(result.status, "ok", result.output)
        self.assertIn(shlex.quote("hub.example.com/grp/app:v9"), captured["cmd"])
        self._assert_no_shell_wrapper(captured["cmd"])


# ─────────────────────────────────────────────────────────────
# 幂等命令重试入口(base.retry_idempotent)
# ─────────────────────────────────────────────────────────────
class TestRetryIdempotent(unittest.TestCase):
    """仅用于 docker compose up -d / kubectl apply 等可安全重跑的命令."""

    def test_success_on_first_attempt_does_not_retry(self):
        calls = []

        def func():
            calls.append(1)
            return ("ok", 0)

        out, ec = retry_idempotent(func, attempts=3, delay=0)
        self.assertEqual((out, ec), ("ok", 0))
        self.assertEqual(len(calls), 1)

    def test_retries_until_success_and_logs_attempts(self):
        calls = []
        logs = []

        def func():
            calls.append(1)
            return ("ok" if len(calls) >= 3 else "fail", 0 if len(calls) >= 3 else 1)

        out, ec = retry_idempotent(func, attempts=3, delay=0, log_fn=logs.append)
        self.assertEqual((out, ec), ("ok", 0))
        self.assertEqual(len(calls), 3)
        self.assertEqual(logs, [2, 3])  # 第 2,3 次尝试前各触发一次重试提示

    def test_returns_last_failure_without_raising(self):
        calls = []

        def func():
            calls.append(1)
            return ("always fail", 1)

        out, ec = retry_idempotent(func, attempts=3, delay=0)
        self.assertEqual((out, ec), ("always fail", 1))
        self.assertEqual(len(calls), 3)

    def test_attempts_one_disables_retry(self):
        calls = []

        def func():
            calls.append(1)
            return ("x", 1)

        retry_idempotent(func, attempts=1, delay=0)
        self.assertEqual(len(calls), 1)


# ─────────────────────────────────────────────────────────────
# 取消信号生命周期(deploy_run.py)
# ─────────────────────────────────────────────────────────────
class TestDeployRun(unittest.TestCase):
    def test_cancel_signal_lifecycle(self):
        from backend.deploy_run import DeployRunManager

        mgr = DeployRunManager()
        self.assertFalse(mgr.register(1).is_set())
        mgr.cancel(1)
        self.assertTrue(mgr.is_cancelled(1))
        mgr.unregister(1)
        self.assertFalse(mgr.is_cancelled(1))

    def test_status_and_rollback_type_are_normalized(self):
        self.assertEqual(normalize_deploy_status("success"), "ok")
        self.assertEqual(normalize_deploy_status("succeeded"), "ok")
        self.assertEqual(normalize_deploy_status("partial"), "partial")
        self.assertEqual(normalize_deploy_status("cancelled"), "terminated")
        self.assertEqual(normalize_deploy_status("canceled"), "terminated")
        self.assertEqual(normalize_deploy_status("interrupted"), "interrupted")

        self.assertEqual(normalize_rollback_type("native"), "native")
        self.assertEqual(normalize_rollback_type("replay"), "replay")
        self.assertEqual(normalize_rollback_type("rollback"), "native")
        self.assertEqual(normalize_rollback_type(""), "manual")


# ─────────────────────────────────────────────────────────────
# Kubectl 部署器(k8s_kubectl.py) - set image 主路径 + 镜像断言
# ─────────────────────────────────────────────────────────────
class TestKubectlSetImage(unittest.TestCase):
    """v1.6.3: kubectl 默认 set image;容器名由集群校验;部署后断言实际镜像."""

    def _req(self, container="app", target_app="app", path="", mode="setimage"):
        return types.SimpleNamespace(
            tag="v2.0",
            k8s_ns="prod",
            path=path,
            image_mode=mode,
            container=container,
            target_app=target_app,
        )

    def _run(self, handler, req=None):
        fake = FakeSSH(handler)
        with patch("backend.deployers.k8s_kubectl.ssh_connect", return_value=fake):
            result = KubectlDeployer().deploy(
                req or self._req(), "hub.example.com/repo/app:v2.0", "group/app", "k8s-host"
            )
        return result, fake

    def test_set_image_success_and_image_assertion(self):
        state = {"image": "hub.example.com/repo/app:v1.0"}

        def handler(cmd):
            if "get deployment/app" in cmd and "-o json" in cmd:
                doc = {"spec": {"template": {"spec": {"containers": [{"name": "app", "image": state["image"]}]}}}}
                return (json.dumps(doc), "", 0)
            if cmd.startswith("kubectl set image deployment/app "):
                state["image"] = "hub.example.com/repo/app:v2.0"
                return ("deployment.apps/app image updated", "", 0)
            if "rollout status" in cmd:
                return ('deployment "app" successfully rolled out', "", 0)
            return ("", "", 0)

        result, fake = self._run(handler)
        self.assertTrue(result["success"], result["output"])
        self.assertTrue(any("kubectl set image deployment/app" in c for c in fake.commands), fake.commands)
        self.assertIn("hub.example.com/repo/app:v1.0 -> hub.example.com/repo/app:v2.0", result["output"])

    def test_set_image_falls_back_to_k8s_deploy(self):
        # 旧客户端只填 k8s_deploy:set image 应与 stop/rollback 一样回退到该名称
        state = {"image": "hub.example.com/repo/api:v1.0"}

        def handler(cmd):
            if "get deployment/api" in cmd and "-o json" in cmd:
                doc = {"spec": {"template": {"spec": {"containers": [{"name": "app", "image": state["image"]}]}}}}
                return (json.dumps(doc), "", 0)
            if cmd.startswith("kubectl set image deployment/api "):
                state["image"] = "hub.example.com/repo/app:v2.0"
                return ("deployment.apps/api image updated", "", 0)
            if "rollout status" in cmd:
                return ('deployment "api" successfully rolled out', "", 0)
            return ("", "", 0)

        req = types.SimpleNamespace(
            tag="v2.0",
            k8s_ns="prod",
            path="",
            image_mode="setimage",
            container="app",
            target_app="",
            k8s_deploy="api",
        )
        result, fake = self._run(handler, req)
        self.assertTrue(result["success"], result["output"])
        self.assertTrue(any("kubectl set image deployment/api" in c for c in fake.commands), fake.commands)

    def test_container_missing_lists_available(self):
        def handler(cmd):
            doc = {"spec": {"template": {"spec": {"containers": [{"name": "web", "image": "x:v1"}]}}}}
            return (json.dumps(doc), "", 0)

        result, fake = self._run(handler, self._req(container="app"))
        self.assertFalse(result["success"])
        self.assertIn("web", result["output"])
        self.assertFalse(any("kubectl set image" in c for c in fake.commands))

    def test_deployment_not_found_fails(self):
        result, _ = self._run(lambda cmd: ("", 'deployments.apps "app" not found', 1))
        self.assertFalse(result["success"])
        self.assertIn("not found", result["output"])

    def test_container_required_before_ssh(self):
        result, fake = self._run(lambda cmd: ("", "", 0), self._req(container=""))
        self.assertFalse(result["success"])
        self.assertEqual(fake.commands, [])


class TestKubectlStop(unittest.TestCase):
    """v1.6.3: 停止与部署同源,默认只删 Deployment;manifest 模式才删整份清单."""

    def _req(self, **kw):
        base = dict(stop_mode="", target_app="app", k8s_deploy="", target_path="", k8s_ns="prod")
        base.update(kw)
        return types.SimpleNamespace(**base)

    def _run(self, handler, req):
        fake = FakeSSH(handler)
        with patch("backend.deployers.k8s_kubectl.ssh_connect", return_value=fake):
            result = KubectlDeployer().stop(req, "group/app", "k8s-host")
        return result, fake

    def test_default_deletes_deployment_with_explicit_name(self):
        result, fake = self._run(lambda cmd: ("deployment.apps/app deleted", "", 0), self._req())
        self.assertTrue(result["success"])
        self.assertIn("kubectl delete deployment/app", fake.commands[0])
        self.assertNotIn("group/app", fake.commands[0])

    def test_falls_back_to_project_short_name(self):
        result, fake = self._run(
            lambda cmd: (
                "",
                'Error from server (NotFound): deployments.apps "app" not found',
                1,
            ),
            self._req(target_app=""),
        )
        self.assertTrue(result["success"])
        self.assertIn("deployment/app", fake.commands[0])

    def test_unrelated_not_found_is_not_success(self):
        result, _ = self._run(lambda cmd: ("", "error: user not found in sudoers, permission denied", 1), self._req())
        self.assertFalse(result["success"])

    def test_manifest_mode_warns_before_deleting_all_resources(self):
        result, fake = self._run(
            lambda cmd: ("deleted", "", 0), self._req(stop_mode="manifest", target_path="/opt/app.yaml")
        )
        self.assertTrue(result["success"])
        self.assertIn("kubectl delete -n prod -f /opt/app.yaml", fake.commands[-1])
        self.assertIn("⚠️", result["output"])


class TestKubectlRollback(unittest.TestCase):
    """v1.6.3: 回滚与 deploy/stop 同一命名策略(target_app 优先)."""

    def _run(self, handler, req):
        fake = FakeSSH(handler)
        with patch("backend.deployers.k8s_kubectl.ssh_connect", return_value=fake):
            result = KubectlDeployer().rollback(req, "app", "k8s-host")
        return result, fake

    def test_rollback_prefers_target_app(self):
        req = types.SimpleNamespace(target_app="api", k8s_deploy="", path="", k8s_ns="prod")
        result, fake = self._run(lambda cmd: ("", "", 0), req)
        self.assertTrue(result["success"])
        self.assertTrue(any("rollout undo deployment/api" in c for c in fake.commands), fake.commands)
        self.assertFalse(any("deployment/app" in c for c in fake.commands))

    def test_rollback_falls_back_to_yaml_deployment_name(self):
        yaml = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n"

        def handler(cmd):
            if cmd.startswith("cat "):
                return (yaml, "", 0)
            return ("", "", 0)

        req = types.SimpleNamespace(target_app="", k8s_deploy="", path="/opt/app.yaml", k8s_ns="")
        _, fake = self._run(handler, req)
        self.assertTrue(any("rollout undo deployment/api" in c for c in fake.commands), fake.commands)


class TestArtifactDigestOnDemand(unittest.TestCase):
    """v1.6.3 边界修复:digest 仅在按 digest 部署时解析,普通部署不做额外仓库查询."""

    def _resolve(self, use_digest):
        from backend.services.k8s_deploy_service import K8sDeployRequest, _resolve_image

        req = K8sDeployRequest(project="group/app", tag="v1.0", cd_type="kubectl", use_digest=use_digest)
        with (
            patch("backend.services.k8s_deploy_service.CiService") as ci,
            patch("backend.services.k8s_deploy_service.registry_base_url", return_value="hub.example.com"),
            patch(
                "backend.services.k8s_deploy_service.resolve_artifact_digest",
                return_value="sha256:" + "a" * 64,
            ) as resolve_mock,
        ):
            ci.return_value.resolve_harbor_repo.return_value = "group/app"
            ci.return_value.resolve_project_key.return_value = "group/app"
            image, _key, _short, digest = _resolve_image(MagicMock(), req)
        return resolve_mock, image, digest

    def test_use_digest_true_resolves_and_pins(self):
        resolve_mock, image, digest = self._resolve(True)
        resolve_mock.assert_called_once()
        self.assertTrue(image.endswith("@sha256:" + "a" * 64))
        self.assertEqual(digest, "sha256:" + "a" * 64)

    def test_use_digest_false_skips_resolution(self):
        resolve_mock, image, digest = self._resolve(False)
        resolve_mock.assert_not_called()
        self.assertEqual(image, "hub.example.com/group/app:v1.0")
        self.assertEqual(digest, "")


class TestArtifactDigestWrite(unittest.TestCase):
    """部署记录 digest 落库收口:sha512 摘要 135 字符完整保存,超长异常值存空不写坏记录."""

    def test_sha512_digest_kept_intact(self):
        from backend.deploy_run import _artifact_digest_value

        digest = "sha512:" + "b" * 128
        self.assertEqual(_artifact_digest_value(digest), digest)

    def test_sha256_digest_kept_intact(self):
        from backend.deploy_run import _artifact_digest_value

        digest = "sha256:" + "a" * 64
        self.assertEqual(_artifact_digest_value(digest), digest)

    def test_oversized_digest_dropped(self):
        from backend.deploy_run import _artifact_digest_value

        self.assertEqual(_artifact_digest_value("sha256:" + "a" * 400), "")

    def test_blank_digest_stays_blank(self):
        from backend.deploy_run import _artifact_digest_value

        self.assertEqual(_artifact_digest_value(""), "")
        self.assertEqual(_artifact_digest_value(None), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
