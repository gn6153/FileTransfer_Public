from contextlib import closing
from datetime import date
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from tkinter import ttk
import unittest

from filetransfer import history
from filetransfer.remote_copy import baseline_db
from filetransfer.ui import theme


class HistoryTests(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.folder = Path(sandbox.name)

    def test_daily_logs_older_than_the_limit_are_removed_and_nothing_else(self):
        log = self.folder / "transfer.log"
        names = ("transfer.log", "transfer.log.2026-08-01", "transfer.log.2026-11-30", "transfer.log.backup",
                 "security.log.2026-01-01", "transfer.log.2026-13-99")
        for name in names:
            (self.folder / name).write_text("x", encoding="utf-8")
        history.remove_old_logs(log, today=date(2026, 12, 3))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),
                         sorted(name for name in names if name != "transfer.log.2026-08-01"))

    def test_old_result_history_is_removed_but_conflict_records_stay(self):
        path = self.folder / "remote-baseline.sqlite3"
        with closing(baseline_db(path)) as database, database:
            database.execute("INSERT INTO copies VALUES ('pair', 'digest')")
            database.execute("INSERT INTO transfer_log VALUES (datetime('now', '-200 days'), 'old', '성공', '')")
            database.execute("INSERT INTO transfer_log VALUES (datetime('now', '-10 days'), 'new', '성공', '')")
        history.remove_old_results(path)
        with closing(baseline_db(path)) as database:
            self.assertEqual([row[0] for row in database.execute("SELECT source FROM transfer_log")], ["new"])
            self.assertEqual(database.execute("SELECT COUNT(*) FROM copies").fetchone()[0], 1)
        history.remove_old_results(self.folder / "missing.sqlite3")
        self.assertFalse((self.folder / "missing.sqlite3").exists())

    def test_the_transfer_log_turns_over_daily(self):
        root = logging.getLogger()
        before, level = list(root.handlers), root.level
        root.handlers = [h for h in before if not isinstance(h, TimedRotatingFileHandler)]
        try:
            history.configure_transfer_log(self.folder / "transfer.log")
            history.configure_transfer_log(self.folder / "transfer.log")
            daily = [h for h in root.handlers if isinstance(h, TimedRotatingFileHandler)]
            self.assertEqual(len(daily), 1)
            self.assertEqual((daily[0].when, daily[0].backupCount), ("MIDNIGHT", history.KEEP_DAYS))
            daily[0].close()
        finally:
            root.handlers, root.level = before, level


class HoverColorTests(unittest.TestCase):
    def test_hovered_choices_and_headings_keep_a_dark_background(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        theme.install(root)
        style = ttk.Style(root)
        for name in ("TRadiobutton", "Files.Treeview.Heading", "Seoul.Files.Treeview.Heading",
                     "Gwangju.Files.Treeview.Heading", "Results.Treeview.Heading"):
            with self.subTest(style=name):
                background = str(style.lookup(name, "background", ["active"]))
                self.assertIn(background, (theme.surface_hover, theme.surface_pick), name)


if __name__ == "__main__":
    unittest.main()
