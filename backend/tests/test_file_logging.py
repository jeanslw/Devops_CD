"""Daily-rotating file logging tests."""

import logging
import logging.config
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from uvicorn.config import LOGGING_CONFIG  # noqa: E402

from backend import config  # noqa: E402
from backend.access_log import install_access_log_filter, install_console_log_filter  # noqa: E402
from backend.app_logging import DailyFileHandler, install_file_logging  # noqa: E402

_LOGGER_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


class FileLoggingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (
            config.settings.log_dir,
            config.settings.log_retention_days,
            config.settings.log_to_stdout,
        )
        config.settings.log_dir = os.path.join(self._tmp.name, "logs")
        config.settings.log_retention_days = 90
        config.settings.log_to_stdout = True
        self.root = logging.getLogger()
        self.access = logging.getLogger("uvicorn.access")
        self._saved = {
            name: (
                list(logging.getLogger(name).handlers),
                logging.getLogger(name).level,
                logging.getLogger(name).propagate,
            )
            for name in _LOGGER_NAMES
        }
        for name in _LOGGER_NAMES:
            logging.getLogger(name).handlers.clear()
        install_access_log_filter()
        install_console_log_filter()
        install_file_logging()

    def tearDown(self):
        saved_handlers = [h for name in _LOGGER_NAMES for h in self._saved[name][0]]
        added = [h for name in _LOGGER_NAMES for h in logging.getLogger(name).handlers if h not in saved_handlers]
        for handler in added:
            handler.close()
        for name in _LOGGER_NAMES:
            handlers, level, propagate = self._saved[name]
            logger = logging.getLogger(name)
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
        config.settings.log_dir, config.settings.log_retention_days, config.settings.log_to_stdout = self._orig
        self._tmp.cleanup()

    def _read(self, name):
        with open(os.path.join(config.settings.log_dir, name), encoding="utf-8") as fh:
            return fh.read()

    def test_creates_app_access_error_files_and_keeps_stdout(self):
        logging.getLogger("backend.demo").info("app info line")
        logging.getLogger("backend.demo").error("app error line")
        self.access.info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/api/auth/oidc/callback?code=secret", "1.1", 200
        )
        self.assertIn("app info line", self._read("app.log"))
        self.assertIn("app error line", self._read("app.log"))
        self.assertIn("app error line", self._read("error.log"))
        self.assertNotIn("app info line", self._read("error.log"))
        self.assertIn("code=<masked>", self._read("access.log"))
        self.assertNotIn("code=secret", self._read("access.log"))
        self.assertFalse(self.access.propagate)
        self.assertTrue(
            any(
                isinstance(h, logging.StreamHandler) and not isinstance(h, DailyFileHandler) for h in self.root.handlers
            )
        )

    def test_rotation_uses_midnight_utc_and_configured_retention(self):
        handlers = [h for h in self.root.handlers + self.access.handlers if isinstance(h, DailyFileHandler)]
        self.assertEqual(len(handlers), 3)
        for handler in handlers:
            self.assertEqual(handler.when, "MIDNIGHT")
            self.assertEqual(handler.backupCount, 90)
            self.assertTrue(handler.utc)

    def test_install_is_idempotent(self):
        before = len(self.root.handlers) + len(self.access.handlers)
        install_file_logging()
        self.assertEqual(len(self.root.handlers) + len(self.access.handlers), before)

    def test_unwritable_dir_disables_files_but_keeps_stdout(self):
        self.root.handlers.clear()
        self.access.handlers.clear()
        config.settings.log_dir = os.path.join(self._tmp.name, "blocker")
        with open(config.settings.log_dir, "w", encoding="utf-8") as fh:
            fh.write("not a directory")
        install_file_logging()
        self.assertTrue(
            any(
                isinstance(h, logging.StreamHandler) and not isinstance(h, DailyFileHandler) for h in self.root.handlers
            )
        )
        self.assertFalse(any(isinstance(h, DailyFileHandler) for h in self.root.handlers + self.access.handlers))

    def test_survives_uvicorn_dict_config(self):
        logging.config.dictConfig(LOGGING_CONFIG)
        install_file_logging()
        self.access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/health", "1.1", 200)
        self.assertIn("/health", self._read("access.log"))

    def test_third_party_info_is_filtered(self):
        logging.getLogger("urllib3.connectionpool").info("Starting new HTTP connection")
        logging.getLogger("urllib3.connectionpool").warning("Retrying request")
        self.assertNotIn("Starting new HTTP connection", self._read("app.log"))
        self.assertIn("Retrying request", self._read("app.log"))

    def test_exception_traceback_is_suppressed(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logging.getLogger("backend.demo").exception("failure line")
        text = self._read("app.log")
        self.assertIn("failure line: RuntimeError: boom", text)
        self.assertNotIn("Traceback (most recent call last)", text)

    def test_log_to_stdout_false_keeps_files_only(self):
        config.settings.log_to_stdout = False
        install_file_logging()
        self.assertFalse(
            any(
                isinstance(h, logging.StreamHandler) and not isinstance(h, DailyFileHandler)
                for name in _LOGGER_NAMES
                for h in logging.getLogger(name).handlers
            )
        )
        logging.getLogger("backend.demo").info("file only line")
        self.assertIn("file only line", self._read("app.log"))
