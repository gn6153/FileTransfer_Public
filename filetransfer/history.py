"""Keeping this PC's records bounded: one transfer log per day, and old history removed together.

transfer.log is today's log; earlier days become transfer.log.YYYY-MM-DD. Daily logs and the per-file result
history in the database are kept for KEEP_DAYS. The "last successful copy" records used for conflict
protection are never touched.
"""
from contextlib import closing
from datetime import date, timedelta
import logging
from logging.handlers import TimedRotatingFileHandler
import re
import sqlite3

from .remote_copy import baseline_db
from .security import audit
from .transfer import inspect_file


KEEP_DAYS = 90


def configure_transfer_log(path):
    """Add the daily transfer log to the root logger once."""
    root = logging.getLogger()
    if any(isinstance(handler, TimedRotatingFileHandler) for handler in root.handlers):
        return
    handler = TimedRotatingFileHandler(path, when="midnight", backupCount=KEEP_DAYS, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def remove_old_logs(path, today=None, keep_days=KEEP_DAYS):
    """Delete daily logs older than keep_days. Only regular files named exactly like our daily logs."""
    oldest = (today or date.today()) - timedelta(days=keep_days)
    pattern = re.compile(re.escape(path.name) + r"\.(\d{4}-\d{2}-\d{2})")
    for candidate in path.parent.glob(f"{path.name}.*"):
        match = pattern.fullmatch(candidate.name)
        if not match:
            continue
        try:
            day = date.fromisoformat(match[1])
            state = inspect_file(candidate)
            if day < oldest and state is not None and state.regular:
                candidate.unlink()
        except (OSError, ValueError):
            audit("history_cleanup_failed")


def remove_old_results(database_path, keep_days=KEEP_DAYS):
    """Delete per-file result history older than keep_days. The conflict records (copies) stay."""
    try:
        if not database_path.exists():
            return
        with closing(baseline_db(database_path)) as database, database:
            database.execute("DELETE FROM transfer_log WHERE recorded_at < datetime('now', ?)", (f"-{keep_days} days",))
    except (OSError, sqlite3.Error):
        audit("history_cleanup_failed")
