"""Small bounded timing log: where does the time go (connect, relay check, list, transfer)?

Only event names and numbers are written. Never file names, paths, keys or server text.
"""
from contextlib import contextmanager
import logging
from logging.handlers import RotatingFileHandler
import time

from .security import state_path


LOGGER = logging.getLogger("filetransfer.timing")
LOGGER.addHandler(logging.NullHandler())
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False


def configure_timing():
    if any(isinstance(handler, RotatingFileHandler) for handler in LOGGER.handlers):
        return
    path = state_path("timing.log")
    for index in range(1, 3):
        state_path(f"{path.name}.{index}")
    handler = RotatingFileHandler(path, maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    LOGGER.addHandler(handler)


def record(event, **fields):
    parts = [event]
    for name, value in fields.items():
        parts.append(f"{name}={value:.3f}" if isinstance(value, float) else f"{name}={value}")
    LOGGER.info(" ".join(parts))


@contextmanager
def timed(event, **fields):
    started = time.perf_counter()
    try:
        yield
    finally:
        record(event, seconds=time.perf_counter() - started, **fields)
