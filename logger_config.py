"""
Logging Configuration
======================

Centralised logging setup replacing ad-hoc print statements.
"""

import os
import time
import logging
import logging.handlers
from pathlib import Path
from datetime import datetime


# Log format strings
DEFAULT_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
DETAILED_FORMAT = (
    "%(asctime)s - %(name)s - %(levelname)s "
    "[%(filename)s:%(lineno)d] - %(message)s"
)
SIMPLE_FORMAT = "%(levelname)s: %(message)s"


def setup_logging(
    log_level: str = "INFO",
    log_file: str = None,
    log_dir: str = "./log",
    enable_console: bool = True,
    enable_file: bool = True,
) -> logging.Logger:
    """
    Configure the root logger.

    Args:
        log_level: Logging level string.
        log_file: Log file name (auto-generated if None).
        log_dir: Directory for log files.
        enable_console: Attach console handler.
        enable_file: Attach rotating file handler.

    Returns:
        The configured root logger.
    """
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    root_logger.handlers.clear()

    formatter = logging.Formatter(DETAILED_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    simple_formatter = logging.Formatter(SIMPLE_FORMAT)

    if enable_console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(simple_formatter)
        root_logger.addHandler(console_handler)

    if enable_file:
        if log_file is None:
            log_file = f"pic_agent_{datetime.now().strftime('%Y%m%d')}.log"

        log_filepath = log_path / log_file
        file_handler = logging.handlers.RotatingFileHandler(
            log_filepath,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Get a named logger instance."""
    return logging.getLogger(name)


class LoggerMixin:
    """Mixin that provides a self.logger property."""

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(self.__class__.__name__)


def log_function_call(func):
    """Decorator that logs function entry/exit."""
    def wrapper(*args, **kwargs):
        func_logger = logging.getLogger(func.__module__)
        func_logger.debug("Calling: %s", func.__name__)
        try:
            result = func(*args, **kwargs)
            func_logger.debug("%s succeeded", func.__name__)
            return result
        except Exception as e:
            func_logger.error("%s failed: %s", func.__name__, e)
            raise
    return wrapper


def log_execution_time(func):
    """Decorator that logs function execution time."""
    def wrapper(*args, **kwargs):
        func_logger = logging.getLogger(func.__module__)
        start = time.time()
        try:
            result = func(*args, **kwargs)
            elapsed = time.time() - start
            func_logger.info("%s completed in %.2fs", func.__name__, elapsed)
            return result
        except Exception as e:
            elapsed = time.time() - start
            func_logger.error(
                "%s failed after %.2fs: %s", func.__name__, elapsed, e,
            )
            raise
    return wrapper


# Default initialisation
def init_default_logging():
    """Initialise with default settings."""
    setup_logging(
        log_level="INFO",
        log_dir="./log",
        enable_console=True,
        enable_file=True,
    )


# Module-level convenience functions
def debug(msg: str, *args, **kwargs):
    logging.debug(msg, *args, **kwargs)


def info(msg: str, *args, **kwargs):
    logging.info(msg, *args, **kwargs)


def warning(msg: str, *args, **kwargs):
    logging.warning(msg, *args, **kwargs)


def error(msg: str, *args, **kwargs):
    logging.error(msg, *args, **kwargs)


def critical(msg: str, *args, **kwargs):
    logging.critical(msg, *args, **kwargs)
