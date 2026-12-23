"""Daily-rotating file logging for app / access / error streams."""

import logging
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from backend.access_log import SuppressTracebackFilter
from backend.config import settings

_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_APP_LOGGER_PREFIXES = ("backend", "cd", "main", "__main__", "uvicorn")


class DailyFileHandler(TimedRotatingFileHandler):
    """Marker subclass for CD daily rotating file handlers."""


class _AppLogFilter(logging.Filter):
    """Allow application records and third-party warnings."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        return (
            record.name == "root" or record.name.startswith(_APP_LOGGER_PREFIXES) or record.levelno >= logging.WARNING
        )


def _make_handler(path: Path, level: int) -> DailyFileHandler:
    """Create a UTC midnight-rotating handler with the configured retention."""
    handler = DailyFileHandler(
        path,
        when="midnight",
        interval=1,
        backupCount=settings.log_retention_days,
        encoding="utf-8",
        utc=True,
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
    handler.addFilter(_AppLogFilter())
    handler.addFilter(SuppressTracebackFilter())
    return handler


def _install_console(root: logging.Logger) -> None:
    """Apply the stdout setting to root and uvicorn loggers."""
    if settings.log_to_stdout:
        if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, DailyFileHandler) for h in root.handlers):
            console = logging.StreamHandler()
            console.setLevel(logging.INFO)
            console.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
            console.addFilter(_AppLogFilter())
            console.addFilter(SuppressTracebackFilter())
            root.addHandler(console)
        return
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            if isinstance(handler, logging.StreamHandler) and not isinstance(handler, DailyFileHandler):
                logger.removeHandler(handler)


def install_file_logging() -> None:
    """Install app / access / error file handlers and keep stdout when enabled."""
    logging.Formatter.converter = time.gmtime
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    _install_console(root)

    log_dir = Path(settings.log_dir)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("File logging disabled, log directory is not writable: %s", log_dir)
        return

    access_logger = logging.getLogger("uvicorn.access")
    for logger, filename, level in (
        (root, "app.log", logging.INFO),
        (root, "error.log", logging.ERROR),
        (access_logger, "access.log", logging.INFO),
    ):
        target = log_dir / filename
        if any(isinstance(h, DailyFileHandler) and h.baseFilename == str(target) for h in logger.handlers):
            continue
        try:
            logger.addHandler(_make_handler(target, level))
        except OSError:
            logging.getLogger(__name__).warning("File logging disabled for %s", target)
    access_logger.propagate = False
