"""
Seal Desktop – Application Logger
Rotating file logger that captures backend (yt-dlp) output, download
events, and application errors to a persistent log file.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import platformdirs

APP_NAME = "SealDesktop"
APP_AUTHOR = "SealDesktop"

_log_dir = Path(platformdirs.user_log_dir(APP_NAME, APP_AUTHOR))
_log_dir.mkdir(parents=True, exist_ok=True)
LOG_FILE_PATH = _log_dir / "seal_desktop.log"

_logger: logging.Logger | None = None
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|token|access_token|refresh_token|"
    r"session[-_]token|password|passwd|api[-_]?key|client[-_]?secret|secret|signature)"
    r"(\s*[:=]\s*)[^\r\n,;]+"
)
_URL_QUERY_RE = re.compile(r"""(?i)(https?://[^\s"'<>?]+)\?[^\s"'<>]*""")


def get_logger() -> logging.Logger:
    global _logger
    if _logger is not None:
        return _logger

    _logger = logging.getLogger("SealDesktop")
    _logger.setLevel(logging.DEBUG)

    # Rotating file: 2 MB max, keep 3 backups
    fh = RotatingFileHandler(
        LOG_FILE_PATH,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    _logger.addHandler(fh)

    # Also surface WARNING+ to stderr during development
    if not getattr(sys, "frozen", False):
        sh = logging.StreamHandler(sys.stderr)
        sh.setLevel(logging.WARNING)
        sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        _logger.addHandler(sh)

    return _logger


class YtDlpLogger:
    """Adapter that routes yt-dlp's own logging into Seal's logger."""

    def __init__(self, output_lines: list[str] | None = None) -> None:
        self.output_lines = output_lines

    def _record(self, level: int, msg: str) -> None:
        text = str(msg)
        if self.output_lines is not None:
            self.output_lines.append(text)
        get_logger().log(level, "[yt-dlp] %s", text)

    def debug(self, msg: str) -> None:  # noqa: D401
        self._record(logging.DEBUG, msg)

    def info(self, msg: str) -> None:
        self._record(logging.INFO, msg)

    def warning(self, msg: str) -> None:
        self._record(logging.WARNING, msg)

    def error(self, msg: str) -> None:
        self._record(logging.ERROR, msg)


def sanitize_log_text(text: str) -> str:
    """Redact URL queries, credentials, and the current user's home path."""
    sanitized = _URL_QUERY_RE.sub(r"\1?<query-redacted>", text)
    sanitized = _SENSITIVE_VALUE_RE.sub(r"\1\2[REDACTED]", sanitized)
    home = str(Path.home())
    if home:
        sanitized = re.sub(re.escape(home), "~", sanitized, flags=re.IGNORECASE)
    return sanitized


def export_sanitized_log(destination: str | Path) -> Path:
    """Write a sanitized copy of the current application log."""
    output = Path(destination)
    if os.path.normcase(output.resolve()) == os.path.normcase(LOG_FILE_PATH.resolve()):
        raise OSError("Choose a destination other than the original application log.")
    sanitized = sanitize_log_text(LOG_FILE_PATH.read_text(encoding="utf-8"))
    output.write_text(sanitized, encoding="utf-8")
    return output
