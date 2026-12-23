"""CI 客户端错误文案解析:结构化错误优先,旧版文案回退.

运行(项目根):
    python -m pytest backend/tests/test_ci_client_errors.py -q
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from backend.config import settings  # noqa: E402

settings.db_driver = "sqlite"

from backend.exceptions import AppException, NotFoundError, ServiceUnavailableError, ValidationError  # noqa: E402
from backend.models import BuildTriggerRequest  # noqa: E402
from backend.routers import ci_build  # noqa: E402
from backend.services.ci_client import CiClient, CiClientError  # noqa: E402


class _Resp:
    """假 HTTP 响应:返回预设 JSON,或抛出异常模拟非 JSON 响应."""

    def __init__(self, data=None, error=None):
        self.data = data
        self.error = error

    def json(self):
        if self.error is not None:
            raise self.error
        return self.data


class ExtractErrorMessageTestCase(unittest.TestCase):
    """_extract_error_message 的输入与输出."""

    def test_structured_key_with_detail(self):
        resp = _Resp({"i18n_key": "errors.invalid_ref", "params": {"detail": "bad ref"}})
        self.assertEqual(CiClient._extract_error_message(resp), "errors.invalid_ref: bad ref")

    def test_structured_key_without_detail(self):
        resp = _Resp({"i18n_key": "errors.invalid_ref", "params": {}})
        self.assertEqual(CiClient._extract_error_message(resp), "errors.invalid_ref")

    def test_legacy_message(self):
        resp = _Resp({"code": 400, "message": "old client text"})
        self.assertEqual(CiClient._extract_error_message(resp), "old client text")

    def test_legacy_top_level_detail(self):
        resp = _Resp({"code": 400, "detail": "old detail"})
        self.assertEqual(CiClient._extract_error_message(resp), "old detail")

    def test_detail_in_params_without_key(self):
        resp = _Resp({"code": 400, "params": {"detail": "embedded detail"}})
        self.assertEqual(CiClient._extract_error_message(resp), "embedded detail")

    def test_non_json_response(self):
        resp = _Resp(error=ValueError("not json"))
        self.assertIsNone(CiClient._extract_error_message(resp))

    def test_none_response(self):
        self.assertIsNone(CiClient._extract_error_message(None))

    def test_non_object_response(self):
        resp = _Resp(["errors.invalid_ref"])
        self.assertIsNone(CiClient._extract_error_message(resp))

    def test_structured_key_with_all_params(self):
        resp = _Resp(
            {
                "i18n_key": "build.commit_status_invalid_state",
                "params": {"states": "success, failed", "provider": "gitlab_ci", "nested": {"ignored": 1}},
            }
        )
        self.assertEqual(
            CiClient._extract_error_message(resp),
            "build.commit_status_invalid_state: states=success, failed, provider=gitlab_ci",
        )

    def test_structured_key_prefers_compat_message(self):
        resp = _Resp({"i18n_key": "errors.invalid_ref", "message": "已按请求语言拼好的提示", "params": {"detail": "x"}})
        self.assertEqual(CiClient._extract_error_message(resp), "已按请求语言拼好的提示")


class CiBuildStatusMappingTestCase(unittest.TestCase):
    """上游状态码映射到对应 HTTP 错误,并保留诊断参数."""

    def _trigger(self, status_code: int, upstream: str):
        from unittest.mock import MagicMock, patch

        client = MagicMock()
        client.trigger_build.side_effect = CiClientError("upstream", status_code=status_code, remote_message=upstream)
        with patch.object(ci_build, "get_ci_client", return_value=client):
            ci_build.trigger_build("group/app", BuildTriggerRequest(ref="main"), {"username": "admin"})

    def test_400_maps_to_validation_with_upstream_params(self):
        upstream = "build.commit_status_invalid_state: states=success, failed"
        with self.assertRaises(ValidationError) as ctx:
            self._trigger(400, upstream)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.error_key, "errors.ci_validation")
        self.assertEqual(ctx.exception.error_params, {"upstream": upstream})

    def test_403_maps_to_permission(self):
        with self.assertRaises(AppException) as ctx:
            self._trigger(403, "forbidden: scope")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.error_key, "errors.ci_permission")

    def test_404_maps_to_not_found(self):
        with self.assertRaises(NotFoundError) as ctx:
            self._trigger(404, "missing: path")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.error_key, "errors.ci_not_found")

    def test_500_maps_to_service_unavailable(self):
        with self.assertRaises(ServiceUnavailableError) as ctx:
            self._trigger(500, "boom")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.error_key, "errors.ci_upstream_failed")
        self.assertEqual(ctx.exception.error_params, {"upstream": "boom"})
