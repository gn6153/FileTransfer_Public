"""Bounded local security events. Never log untrusted payloads or exception text."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3

from .paths import data_directory
from .transfer import inspect_file, require_local_folder


LOGGER = logging.getLogger("filetransfer.security")
LOGGER.addHandler(logging.NullHandler())
LOGGER.propagate = False
MAX_REPLAY_ENTRIES = 4096
MAX_FILE_BYTES = 32 * 1024**3
DISK_RESERVE = 1024**3


def audit(event):
    LOGGER.warning("%s", event)


def state_path(name):
    directory = data_directory()
    directory.mkdir(exist_ok=True)
    require_local_folder(directory)
    path = directory / name
    state = inspect_file(path)
    if state is not None and not state.regular:
        raise OSError("보안 상태 파일은 일반 파일이어야 합니다.")
    return path


def configure_audit():
    if any(isinstance(handler, RotatingFileHandler) for handler in LOGGER.handlers):
        return
    path = state_path("security.log")
    for index in range(1, 4):
        state_path(f"{path.name}.{index}")
    handler = RotatingFileHandler(path, maxBytes=256 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    LOGGER.addHandler(handler)


class ReplayWindow:
    def __init__(self, path, maximum=MAX_REPLAY_ENTRIES):
        self.path = Path(path)
        self.maximum = maximum

    def claim(self, request_id, expires, now):
        state = inspect_file(self.path)
        if state is not None and not state.regular:
            raise OSError("요청 기록에 접근할 수 없습니다.")
        database = sqlite3.connect(self.path)
        try:
            with database:
                database.execute("BEGIN IMMEDIATE")
                database.execute("CREATE TABLE IF NOT EXISTS replay (id TEXT PRIMARY KEY, expires REAL NOT NULL)")
                database.execute("DELETE FROM replay WHERE expires < ?", (now,))
                if database.execute("SELECT 1 FROM replay WHERE id = ?", (request_id,)).fetchone():
                    return "duplicate_request"
                if database.execute("SELECT COUNT(*) FROM replay").fetchone()[0] >= self.maximum:
                    return "replay_window_full"
                database.execute("INSERT INTO replay VALUES (?, ?)", (request_id, expires))
                return None
        finally:
            database.close()
