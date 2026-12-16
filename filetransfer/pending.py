"""Items that could not be received (held or failed), kept on this PC until they are received or removed.

Requirement CTL-06. The list lives in its own small SQLite file in the app data folder, beside the transfer log:
it is not the "last successful copy" database that protects conflicts, and the 90-day clean-up of daily logs and
result history never touches it. Only paths, states and reasons are stored. No file content is stored, nothing here
reads or deletes a business file, and removing an item from the list leaves files, the NAS and the logs alone.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import hashlib
import sqlite3

from .transfer import inspect_file


PENDING_FILE = "pending-items.sqlite3"
MAX_REASON = 2000
SAME_FILE_REASONS = (
    "수정 시각과 크기가 같아 대상 파일을 유지했습니다.",   # transfer.py: the plan found a file that is already the same
    "선택에 따라 대상 파일을 유지했습니다.",               # the user chose to keep a same-metadata file
)


@dataclass(frozen=True)
class PendingItem:
    mode: str          # "normal", "sequence" or "video": the screen the item was received on
    base: str          # the folder (or sequence base) the path is relative to, POSIX; "" is the work root
    path: str          # POSIX path relative to base
    status: str        # 보류 or 실패
    reason: str
    policy: str        # the overwrite rule of that transfer; "" for a single file
    source_site: str   # the office the file comes from
    target_site: str   # the office that receives it (this PC's)
    first_at: str      # "YYYY-MM-DD HH:MM:SS"
    last_at: str
    tries: int

    @property
    def key(self):
        return self.mode, self.base, self.path

    @property
    def group(self):
        return self.mode, self.base

    @property
    def full_path(self):
        return f"{self.base}/{self.path}" if self.base else self.path


def scope_id(settings):
    """Which connection a list belongs to: this office and the server and folder it talks through.

    Items of another connection (another server, another office) are never shown or retried together."""
    text = "|".join(str(getattr(settings, name, "")) for name in ("office", "host", "port", "remote"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class PendingStore:
    def __init__(self, path, scope):
        state = inspect_file(path)
        if state is not None and not state.regular:
            raise OSError("남은 항목 기록은 일반 파일이어야 합니다.")
        self.path, self.scope = path, scope
        with closing(self.connect()):
            pass

    def connect(self):
        database = sqlite3.connect(self.path)
        database.execute(
            "CREATE TABLE IF NOT EXISTS pending_items ("
            "scope TEXT NOT NULL, mode TEXT NOT NULL, base TEXT NOT NULL, path TEXT NOT NULL, "
            "status TEXT NOT NULL, reason TEXT NOT NULL, policy TEXT NOT NULL, "
            "source_site TEXT NOT NULL, target_site TEXT NOT NULL, "
            "first_at TEXT NOT NULL, last_at TEXT NOT NULL, tries INTEGER NOT NULL, "
            "PRIMARY KEY (scope, mode, base, path))"
        )
        return database

    def items(self):
        """Every item of this connection: the most recently tried first."""
        with closing(self.connect()) as database:
            rows = database.execute(
                "SELECT mode, base, path, status, reason, policy, source_site, target_site, first_at, last_at, tries "
                "FROM pending_items WHERE scope = ? ORDER BY last_at DESC, base, path", (self.scope,)).fetchall()
        return [PendingItem(*row) for row in rows]

    def update(self, group, policy, source_site, target_site, held, resolved):
        """One finished transfer: `held` are (path, status, reason) that could not be received, `resolved` are paths
        that were received or turned out to be the same already. Returns the whole list as it is now."""
        mode, base = group
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with closing(self.connect()) as database, database:
            for path in resolved:
                database.execute("DELETE FROM pending_items WHERE scope = ? AND mode = ? AND base = ? AND path = ?",
                                 (self.scope, mode, base, path))
            for path, status, reason in held:
                database.execute(
                    "INSERT INTO pending_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT (scope, mode, base, path) DO UPDATE SET status = excluded.status, "
                    "reason = excluded.reason, policy = excluded.policy, source_site = excluded.source_site, "
                    "target_site = excluded.target_site, last_at = excluded.last_at, tries = tries + 1",
                    (self.scope, mode, base, path, status, reason[:MAX_REASON], policy, source_site, target_site,
                     now, now))
        return self.items()

    def remove(self, keys):
        """Take items off the list. `keys` are (mode, base, path). Files are not involved."""
        with closing(self.connect()) as database, database:
            for mode, base, path in keys:
                database.execute("DELETE FROM pending_items WHERE scope = ? AND mode = ? AND base = ? AND path = ?",
                                 (self.scope, mode, base, path))
        return self.items()
