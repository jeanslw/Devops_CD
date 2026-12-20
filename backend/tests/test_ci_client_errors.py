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

from backend.services.ci_client import CiClient  # noqa: E402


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
