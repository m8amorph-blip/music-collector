"""
Application-wide logging configuration.

Provides a single `get_logger` entry point so every module logs to both
the console and `logs/app.log` with a consistent format.
"""

import logging
from pathlib import Path

from config.settings import LOG_DATE_FORMAT, LOG_FILE, LOG_FORMAT, LOG_LEVEL

_CONFIGURED = False


def _configure_root_logger() -> None:
    """Configure the root logger with a file handler and a console handler.

    This runs only once per process, regardless of how many times
    `get_logger` is called.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    log_path: Path = LOG_FILE
    log_path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(LOG_LEVEL)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return a configured logger for the given module name.

    Args:
        name: Typically `__name__` of the calling module.

    Returns:
        A `logging.Logger` instance writing to console and `logs/app.log`.
    """
    _configure_root_logger()
    return logging.getLogger(name)
