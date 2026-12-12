"""服务器容器类型与引擎探测测试."""

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from pydantic import ValidationError

from backend.deployers.base import detect_container_cli, probe_container_engines
from backend.models.requests import DeployRequest, ServerRequest
from backend.routers.deploy import stop as stop_deploy
from backend.routers.monitor import _probe_server
from backend.routers.servers import detect_server_container
from backend.services.alert_collector import collect_alert_metrics


class _FakeStream:
    def __init__(self, data=""):
        self._data = data.encode() if isinstance(data, str) else (data or b"")
        self.channel = types.SimpleNamespace(recv_exit_status=lambda: 0)

    def read(self):
        return self._data


class _FakeSSH:
    def __init__(self, output="", handler=None):
        self._output = output
        self._handler = handler
        self.commands = []

    def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        output = self._handler(cmd) if self._handler and "CD_ENGINE_PODMAN" not in cmd else self._output
        return (None, _FakeStream(output), _FakeStream(""))

    def close(self):
        pass


class TestServerTypeValidation(unittest.TestCase):
    def test_accepts_container_types(self):
        for value in ("ssh", "docker", "podman", "k8s", "argocd", "fluxcd"):
            with self.subTest(value=value):
                req = ServerRequest(name="s", host="h", type=value)
                self.assertEqual(req.type, value)

    def test_rejects_unknown_type(self):
        with self.assertRaises(ValidationError):
            ServerRequest(name="s", host="h", type="unknown")


class TestProbeContainerEngines(unittest.TestCase):
    def test_returns_both_engines_in_order(self):
        ssh = _FakeSSH("CD_ENGINE_PODMAN=1\nCD_ENGINE_DOCKER=1\nCD_COMPOSE_PODMAN=1")
        self.assertEqual(probe_container_engines(ssh), ["docker", "podman"])
        self.assertEqual(len(ssh.commands), 1)
        self.assertIn("CD_ENGINE_PODMAN", ssh.commands[0])

    def test_returns_single_engine_or_empty(self):
        self.assertEqual(probe_container_engines(_FakeSSH("CD_ENGINE_DOCKER=1")), ["docker"])
        self.assertEqual(probe_container_engines(_FakeSSH("")), [])

    def test_cli_detection_does_not_require_compose(self):
        ssh = _FakeSSH("CD_ENGINE_DOCKER=1")
        self.assertEqual(detect_container_cli(ssh, "docker"), "docker")


class _ServerMixin:
    @staticmethod
    def _server(server_type="docker"):
        return {
            "id": 7,
            "name": "srv",
            "host": "1.2.3.4",
            "port": 22,
            "user": "root",
            "password": "",
            "ssh_key": "",
            "type": server_type,
            "tags": "",
        }


class TestContainerMonitoringWithoutCompose(_ServerMixin, unittest.TestCase):
    def test_probe_is_available_without_compose(self):
        ssh = _FakeSSH("CD_ENGINE_DOCKER=1")
        with patch("backend.routers.monitor.ssh_connect", return_value=ssh):
            result = _probe_server(self._server())

        self.assertEqual(result["status"], "available")
        self.assertEqual(result["monitor_type"], "docker")
        self.assertTrue(any(cmd.startswith("docker ps") for cmd in ssh.commands))

    def test_container_alert_is_collected_without_compose(self):
        ssh = _FakeSSH(
            "CD_ENGINE_DOCKER=1",
            handler=lambda cmd: "app|95.0%|20.0%" if " stats " in cmd else "",
        )
        with patch("backend.services.alert_collector.ssh_connect", return_value=ssh):
            result = collect_alert_metrics(
                MagicMock(),
                {"resource_type": "docker_cpu", "threshold": 80},
                self._server(),
            )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "app")
        self.assertEqual(result[0]["value"], 95)


class TestStopDeployTarget(_ServerMixin, unittest.TestCase):
    def test_stop_preserves_podman_engine(self):
        db = MagicMock()
        conn = db.conn.return_value.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = self._server("podman")
        deployer = MagicMock()
        deployer.stop.return_value = {"success": True}
        req = DeployRequest(
            project="group/app",
            tag="v1.0",
            deploy_type="docker",
            server_ids="7",
            target_path="/srv/app",
        )

        with (
            patch("backend.routers.deploy.enforce_deploy_perm"),
            patch("backend.routers.deploy.decrypt_strict", return_value=""),
            patch("backend.routers.deploy.deployer_registry.create", return_value=deployer),
        ):
            result = stop_deploy(req, db=db, user={})

        self.assertTrue(result["success"])
        self.assertEqual(deployer.stop.call_args.kwargs["target"].engine, "podman")


class TestDetectContainerEndpoint(unittest.TestCase):
    def _req(self):
        return ServerRequest(name="s", host="1.2.3.4")

    def test_success_returns_engines_and_recommendation(self):
        ssh = _FakeSSH("CD_ENGINE_DOCKER=1\nCD_COMPOSE_V1=1")
        with patch("backend.deployers.base.ssh_connect", return_value=ssh):
            response = detect_server_container(self._req(), db=MagicMock(), _user={})
        self.assertEqual(
            response,
            {
                "success": True,
                "message": "Detection complete.",
                "message_key": "servers.detectDone",
                "data": {"engines": ["docker"], "recommended": "docker"},
            },
        )

    def test_multiple_engines_have_no_recommendation(self):
        ssh = _FakeSSH("CD_ENGINE_DOCKER=1\nCD_ENGINE_PODMAN=1")
        with patch("backend.deployers.base.ssh_connect", return_value=ssh):
            response = detect_server_container(self._req(), db=MagicMock(), _user={})
        self.assertEqual(response["data"], {"engines": ["docker", "podman"], "recommended": ""})
        self.assertEqual(response["message"], "Detection complete. Please select the container type manually.")
        self.assertEqual(response["message_key"], "servers.detectDoneManual")

    def test_unreachable_returns_failure(self):
        with patch("backend.deployers.base.ssh_connect", side_effect=ConnectionRefusedError()):
            response = detect_server_container(self._req(), db=MagicMock(), _user={})
        self.assertEqual(
            response,
            {
                "success": False,
                "message": "Server unreachable. Check the address, port and network.",
                "message_key": "errors.server_unreachable",
            },
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
