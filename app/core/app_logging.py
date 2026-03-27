from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading

from app.core.paths import project_root, user_root
from app.storage.files import ensure_dir


LOGGER_NAME = "tabletop_master"
DEFAULT_RETENTION_DAYS = 14
DEFAULT_MAX_FILE_BYTES = 4 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 8
DEFAULT_KEEP_FILES = 12

_LOCK = threading.Lock()
_CONFIGURED = False
_ACTIVE_LOG_DIR: Path | None = None


def log_dir() -> Path:
    global _ACTIVE_LOG_DIR
    if _ACTIVE_LOG_DIR and _ACTIVE_LOG_DIR.exists():
        return _ACTIVE_LOG_DIR

    candidates = [
        user_root() / "logs",
        project_root() / "runtime_logs",
        Path.cwd() / "runtime_logs",
    ]
    for candidate in candidates:
        try:
            ensure_dir(candidate)
            probe = candidate / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            _ACTIVE_LOG_DIR = candidate
            return candidate
        except OSError:
            continue

    # Last resort: return user-local path even if it may fail later.
    _ACTIVE_LOG_DIR = user_root() / "logs"
    return _ACTIVE_LOG_DIR


def log_file_path() -> Path:
    return log_dir() / "app.log"


def setup_app_logging(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    keep_files: int = DEFAULT_KEEP_FILES,
) -> logging.Logger:
    global _CONFIGURED
    with _LOCK:
        logger = logging.getLogger(LOGGER_NAME)
        if _CONFIGURED:
            try:
                _cleanup_old_logs(retention_days=retention_days, keep_files=keep_files)
            except OSError:
                pass
            return logger

        logger.setLevel(logging.INFO)
        logger.propagate = False
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        file_logging_enabled = False
        try:
            file_handler = RotatingFileHandler(
                log_file_path(),
                maxBytes=max(1024 * 256, int(max_file_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
            )
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
            file_logging_enabled = True
        except OSError:
            file_logging_enabled = False

        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

        _CONFIGURED = True
        if file_logging_enabled:
            _cleanup_old_logs(retention_days=retention_days, keep_files=keep_files)
            logger.info(
                "Logging initialized: file=%s retention_days=%s max_file_bytes=%s backup_count=%s keep_files=%s",
                log_file_path(),
                retention_days,
                max_file_bytes,
                backup_count,
                keep_files,
            )
        else:
            logger.warning("Logging initialized with console-only fallback (file logging unavailable).")
        return logger


def get_logger(component: str | None = None) -> logging.Logger:
    base = setup_app_logging()
    if not component:
        return base
    return base.getChild(component)


def _cleanup_old_logs(*, retention_days: int, keep_files: int) -> None:
    directory = log_dir()
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))
    candidates = [path for path in directory.glob("app.log*") if path.is_file()]

    for path in candidates:
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            if modified < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            continue

    remaining = sorted(
        [path for path in directory.glob("app.log*") if path.is_file()],
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for stale in remaining[max(1, int(keep_files)) :]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            continue
