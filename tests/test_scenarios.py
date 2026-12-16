"""End-to-end scenarios: the real main window against a fake FTPS server and two dummy office folders.

Dialogs are answered by the test. Nothing here touches a real server or real work files.
"""
from contextlib import nullcontext
import _winapi
import gc
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from filetransfer import receiving, relay, remote_copy, sequence
from filetransfer import sequence_sync as sync
from filetransfer.ui import keyboard, theme
from filetransfer.remote_site import RemoteSite
from filetransfer.ui import local
from test_relay import FakeFTPS

OLD = 1_600_000_000_000_000_000
MID = 1_700_000_000_000_000_000
NEW = 1_750_000_000_000_000_000


def put(root, relative, data, when=MID):
    path = Path(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(when, when))
    return path


def snapshot(root):
    """{relative posix path: bytes} of every file below root."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in Path(root).rglob("*") if path.is_file()}


class Window(unittest.TestCase):
    """Seoul's window; Gwangju is the other office behind the fake server."""

    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.work = Path(sandbox.name)
        self.gwangju = self.work / "gwangju"
        self.seoul = self.work / "seoul"
        self.gw_drive = self.work / "gw_drive"
        self.se_drive = self.work / "se_drive"
        for folder in (self.gwangju, self.seoul, self.gw_drive, self.se_drive):
            folder.mkdir()
        self.key = bytes(range(32))
        self.ftp = FakeFTPS(self.gwangju, self.key)
        self.ftp.drive = self.gw_drive
        self.ftp.offices = {"gwangju": (self.gwangju, self.work / "gw.sqlite3")}
        self.answers = SimpleNamespace(rule="all", confirm=True, newer=False, matching=True, change=True)
        self.asked = []
        self.calls = []
        for patcher in (
            patch.object(relay, "connect", return_value=nullcontext(self.ftp)),
            patch("filetransfer.remote_site.baseline_path", return_value=self.work / "se.sqlite3"),
            patch.object(local, "OverwriteChoiceDialog", side_effect=self.choose_rule),
            patch.object(local, "BatchConfirmDialog", side_effect=self.confirm_plan),
            patch.object(local, "OverwriteDialog", side_effect=lambda *a, **k: Mock(result="overwrite")),
            patch.object(local.messagebox, "askyesno", side_effect=self.ask_yes_no),
            patch.object(local.messagebox, "showinfo", side_effect=self.show),
            patch.object(local.messagebox, "showwarning", side_effect=self.show),
            patch.object(local.messagebox, "showerror", side_effect=self.show),
            patch.object(local.TransferApp, "hint", autospec=True, side_effect=self.record_hint),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- dialog answers ------------------------------------------------------
    def choose_rule(self, parent, count, same, examples, source, target, previews=None, **options):
        self.previews = previews(False, False)
        self.rule_window = options
        self.asked.append(("rule", count))
        rule = self.answers.rule
        return Mock(result=None if rule is None else
                    (rule, rule == "all" and self.answers.newer, bool(self.answers.matching)))

    def confirm_plan(self, parent, message, counts, **options):
        self.asked.append(("plan", dict(counts)))
        return Mock(result=self.answers.confirm)

    def ask_yes_no(self, title, message, **options):
        self.asked.append((title, message))
        return self.answers.change

    def record_hint(self, app, text, seconds=8):
        """A remark on the progress line (it replaces a window)."""
        self.asked.append(("안내", text))

    def hints(self):
        return [text for title, text in self.asked if title == "안내"]

    def strip(self, key="mine"):
        """(kind, title, sub, buttons) of a notice strip line, or None."""
        return self.app.notices.shown.get(key)

    def show(self, title, message, **options):
        # 긴 목록은 창의 목록 상자(items)에 들어간다. 시험에서는 글에 이어 붙여 같은 내용을 확인한다.
        rows = "".join(f"\n{name}\t{reason}" for name, reason in options.get("items") or ())
        self.asked.append((title, str(message) + rows))

    # -- window --------------------------------------------------------------
    def open(self, drive=True):
        settings = SimpleNamespace(office="seoul", root=self.seoul, drive=self.se_drive, host="h", port=200,
                                   user="u", remote="/r")
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close_window)
        site = RemoteSite(settings, "", self.key, Event())
        drive_site = RemoteSite(settings, "", self.key, site.cancel, area="drive", link=site.link) if drive else None
        for item in (site, drive_site):
            if item is not None:
                self.count_requests(item)
        self.app = local.TransferApp(self.root, site.root, self.seoul, self.work / "t.log", remote=site, drive=drive_site)
        for item in (self.app.runner_remote, self.app.runner_drive):
            if item is not None:
                self.count_requests(item)
        self.settle()
        return self.app

    def count_requests(self, site):
        original = site.exchange

        def counted(action, **fields):
            self.calls.append(action)
            return original(action, **fields)

        site.exchange = counted

    def close_window(self):
        try:
            self.app.queue.clear()
            if self.app.running is not None:
                self.app.running.control.stopped.set()
                self.app.running.control.paused.clear()
            self.app.control.stopped.set()
            self.app.control.paused.clear()
            self.app.executor.shutdown(wait=True)
            self.app.runner.shutdown(wait=True)
            self.root.destroy()
        except (tk.TclError, AttributeError):
            pass
        # 닫은 창의 Tk 객체를 여기(주 스레드)에서 정리한다. 다음 시험의 작업 스레드에서 정리되면 그 스레드가 멈춘다.
        self.app = self.root = None
        gc.collect()

    def settle(self, timeout=60):
        end = time.monotonic() + timeout
        quiet = 0
        while quiet < 5:
            self.root.update()
            busy = self.app.job is not None or self.app.waiting or self.app.running is not None
            quiet = 0 if busy else quiet + 1
            time.sleep(0.01)
            self.assertLess(time.monotonic(), end, "the window did not become idle")

    def source_tree(self):
        return self.app.panes[self.app.source_site].tree

    def enter(self, relative):
        self.assertTrue(self.app.set_view(Path(relative), self.app.source_site, self.app.local_site))
        self.settle()

    def expand(self, key):
        tree = self.source_tree()
        tree.focus(key)
        self.app.change_expansion(self.app.source_site, True)
        self.settle()

    def transfer(self, *names):
        missing = [name for name in names if not self.source_tree().exists(name)]
        self.assertFalse(missing, (missing, self.source_tree().get_children(), self.app.peer_waiting, self.asked, self.calls))
        self.source_tree().selection_set(*names)
        self.root.update()
        self.calls.clear()
        self.app.start()
        self.settle()
        return self.statuses()

    def statuses(self):
        return {Path(str(path)).as_posix(): result.status for path, result in self.app.last_results}


class GeneralTransferScenarios(Window):
    def test_a_same_sized_file_that_is_newer_here_counts_as_nothing_to_receive(self):
        for name, theirs, mine in (("dated.txt", OLD, NEW), ("theirs.txt", NEW, OLD)):
            put(self.gwangju, name, b"1234", theirs)
            put(self.seoul, name, b"abcd", mine)
        app = self.open()
        tree = self.source_tree()
        self.assertEqual(tree.set("dated.txt", "comparison"), "같음 · 서울 날짜만 최신")
        app.hide_same.set(True); app.toggle_filter(); self.settle()
        for office in ("광주", "서울"):
            self.assertEqual(app.panes[office].tree.get_children(), ("theirs.txt",))
        # 보기만 바뀐다. 직접 고르면 전과 같이 규칙과 확인 창을 거쳐 받는다.
        app.hide_same.set(False); app.toggle_filter(); self.settle()
        self.answers.newer = True
        self.transfer("dated.txt")
        self.assertEqual((self.seoul / "dated.txt").read_bytes(), b"1234")

    def test_program_files_are_received_like_any_other_file(self):
        # lstat marks .exe/.bat/.cmd as executable from the name; an open handle has no such bit (실제 시험에서 보류됨)
        for name in ("tool.exe", "run.bat", "step.cmd"):
            put(self.gwangju, name, b"MZ" + name.encode(), NEW)
        self.open()
        self.assertEqual(self.transfer("tool.exe", "run.bat", "step.cmd"),
                         {"tool.exe": "성공", "run.bat": "성공", "step.cmd": "성공"})
        self.assertEqual((self.seoul / "tool.exe").read_bytes(), b"MZtool.exe")

    def test_hiding_same_files_hides_them_in_both_lists(self):
        for root_ in (self.gwangju, self.seoul):
            put(root_, "same.txt", b"same", MID)
            put(root_, "pack/same.txt", b"same", MID)
        put(self.gwangju, "changed.txt", b"new!", NEW)
        put(self.seoul, "changed.txt", b"old", OLD)
        put(self.seoul, "mine.txt", b"mine")
        app = self.open()
        lists = lambda: {office: set(app.panes[office].tree.get_children()) for office in ("광주", "서울")}
        app.hide_same.set(True); app.toggle_filter(); self.settle()
        self.assertEqual(lists(), {"광주": {"changed.txt"}, "서울": {"changed.txt", "mine.txt"}})
        app.hide_same.set(False); app.toggle_filter(); self.settle()
        self.assertEqual(lists()["서울"], {"same.txt", "pack", "changed.txt", "mine.txt"})

    def test_touchpad_scrolling_moves_a_list_row_by_row(self):
        for number in range(200):
            put(self.gwangju, f"f{number:03}.txt", b"x")
        self.open()
        self.root.deiconify()
        tree = self.source_tree()
        self.root.update()
        for step in range(10):
            tree.event_generate("<TouchpadScroll>", delta=(-10) & 0xffff, serial=step, when="now")
            self.root.update()
        moved = round(tree.yview()[0] * 200)
        self.assertEqual(moved, 100 // theme.ROW_PIXELS)  # 100픽셀 = 3줄. 고치기 전에는 수십 줄을 건너뛰었다

    def test_choosing_a_file_inside_an_opened_folder_takes_only_that_file(self):
        put(self.gwangju, "folder/one.txt", b"1")
        put(self.gwangju, "folder/two.txt", b"2")
        (self.seoul / "folder").mkdir()
        self.open()
        self.expand("folder")
        self.assertEqual(set(self.transfer("folder/one.txt")), {"folder/one.txt"})
        self.assertEqual(set(snapshot(self.seoul)), {"folder/one.txt"})

    def test_the_end_of_a_transfer_blinks_the_taskbar_and_says_so_once(self):
        put(self.gwangju, "one.txt", b"1")
        put(self.gwangju, "folder/two.txt", b"2")
        self.open()
        for name in ("one.txt", "folder"):
            self.asked.clear()
            self.app.notices.clear()
            with patch.object(local.messagebox, "flash_taskbar") as flash:
                self.transfer(name)
            self.assertEqual(self.strip()[:3], ("ok", "가져오기 완료 · 1개", "가져옴 1"))
            self.assertEqual([title for title, _ in self.asked if title.endswith("완료")], [], "창은 뜨지 않는다")
            flash.assert_called_once_with(self.root)

    def test_the_log_tells_how_far_a_press_of_the_transfer_button_got(self):
        put(self.gwangju, "folder/in/new.txt", b"new")
        app = self.open()
        with self.assertLogs(level="INFO") as logs:
            app.trace_press()  # 아무것도 고르지 않아 꺼진 단추
            self.transfer("folder")
        lines = "\n".join(line for line in logs.output if "[전송 진단]" in line)
        for expected in ("버튼 눌림 · 꺼짐", "확인 시작 · 선택 1개", "분석 완료 · 항목 1개", "가져오기 확인 창 표시",
                         "가져오기 확인 창 답 · True", "전송 실행 · 받을 항목 1개"):
            self.assertIn(expected, lines)
        self.assertNotIn("new.txt", lines)
        self.assertTrue(app.transfer_button.bind("<ButtonPress-1>"))

    def test_first_open_asks_once_and_idle_or_selecting_asks_nothing(self):
        put(self.gwangju, "a.txt", b"a")
        put(self.gwangju, "folder/b.txt", b"b")
        app = self.open()
        self.assertEqual(self.calls, ["list"])
        self.calls.clear()
        for _ in range(100):
            self.root.update()
            time.sleep(0.01)
        self.source_tree().selection_set("a.txt", "folder")
        app.hide_same.set(False)
        self.root.update()
        self.assertEqual(self.calls, [])

    def test_files_the_other_office_is_receiving_are_warned_about_once_and_left_pending(self):
        for number in range(3):
            put(self.gwangju, f"f/{number}.txt", b"data%d" % number)
        self.addCleanup(receiving._paths.clear)
        receiving.hold(self.gwangju, ["f/1.txt"])  # 광주가 이 파일을 받는 중
        self.open()
        statuses = self.transfer("f")
        self.assertEqual(statuses, {"f/0.txt": "성공", "f/1.txt": "보류", "f/2.txt": "성공"})
        self.assertEqual([title for title, _ in self.asked].count("상대가 받는 중인 파일"), 1)
        self.assertFalse((self.seoul / "f/1.txt").exists())

        receiving._paths.clear()  # 광주의 전송이 끝났다
        self.app.retry_failed()
        self.settle()
        self.assertEqual(snapshot(self.seoul)["f/1.txt"], b"data1")

    def test_clicking_a_heading_sorts_both_lists_without_asking_the_nas_again(self):
        for root_ in (self.gwangju, self.seoul):
            put(root_, "b.txt", b"22", NEW)
            put(root_, "a.txt", b"333", MID)
            put(root_, "c.txt", b"1", OLD)
            put(root_, "z_folder/in.txt", b"in")
        app = self.open()
        trees = [app.panes[office].tree for office in ("광주", "서울")]
        self.calls.clear()

        def order(column):
            app.sort_by(column)
            self.root.update()
            first, second = (list(tree.get_children()) for tree in trees)
            self.assertEqual(first, second)
            return first

        self.assertEqual(order("#0"), ["z_folder", "a.txt", "b.txt", "c.txt"])  # 폴더가 먼저
        self.assertEqual(order("#0"), ["z_folder", "c.txt", "b.txt", "a.txt"])
        self.assertEqual(order("size"), ["z_folder", "c.txt", "b.txt", "a.txt"])
        self.assertEqual(order("size"), ["z_folder", "a.txt", "b.txt", "c.txt"])
        self.assertEqual(order("modified"), ["z_folder", "c.txt", "a.txt", "b.txt"])
        self.assertIn("▲", trees[0].heading("modified", "text"))
        self.assertNotIn("▲", trees[0].heading("size", "text"))
        self.assertEqual(self.calls, [])

    def test_a_large_single_file_moves_the_progress_bar_while_it_arrives(self):
        put(self.gwangju, "movie.mp4", b"m" * (3 * 1024 * 1024))
        seen = []
        original = self.ftp.retrbinary

        def in_blocks(command, callback, **options):  # 실제 FTP처럼 1 MiB씩 도착한다
            def split(data):
                for start in range(0, len(data), 1 << 20):
                    callback(data[start:start + (1 << 20)])

            return original(command, split, **options)

        with patch.object(remote_copy, "SMALL_FILE_BYTES", 10), patch.object(self.ftp, "retrbinary", in_blocks):
            app = self.open()
            report = app.report_progress
            app.report_progress = lambda copied, total: (seen.append((copied, total)), report(copied, total))
            self.assertEqual(self.transfer("movie.mp4"), {"movie.mp4": "성공"})
        self.assertTrue(any(0 < copied < total for copied, total in seen), seen)

    def test_dragging_the_split_bar_lays_out_once_on_release(self):
        app = self.open()
        self.root.deiconify()
        self.root.geometry("1200x800")
        self.root.update()
        app.toggle_dock()                       # 결과·로그는 평소 접혀 있다. 펼쳐야 목록과의 경계 막대가 생긴다
        self.root.update()
        split = app.split_pane
        start = split.sashpos(0)
        x = split.winfo_width() // 2
        y = next(y for y in range(start - 2, start + 12) if split.identify(x, y) != "")
        split.event_generate("<ButtonPress-1>", x=x, y=y)
        for step in (20, 40, 60):
            split.event_generate("<B1-Motion>", x=x, y=y + step, state=0x100)
            self.root.update()
            self.assertEqual(split.sashpos(0), start)  # 끄는 동안에는 화면을 다시 배치하지 않는다
        split.event_generate("<ButtonRelease-1>", x=x, y=y + 60)
        self.root.update()
        self.assertEqual(split.sashpos(0), start + 60, (split.winfo_height(), start, app.lower.winfo_height(),
                                                         app.lower.winfo_reqheight()))

    def test_both_list_filters_over_every_kind_of_difference(self):
        def both(name, theirs=b"1", mine=b"1", their_time=MID, my_time=MID):
            put(self.gwangju, name, theirs, their_time)
            put(self.seoul, name, mine, my_time)

        both("same.txt")
        both("newer_there.txt", their_time=NEW)
        both("newer_here.txt", my_time=NEW)
        both("size.txt", theirs=b"22")
        both("part_second.txt", their_time=MID + 100)       # 화면의 초 단위 표시는 같지만 시각이 다르다
        put(self.gwangju, "missing.txt", b"m")
        put(self.seoul, "only_here.txt", b"s")
        both("all_same/x.txt")
        both("deep_diff/sub/y.txt", their_time=NEW)
        both("deep_missing/sub/keep.txt")
        put(self.gwangju, "deep_missing/sub/z.txt", b"z")
        put(self.gwangju, "no_folder/a.txt", b"a")
        both("mixed/same.txt")
        put(self.gwangju, "mixed/new.txt", b"n")
        for root_ in (self.gwangju, self.seoul):
            (root_ / "empty_both").mkdir()
        (self.gwangju / "empty_there").mkdir()
        app = self.open()
        everything = set(self.source_tree().get_children())
        differing = {"newer_there.txt", "size.txt", "part_second.txt"}  # newer_here는 크기가 같아 받을 것이 없다
        missing = {"missing.txt", "deep_missing", "no_folder", "mixed", "empty_there"}

        def show(hide_same, only_missing):
            app.hide_same.set(hide_same)
            app.only_missing.set(only_missing)
            app.apply_filters()
            self.settle()
            return set(self.source_tree().get_children())

        self.assertEqual(show(True, False), differing | missing | {"deep_diff"})
        self.assertEqual(show(False, True), missing)      # 내 쪽에 있는 파일은 달라도 숨긴다
        self.assertEqual(show(True, True), missing)
        self.assertEqual(show(False, False), everything)

        # 펼친 폴더 안에도 같은 규칙이 적용되고, 켜고 끄고 정렬해도 목록이 깨지지 않는다
        for key in ("mixed", "deep_missing", "all_same"):
            self.expand(key)
        show(False, True)
        tree = self.source_tree()
        self.assertEqual(set(tree.get_children("mixed")), {"mixed/new.txt"})
        self.expand("deep_missing/sub")
        self.assertEqual(set(tree.get_children("deep_missing/sub")), {"deep_missing/sub/z.txt"})
        app.sort_by("size")
        self.assertEqual(set(self.source_tree().get_children()), missing)
        self.assertEqual(show(False, False), everything)
        self.assertEqual(set(self.source_tree().get_children("mixed")), {"mixed/same.txt", "mixed/new.txt"})

        # 폴더 안으로 들어가도 필터가 유지되고, 받은 뒤에는 사라진다
        show(False, True)
        self.enter("mixed")
        self.assertEqual(set(self.source_tree().get_children()), {"new.txt"})
        self.assertEqual(self.transfer("new.txt"), {"new.txt": "성공"})
        self.assertEqual(set(self.source_tree().get_children()), set())

    def test_a_stale_open_folder_never_leaves_a_row_without_its_parent(self):
        put(self.gwangju, "folder/new.txt", b"n")
        (self.seoul / "folder").mkdir()
        app = self.open()
        self.expand("folder")
        # 펼친 뒤 상대 파일이 없어졌다면, 하위 확인 결과는 "보일 것 없음"인데 펼쳐 둔 줄은 남아 있다
        (self.gwangju / "folder/new.txt").unlink()
        app.only_missing.set(True)
        app.apply_filters()
        self.settle()
        self.assertEqual(self.source_tree().get_children(), ())

    def test_filtering_reads_below_folders_once_and_again_only_on_refresh(self):
        for name in ("done", "has_new"):
            put(self.gwangju, f"{name}/deep/a.txt", b"a")
            put(self.seoul, f"{name}/deep/a.txt", b"a")
        put(self.gwangju, "has_new/deep/b.txt", b"b")
        app = self.open()
        self.calls.clear()
        with patch.object(remote_copy, "MANIFEST_PAGE", 1):
            app.only_missing.set(True)
            app.toggle_filter()
            self.settle()
        self.assertEqual(self.source_tree().get_children(), ("has_new",))
        scans = self.calls.count("manifest")
        self.assertGreaterEqual(scans, 3)          # 쪽을 나눠 끝까지 읽었다
        app.sort_by("#0")
        app.only_missing.set(False)
        app.toggle_filter()
        app.only_missing.set(True)
        app.toggle_filter()
        self.settle()
        self.assertEqual(self.calls.count("manifest"), scans)

        self.assertEqual(set(self.transfer("has_new").values()), {"성공", "건너뜀"})
        self.assertEqual(self.calls.count("manifest"), 1)   # 전송 계획 한 번. 필터 때문에 다시 훑지 않는다
        self.assertEqual(self.source_tree().get_children(), ())  # 받은 것은 대조 결과에 반영된다

        put(self.gwangju, "done/deep/new.txt", b"n")
        self.calls.clear()
        app.apply_path()                           # 새로고침
        self.settle()
        self.assertIn("manifest", self.calls)
        self.assertEqual(self.source_tree().get_children(), ("done",))

    def test_the_filter_check_can_be_stopped_from_the_window(self):
        for number in range(4):
            put(self.gwangju, f"d{number}/a.txt", b"a")
            put(self.seoul, f"d{number}/a.txt", b"a")
        app = self.open()
        original = app.remote.exchange
        seen = []

        def slow(action, **fields):
            if action == "manifest":
                time.sleep(0.4)
            return original(action, **fields)

        def stop():
            seen.append((app.pause_button.cget("text"), str(app.pause_button.cget("state"))))
            app.toggle_pause()

        app.remote.exchange = slow
        with patch.object(remote_copy, "MANIFEST_PAGE", 1):
            app.only_missing.set(True)
            self.root.after(600, stop)
            app.toggle_filter()
            self.settle()
        self.assertEqual(seen, [("확인 중단", "normal")])
        left = self.source_tree().get_children()
        self.assertTrue(0 < len(left) < 4, left)          # 확인한 폴더는 숨기고 나머지는 보여 준다
        self.assertEqual((app.pause_button.cget("text"), str(app.pause_button.cget("state"))), ("일시 정지", "disabled"))
        app.remote.exchange = original
        app.toggle_filter()                                # 다시 누르면 처음부터 끝까지 확인한다
        self.settle()
        self.assertEqual(self.source_tree().get_children(), ())

    def test_one_transfer_costs_a_fixed_small_number_of_requests(self):
        for number in range(60):
            put(self.gwangju, f"f/{number:03d}.txt", b"x" * number)
        self.open()
        statuses = self.transfer("f")
        self.assertEqual(set(statuses.values()), {"성공"})
        self.assertEqual(len(statuses), 60)
        # 전송 전 재확인 목록 1, 계획 1, 묶음 1, 완료 기록 1, 끝난 뒤 목록 1
        self.assertEqual(sorted(self.calls), ["fetchmany", "list", "list", "manifest", "receiptmany"])

    def test_pulling_folders_into_a_pc_that_has_none_of_them(self):
        put(self.gwangju, "episode/170 변경된 미션/하위/안.txt", b"inside")
        put(self.gwangju, "episode/170 변경된 미션/직속.txt", b"direct")
        put(self.gwangju, "episode/보드.txt", b"board")
        (self.seoul / "episode").mkdir()
        self.open()
        self.enter("episode")
        self.expand("170 변경된 미션")
        statuses = self.transfer("170 변경된 미션/직속.txt", "보드.txt")
        self.assertEqual(set(statuses.values()), {"성공"})
        self.assertEqual((self.seoul / "episode/170 변경된 미션/직속.txt").read_bytes(), b"direct")
        statuses = self.transfer("170 변경된 미션")
        self.assertEqual((self.seoul / "episode/170 변경된 미션/하위/안.txt").read_bytes(), b"inside")
        self.assertNotIn("실패", statuses.values())

    def manual_sync_leftovers(self):
        put(self.gwangju, "s/older_here.txt", b"gwangju", NEW)
        put(self.seoul, "s/older_here.txt", b"seoul-old", OLD)
        put(self.gwangju, "s/newer_here.txt", b"gwangju", OLD)
        put(self.seoul, "s/newer_here.txt", b"seoul-new!", NEW)
        put(self.gwangju, "s/same.txt", b"same", MID)
        put(self.seoul, "s/same.txt", b"same", MID)
        put(self.gwangju, "s/only_gwangju.txt", b"g")
        put(self.seoul, "s/only_seoul.txt", b"mine")

    def test_overwrite_all_never_puts_an_older_file_over_a_newer_one_without_asking(self):
        self.manual_sync_leftovers()
        before = snapshot(self.gwangju)
        self.open()
        statuses = self.transfer("s")
        self.assertEqual(self.rule_window["newer_count"], 1)   # 창에 따로 고르는 칸이 있고 기본은 꺼짐
        self.assertNotIn("plan", [title for title, _ in self.asked])   # 규칙 창이 승인이다. 확인 창은 하나
        self.assertEqual((self.seoul / "s/newer_here.txt").read_bytes(), b"seoul-new!")   # 기본값은 유지
        self.assertEqual((self.seoul / "s/older_here.txt").read_bytes(), b"gwangju")
        self.assertEqual((self.seoul / "s/only_seoul.txt").read_bytes(), b"mine")
        self.assertEqual(statuses["newer_here.txt" if "newer_here.txt" in statuses else "s/newer_here.txt"], "건너뜀")
        self.assertEqual(snapshot(self.gwangju), before)                                   # 원본은 절대 바뀌지 않는다
        self.assertNotIn("보류", statuses.values())

    def test_overwriting_the_newer_file_happens_only_after_an_explicit_yes(self):
        self.manual_sync_leftovers()
        self.answers.newer = True
        self.open()
        self.transfer("s")
        self.assertEqual((self.seoul / "s/newer_here.txt").read_bytes(), b"gwangju")

    def test_newer_rule_and_new_only_rule(self):
        for rule, expected in (("newer", {"older_here.txt": b"gwangju", "newer_here.txt": b"seoul-new!"}),
                               ("new", {"older_here.txt": b"seoul-old", "newer_here.txt": b"seoul-new!"})):
            with self.subTest(rule=rule):
                if rule == "new":
                    self.doCleanups()
                    self.setUp()
                self.manual_sync_leftovers()
                self.answers.rule = rule
                self.open()
                self.transfer("s")
                for name, data in expected.items():
                    self.assertEqual((self.seoul / "s" / name).read_bytes(), data, name)
                self.assertEqual((self.seoul / "s/only_gwangju.txt").read_bytes(), b"g")

    def test_cancelling_any_question_copies_nothing(self):
        self.manual_sync_leftovers()
        before = snapshot(self.seoul)
        self.open()
        self.answers.rule = None
        self.transfer("s")
        self.assertEqual(snapshot(self.seoul), before)
        self.assertNotIn("fetchmany", self.calls)
        self.assertNotIn("fetch", self.calls)

    def test_cancelling_the_confirmation_of_new_files_copies_nothing(self):
        put(self.gwangju, "n/a.txt", b"a")
        put(self.gwangju, "single.txt", b"s")
        (self.seoul / "n").mkdir()
        before = snapshot(self.seoul)
        self.answers.confirm = False
        app = self.open()
        self.transfer("n")
        self.source_tree().selection_set("single.txt")      # 새 파일 1개도 확인받는다
        app.start()
        self.settle()
        self.assertEqual([title for title, _ in self.asked if title == "plan"], ["plan", "plan"])
        self.assertEqual(snapshot(self.seoul), before)
        self.assertNotIn("fetchmany", self.calls)
        self.assertNotIn("fetch", self.calls)
        self.answers.confirm = True
        self.source_tree().selection_set("single.txt")
        app.start()
        self.settle()
        self.assertEqual((self.seoul / "single.txt").read_bytes(), b"s")

    def test_a_second_transfer_of_the_same_folder_changes_nothing(self):
        for number in range(8):
            put(self.gwangju, f"f/{number}.txt", b"x" * number)
        self.open()
        self.transfer("f")
        after = snapshot(self.seoul)
        self.answers.rule = "newer"
        statuses = self.transfer("f")
        self.assertEqual(set(statuses.values()), {"건너뜀"})
        self.assertEqual(snapshot(self.seoul), after)

    def test_a_dropped_connection_leaves_no_partial_files_and_retry_finishes_the_job(self):
        for number in range(20):
            put(self.gwangju, f"f/{number:02d}.txt", b"y" * (number + 1))
        self.open()
        original = self.ftp.on_payload
        self.ftp.on_payload = lambda body: (_ for _ in ()).throw(ConnectionResetError("cut"))
        statuses = self.transfer("f")
        self.assertNotIn("성공", statuses.values())
        self.assertEqual(snapshot(self.seoul), {})
        self.assertEqual(len(self.app.failed_items), 20)
        self.ftp.on_payload = original
        self.calls.clear()
        self.app.retry_failed()
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"}, self.statuses())
        self.assertEqual(len(snapshot(self.seoul)), 20)

    def fail_in_folder(self, count=3):
        """Open the window, go into folder f and fail to receive `count` files. Returns the open window."""
        for number in range(count):
            put(self.gwangju, f"f/{number}.txt", b"data%d" % number)
        (self.seoul / "f").mkdir()                       # 받을 폴더는 양쪽에 있어야 그 안의 파일을 고를 수 있다
        self.open()
        self.enter("f")
        self.good_payload = self.ftp.on_payload
        self.ftp.on_payload = lambda body: (_ for _ in ()).throw(ConnectionResetError("cut"))
        self.transfer(*(f"{number}.txt" for number in range(count)))
        self.assertEqual(len(self.app.pending_items), count, (self.statuses(), self.app.failed_items, self.app.pending_store))
        return self.app

    def restart(self):
        self.close_window()
        self.ftp.on_payload = self.good_payload
        return self.open()

    def test_items_that_could_not_be_received_survive_a_restart_and_disappear_once_received(self):
        self.fail_in_folder()
        self.assertEqual(snapshot(self.seoul), {})
        app = self.restart()                             # 프로그램을 껐다 켰다. 열린 폴더는 처음 폴더다.
        self.assertEqual(app.relative, Path())
        self.assertEqual(len(app.pending_items), 3)
        self.assertEqual(str(app.failed_button.cget("text")), "남은 항목 다시 가져오기 (3)")
        self.assertEqual(str(app.failed_button.cget("state")), "normal")
        app.retry_failed()                               # 저장된 폴더로 가서 그것들만 다시 받는다
        self.settle()
        self.assertEqual(app.relative, Path("f"))
        self.assertEqual(set(self.statuses().values()), {"성공"}, self.statuses())
        self.assertEqual(sorted(snapshot(self.seoul)), ["f/0.txt", "f/1.txt", "f/2.txt"])
        self.assertEqual(app.pending_items, [])
        self.assertEqual(str(app.failed_button.cget("text")), "남은 항목 다시 가져오기")
        self.assertEqual(str(app.failed_button.cget("state")), "disabled")

    def test_an_item_that_turns_out_to_be_the_same_already_leaves_the_list_without_touching_files(self):
        self.fail_in_folder(count=2)
        put(self.seoul, "f/0.txt", b"data0")             # 직접 복사해 둔 같은 파일(수정 시각·크기 같음)
        self.answers.matching, self.answers.rule = False, "new"
        app = self.restart()
        failing = lambda body: (_ for _ in ()).throw(ConnectionResetError("cut"))
        self.ftp.on_payload = failing                      # 1.txt는 이번에도 못 받는다
        app.retry_failed()
        self.settle()
        self.assertEqual([item.path for item in app.pending_items], ["1.txt"])   # 같은 파일이던 0.txt만 목록에서 빠졌다
        self.assertEqual(snapshot(self.seoul), {"f/0.txt": b"data0"})

    def test_removing_items_from_the_list_asks_first_and_changes_nothing_else(self):
        app = self.fail_in_folder()
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=False)) as popup:
            app.delete_pending(app.pending_items[:1])
        self.assertEqual(len(app.pending_items), 3)
        self.assertIn("목록뿐", popup.call_args.args[2])
        self.assertIn("전송 기록(로그)은 그대로", popup.call_args.args[2])
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=True)):
            app.delete_pending(app.pending_items[:2])
        self.assertEqual(len(app.pending_items), 1)
        self.assertEqual(len(app.feedback.pending_items), 1)
        self.assertEqual(sorted(snapshot(self.gwangju)), ["f/0.txt", "f/1.txt", "f/2.txt"])
        self.assertEqual(len(self.restart().pending_items), 1)  # 지운 것은 껐다 켜도 돌아오지 않는다

    def test_the_results_table_copies_chosen_rows_and_offers_removal_only_for_remaining_items(self):
        app = self.fail_in_folder()
        feedback = app.feedback
        rows = feedback.tree.get_children()
        feedback.tree.selection_set(rows[0], rows[1])
        self.assertTrue(feedback.copy_selected())
        lines = self.root.clipboard_get().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line.split("\t")) == 3 for line in lines), lines)
        feedback.select_status("남은 항목")
        shown = feedback.tree.get_children()
        self.assertEqual(len(shown), 3)
        feedback.tree.selection_set(shown[0], shown[2])
        self.assertEqual([item.path for item in feedback.picked_pending()], [feedback.pending_shown[shown[0]].path,
                                                                           feedback.pending_shown[shown[2]].path])
        feedback.copy_selected()
        self.assertTrue(self.root.clipboard_get().splitlines()[0].startswith("f/"))
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=True)):
            feedback.delete_selected()
        self.assertEqual(len(app.pending_items), 1)
        self.assertEqual(len(feedback.tree.get_children()), 1)

    def test_filters_hide_what_has_nothing_to_show_and_turn_off_cleanly(self):
        put(self.gwangju, "same_only/a.txt", b"x"); put(self.seoul, "same_only/a.txt", b"x")
        put(self.gwangju, "has_new/deep/b.txt", b"n"); (self.seoul / "has_new/deep").mkdir(parents=True)
        put(self.gwangju, "top.txt", b"t")
        app = self.open()
        names = lambda: set(self.source_tree().get_children())
        everything = names()
        app.only_missing.set(True); app.apply_filters(); self.settle()
        self.assertEqual(names(), {"has_new", "top.txt"})
        app.only_missing.set(False); app.apply_filters(); self.settle()
        self.assertEqual(names(), everything)

    def test_the_other_office_not_running_is_waiting_not_an_error(self):
        with patch("filetransfer.remote_site.exchange_request", side_effect=relay.PeerUnavailable("없음")):
            app = self.open()
        self.assertTrue(app.peer_waiting)
        self.assertNotIn("폴더 목록을 읽을 수 없습니다", [title for title, _ in self.asked])


class ListMenuScenarios(Window):
    def menu(self, tree, row, show):
        """Right click a row; returns the menu entries instead of showing a real menu."""
        entries = []
        with patch.object(keyboard, "popup_menu", side_effect=lambda w, e, items: entries.extend(items)), \
                patch.object(tree, "identify_row", return_value=row):
            show(SimpleNamespace(y=0, x_root=0, y_root=0))
        return dict(entries)

    def explorer(self, command):
        with patch.object(keyboard.subprocess, "Popen") as popen:
            command()
        return popen.call_args[0][0] if popen.called else None

    def test_a_row_is_shown_in_explorer_and_the_selection_stays(self):
        put(self.gwangju, "folder/theirs.txt", b"t")
        put(self.gwangju, "both.txt", b"g")
        put(self.seoul, "both.txt", b"s")
        app = self.open()
        mine = app.panes["서울"].tree
        entries = self.menu(mine, "both.txt", lambda event: app.show_list_menu("서울", event))
        self.assertEqual(list(entries), ["탐색기에서 보기", "경로 복사"])
        self.assertEqual(self.explorer(entries["탐색기에서 보기"]), f'explorer /select,"{self.seoul / "both.txt"}"')
        theirs = app.panes["광주"].tree
        entries = self.menu(theirs, "folder", lambda event: app.show_list_menu("광주", event))
        self.assertEqual(list(entries), ["이 PC의 같은 위치 보기", "경로 복사"])
        # 이 PC에 없는 폴더는 가장 가까운 상위 폴더를 연다. 상대의 파일을 만들거나 실행하지 않는다.
        self.assertEqual(self.explorer(entries["이 PC의 같은 위치 보기"]), f'explorer "{self.seoul}"')
        entries["경로 복사"]()
        self.assertTrue(self.root.clipboard_get().endswith("folder"))
        self.assertEqual(theirs.selection(), ())
        self.assertFalse((self.seoul / "folder").exists())

    def test_sync_rows_point_at_the_files_on_the_work_drive(self):
        put(self.gw_drive, "demo/shots/020/0110/anm/a.ma", b"a")
        put(self.se_drive, "demo/shots/020/0110/anm/a.ma", b"a")
        app = self.open()
        app.mode_var.set("shot"); app.change_mode(); self.settle()
        view = app.seq
        for step, value in (("project", "demo"), ("episode", "020")):
            view.pages[step][1].selection_set(value)
            view.pick(step)
            self.settle()
        entries = self.menu(view.items, "0110/anm/a.ma", lambda event: view.show_menu("items", event))
        path = self.se_drive / "demo" / "shots" / "020" / "0110" / "anm" / "a.ma"
        self.assertEqual(self.explorer(entries["이 PC의 같은 위치 보기"]), f'explorer /select,"{path}"')

    def test_the_log_bar_does_not_ask_to_pause_while_a_transfer_runs(self):
        app = self.open()
        app.set_busy(True)
        app.job, app.pausable = Mock(), True
        try:
            with patch.object(app, "ask_work") as asked:
                for widget in (app.feedback.bar_toggle, app.feedback.bar_open):
                    app.on_busy_click(SimpleNamespace(widget=widget))
                self.root.update()
                time.sleep(0.05)
                self.root.update()
                asked.assert_not_called()
        finally:
            app.job = None
            app.set_busy(False)


class ShotScenarios(Window):
    """Animation data: whole lay and anm folders of the chosen cuts."""
    BASE = "demo/shots/020"
    ANM = "0110/anm/pub/maya/0110_anm.ma"
    LAY = "0110/lay/work/layout.mb"

    def shot(self, root, path, data=b"x", when=MID):
        return put(root, f"{self.BASE}/{path}", data, when)

    def build(self):
        self.shot(self.gw_drive, self.ANM, b"anim scene")
        self.shot(self.gw_drive, self.LAY, b"layout")
        self.shot(self.gw_drive, "0110/anm/note.txt", b"note")
        self.shot(self.gw_drive, "0110/anm/_old/v0.ma", b"past")
        self.shot(self.gw_drive, "0110/lgt/pub/nuke/png/f.1001.png", b"render")
        self.shot(self.gw_drive, "0110/comp/c.nk", b"comp")
        self.shot(self.gw_drive, "0120/lay/a.ma", b"cut two")
        self.shot(self.se_drive, "0110/lay/mine_only.ma", b"only seoul")

    def open_shots(self):
        app = self.open()
        app.mode_var.set("shot"); app.change_mode(); self.settle()
        view = app.seq
        for step, value in (("project", "demo"), ("episode", "020")):
            view.pages[step][1].selection_set(value)
            view.pick(step)
            self.settle()
        return view

    def take(self, view, *names):
        view.items.selection_set(*names)
        self.root.update()
        self.app.start_sequence()
        self.settle()
        return self.statuses()

    def received(self):
        return {name[len(self.BASE) + 1:] for name in snapshot(self.se_drive)}

    def test_a_cut_takes_everything_below_lay_and_anm_and_nothing_else(self):
        self.build()
        before = snapshot(self.gw_drive)
        view = self.open_shots()
        self.assertEqual([info.name for info in view.infos], ["0110", "0120"])
        statuses = self.take(view, "0110")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        self.assertEqual(self.received(), {self.ANM, self.LAY, "0110/anm/note.txt", "0110/lay/mine_only.ma"})
        self.assertEqual(snapshot(self.gw_drive), before)
        self.assertEqual(next(info for info in view.infos if info.name == "0110").status, "same")

    def test_the_folder_choice_limits_what_is_taken(self):
        self.build()
        view = self.open_shots()
        view.option.set("lay"); view.change_option(); self.settle()
        self.take(view, "0110", "0120")
        self.assertEqual(self.received(), {self.LAY, "0110/lay/mine_only.ma", "0120/lay/a.ma"})
        view.option.set("anm"); view.change_option(); self.settle()
        self.take(view, "0110")
        self.assertIn(self.ANM, self.received())

    def test_single_file_rows_take_only_those_files(self):
        self.build()
        view = self.open_shots()
        view.items.item("0110", open=True)
        view.items.focus("0110"); view.open_cut()
        self.take(view, "0110/anm/note.txt")
        self.assertEqual(self.received(), {"0110/anm/note.txt", "0110/lay/mine_only.ma"})

    def test_the_list_and_the_plan_continue_over_pages_across_both_folders(self):
        self.build()
        for number in range(7):
            self.shot(self.gw_drive, f"0110/anm/seq/{number}.ma", b"a")
            self.shot(self.gw_drive, f"0110/lay/seq/{number}.ma", b"l")
        with patch.object(sequence, "MANIFEST_PAGE", 3):
            view = self.open_shots()
            statuses = self.take(view, "0110", "0120")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        self.assertEqual(len(statuses), 18)

    def test_an_other_office_on_an_earlier_version_is_told_apart_from_a_sequence(self):
        self.build()

        def earlier(root, request):
            return sequence.drive_manifest(root, {key: value for key, value in request.items() if key != "range"})

        with patch.object(relay, "drive_manifest", earlier):
            app = self.open()
            app.mode_var.set("shot"); app.change_mode(); self.settle()
            view = app.seq
            for step, value in (("project", "demo"), ("episode", "020")):
                view.pages[step][1].selection_set(value)
                view.pick(step)
                self.settle()
        self.assertEqual(view.step, "episode")
        self.assertIn("지원하지 않습니다", view.summary.cget("text"))

    def test_only_lay_and_anm_below_a_cut_are_open(self):
        for path in ("demo/shots/020/0110/anm/a.ma", "demo/shots/020/0110/lay/x/y/z.cache"):
            self.assertTrue(sequence.allowed_file(path.split("/")), path)
        for path in ("demo/shots/020/0110/anm", "demo/shots/020/0110/comp/c.nk", "demo/shots/020/anm/a.ma",
                     "demo/shots/020/0110/lgt/work/a.ma", "demo/shots/020/0110/anm/../comp/c.nk",
                     "demo/editorial/020/0110/anm/a.ma"):
            self.assertFalse(sequence.allowed_file(path.split("/")), path)


class AssetScenarios(Window):
    BASE = "demo/assets/chr"
    RIG = "hero/rig/pub/maya/hero_rig_engine_v000.ma"

    def asset(self, root, path, data=b"x", when=MID):
        return put(root, f"{self.BASE}/{path}", data, when)

    def build(self):
        self.asset(self.gw_drive, self.RIG, b"rig")
        self.asset(self.gw_drive, "hero/rig/pub/maya/hero_rig_engine_v001.ma", b"other version")
        self.asset(self.gw_drive, "hero/rig/pub/maya/hero_rig_engine_v000.ma.bak", b"backup")
        self.asset(self.gw_drive, "hero/rig/work/hero_work.ma", b"work")
        self.asset(self.gw_drive, "hero/mod/hero.ma", b"model")
        self.asset(self.gw_drive, "hero/sur/work/look.ma", b"look")
        self.asset(self.gw_drive, "hero/sur/pub/tex/high.tx", b"high")
        self.asset(self.gw_drive, "hero/sur/pub/tex/proxy/body.jpg", b"body")
        self.asset(self.gw_drive, "hero/sur/pub/tex/proxy/face/eye.jpg", b"eyes")
        self.asset(self.gw_drive, "hero/sur/pub/_image/skin.png", b"skin")
        self.asset(self.gw_drive, "hero/sur/pub/_image/eye/eye.png", b"eye")
        self.asset(self.gw_drive, "villain/sur/pub/_image/cape.png", b"cape")
        self.asset(self.se_drive, "hero/sur/pub/tex/proxy/mine_only.txt", b"only seoul")
        self.asset(self.se_drive, "hero/sur/pub/_image/mine_only.png", b"only seoul")

    def open_assets(self):
        app = self.open()
        app.mode_var.set("asset"); app.change_mode(); self.settle()
        view = app.seq
        for step, value in (("project", "demo"), ("episode", "chr")):
            view.pages[step][1].selection_set(value)
            view.pick(step)
            self.settle()
        return view

    def take(self, view, *names):
        view.items.selection_set(*names)
        self.root.update()
        self.app.start_sequence()
        self.settle()
        return self.statuses()

    def received(self):
        return {name[len(self.BASE) + 1:] for name in snapshot(self.se_drive)}

    def test_anim_takes_the_rig_engine_file_and_the_proxy_textures_and_nothing_else(self):
        self.build()
        before = snapshot(self.gw_drive)
        view = self.open_assets()
        statuses = self.take(view, "hero")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        mine = {"hero/sur/pub/tex/proxy/mine_only.txt", "hero/sur/pub/_image/mine_only.png"}
        self.assertEqual(self.received(), {self.RIG, "hero/sur/pub/tex/proxy/body.jpg",
                                           "hero/sur/pub/tex/proxy/face/eye.jpg", *mine})
        self.assertEqual(snapshot(self.gw_drive), before)
        self.assertEqual(next(info for info in view.infos if info.name == "hero").status, "same")

    def test_image_takes_only_the_image_folder_and_skips_what_is_already_here(self):
        self.build()
        view = self.open_assets()
        view.option.set("image"); view.change_option(); self.settle()
        self.take(view, "hero", "villain")
        self.assertEqual(self.received(), {"hero/sur/pub/_image/skin.png", "hero/sur/pub/_image/eye/eye.png",
                                           "villain/sur/pub/_image/cape.png", "hero/sur/pub/_image/mine_only.png",
                                           "hero/sur/pub/tex/proxy/mine_only.txt"})
        self.assertEqual({info.status for info in view.infos}, {"same"})
        self.calls.clear()
        view.option.set("anim"); view.change_option(); self.settle()
        self.assertEqual(self.calls, [])  # 이미 읽은 방식으로 돌아갈 때는 NAS에 묻지 않는다
        hero = next(info for info in view.infos if info.name == "hero")
        self.assertEqual((hero.new, hero.changed), (3, 0))  # rig와 proxy 두 개
        self.assertEqual(view.items.set("villain", "compare"), "가져올 파일 없음")

    def test_opening_a_category_compares_every_asset_across_pages(self):
        self.build()
        self.asset(self.gw_drive, "_trash/sur/old.ma", b"old")
        with patch.object(sequence, "MANIFEST_PAGE", 1), patch.object(sync, "ASSET_CHUNK", 1):
            view = self.open_assets()
        self.assertEqual({info.name: info.source_count for info in view.infos}, {"hero": 3, "villain": 0})
        self.assertEqual(list(view.items.get_children()), ["hero", "villain"])
        self.assertEqual([button.cget("text") for button in view.option_buttons], ["애니용", "이미지"])

    def test_a_stopped_comparison_leaves_the_rest_unchecked_and_they_can_be_compared_later(self):
        self.build()
        original = sync.fetch_manifest

        def stop_after_one(*args, **kwargs):
            self.app.deep_stop.set()
            return original(*args, **kwargs)

        with patch.object(sync, "ASSET_CHUNK", 1), patch.object(sync, "fetch_manifest", stop_after_one):
            view = self.open_assets()
        self.assertIn("확인하지 않음", view.items.set("villain", "compare"))
        view.items.selection_set("villain")
        view.compare_selected()
        self.settle()
        self.assertEqual(view.items.set("villain", "compare"), "가져올 파일 없음")

    def test_assets_with_nothing_to_take_are_quiet_and_hidden_by_the_difference_filter(self):
        self.build()
        (self.gw_drive / self.BASE / "empty/sur").mkdir(parents=True)
        view = self.open_assets()
        self.assertEqual(view.items.set("empty", "compare"), "가져올 파일 없음")
        self.assertEqual((view.items.set("empty", "src_size"), view.items.set("empty", "size")), ("—", ""))
        self.assertEqual(view.items.item("empty", "tags")[0], "muted")
        view.only_diff.set(True); view.draw_items()
        self.assertEqual(list(view.items.get_children()), ["hero"])

    def test_the_confirmation_names_the_chosen_asset_not_only_its_category(self):
        self.build()
        self.asset(self.gw_drive, "villain/sur/pub/tex/proxy/cape.jpg", b"cape")
        view = self.open_assets()
        messages = []
        with patch.object(local, "BatchConfirmDialog",
                          side_effect=lambda parent, message, counts, **options: messages.append(message) or Mock(result=False)):
            self.take(view, "hero")
            self.take(view, "hero", "villain")
        self.assertIn("demo\\assets\\chr\\hero\n", messages[0])
        self.assertIn("가져올 범위  애니용", messages[0])
        self.assertIn("선택 2개  hero, villain", messages[1])

    def test_the_quick_comparison_reads_the_same_files_as_the_transfer_plan(self):
        self.build()
        for name in ("sur/pub/tex/proxy/b/two.tx", "sur/pub/tex/proxy/b/Thumbs.db", "sur/pub/tex/proxy/a.tx",
                     "sur/pub/tex/proxy/c/d/e.tx", "sur/pub/_image/z/last.png"):
            self.asset(self.gw_drive, f"hero/{name}", name.encode())
        outside = self.work / "outside"
        put(outside, "secret.txt", b"secret")
        _winapi.CreateJunction(str(outside), str(self.gw_drive / self.BASE / "hero/sur/pub/tex/proxy/link"))
        base = ("demo", "assets", "chr")
        read = lambda **options: [(path, state["size"], state["modified_ns"])
                                  for path, state in sequence.asset_walk(self.gw_drive, base, "hero", **options)]
        full = read()
        self.assertEqual(read(quick=True), full)
        self.assertFalse([path for path, _, _ in full if "secret" in path])
        for position, (path, _, _) in enumerate(full):  # 어느 파일에서 끊겨도 그 다음부터 이어 읽는다
            rest = tuple(path.split("/")[len(base) + 1:])
            self.assertEqual(read(resume=rest, quick=True), full[position + 1:], rest)

    def test_choosing_files_below_an_asset_takes_only_those_files(self):
        self.build()
        view = self.open_assets()
        view.fill_frames("hero")
        view.items.item("hero", open=True)
        view.items.selection_set("hero/sur/pub/tex/proxy/body.jpg")
        self.root.update()
        self.assertEqual(self.app.transfer_button.cget("text"), "광주에서 파일 1개 가져오기")
        messages = []
        with patch.object(local, "BatchConfirmDialog",
                          side_effect=lambda parent, message, counts, **options: messages.append(message) or Mock(result=True)):
            self.take(view, "hero/sur/pub/tex/proxy/body.jpg")
        self.assertIn("고른 파일 1개만  body.jpg", messages[0])
        self.assertEqual(self.received(), {"hero/sur/pub/tex/proxy/body.jpg", "hero/sur/pub/tex/proxy/mine_only.txt",
                                           "hero/sur/pub/_image/mine_only.png"})
        self.assertEqual(view.items.selection(), ("hero/sur/pub/tex/proxy/body.jpg",))  # 선택이 어셋 전체로 바뀌지 않는다
        view.sort_by("size")
        self.assertEqual(view.items.selection(), ("hero/sur/pub/tex/proxy/body.jpg",))
        view.items.selection_set("hero/sur/pub/tex/proxy/mine_only.txt")  # 내 쪽에만 있는 파일은 가져올 것이 없다
        self.root.update()
        self.assertEqual(str(self.app.transfer_button.cget("state")), "disabled")

    def test_old_folders_are_neither_listed_nor_taken(self):
        self.build()
        for name in ("hero/sur/pub/tex/proxy/_old/past.png", "hero/sur/pub/tex/proxy/_OLD2/_OLD/b.ma", "_old/sur/x.ma"):
            self.asset(self.gw_drive, name, b"old")
        view = self.open_assets()
        self.assertEqual(list(view.items.get_children()), ["hero", "villain"])
        self.assertFalse([frame.name for info in view.infos for frame in info.frames if "_old" in frame.name.lower()])
        self.take(view, "hero")
        self.assertFalse([name for name in self.received() if "_old" in name.lower()])
        # 보기를 켜면 줄로 보이지만 통째로 가져올 때는 여전히 빠지고, 직접 고르면 받는다.
        view.show_old.set(True); view.toggle_old(); self.settle()
        view.fill_frames("hero")
        shown = [item for item in view.items.get_children("hero") if "_old" in item.lower()]
        self.assertEqual(sorted(shown), ["hero/sur/pub/tex/proxy/_OLD2/_OLD/b.ma",
                                         "hero/sur/pub/tex/proxy/_old/past.png"])
        self.assertEqual({view.items.item(item, "tags")[0] for item in shown}, {"muted"})
        self.assertEqual(next(info for info in view.infos if info.name == "hero").status, "same")
        view.items.item("hero", open=True)
        self.take(view, "hero")
        self.assertFalse([name for name in self.received() if "_old" in name.lower()])
        self.take(view, "hero/sur/pub/tex/proxy/_old/past.png")
        self.assertIn("hero/sur/pub/tex/proxy/_old/past.png", self.received())
        view.show_old.set(False); view.toggle_old(); self.settle()
        self.assertFalse([frame.name for info in view.infos for frame in info.frames if "_old" in frame.name.lower()])
        entries = [("demo/assets/chr/hero/sur/_old/past.png", {}), ("demo/assets/chr/hero/sur/new.png", {})]
        self.assertEqual(sequence.without_old(entries), entries[1:])  # 상대가 예전 버전이어도 거른다

    def test_the_empty_part_of_a_list_row_shows_no_tip_and_no_error(self):
        self.build()
        view = self.open_assets()
        tip = keyboard.CellTip(view.items, lambda row, column: self.fail("열이 없는 곳은 묻지 않는다"))
        tip.cell = ("hero", "")
        tip.show(("hero", ""), 0, 0)

    def test_retry_after_a_cut_off_asset_import_takes_what_is_left(self):
        self.build()
        view = self.open_assets()
        original = self.ftp.on_payload
        self.ftp.on_payload = lambda body: body[: len(body) // 2]
        self.take(view, "hero")
        self.assertTrue(self.app.failed_items)
        self.ftp.on_payload = original
        self.app.retry_failed()
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"}, self.statuses())
        self.assertIn(self.RIG, self.received())

    def test_the_other_office_opens_nothing_outside_the_asset_rules(self):
        allowed = sequence.allowed_file
        base = ("demo", "assets", "chr", "hero")
        self.assertTrue(allowed((*base, "rig", "pub", "maya", "hero_rig_engine_v000.ma")))
        self.assertTrue(allowed((*base, "sur", "pub", "tex", "proxy", "any", "file.tx")))
        self.assertTrue(allowed((*base, "sur", "pub", "_image", "file.png")))
        for outside in ((*base, "rig", "pub", "maya", "hero_rig_engine_v001.ma"), (*base, "rig", "pub", "maya", "a.txt"),
                        (*base, "mod", "hero.ma"), (*base, "sur", "work", "a.ma"), (*base, "sur", "pub", "tex", "high.tx"),
                        (*base, "sur", "pub", "tex", "proxy", "..", "secret"), (*base, "sur", "pub", "tex", "proxy"),
                        ("demo", "assets", "other", "hero", "sur", "a.png")):
            self.assertFalse(allowed(outside), outside)
        for request in ({"action": "fetch", "folder": "/".join((*base, "mod", "hero.ma"))},
                        {"action": "fetchmany", "items": [["demo/assets/chr/hero/rig/work/a.ma"]]}):
            with self.assertRaises(sequence.PathDenied):
                sequence.check_drive_request(request)


class SequenceScenarios(Window):
    def frame(self, root, cut, name, data, when=MID, episode="020"):
        return put(root, f"demo/shots/{episode}/{cut}/lgt/pub/nuke/png/{name}", data, when)

    def build(self):
        for number in range(5):
            self.frame(self.gw_drive, "0010", f"c10.{number}.png", b"a")
            self.frame(self.se_drive, "0010", f"c10.{number}.png", b"a")               # 같음
            self.frame(self.gw_drive, "0020", f"c20.{number}.png", b"gw-new", NEW)
        for number in range(3):
            self.frame(self.se_drive, "0020", f"c20.{number}.png", b"manual-old", OLD)  # 예전에 수동으로 맞춘 파일
        self.frame(self.se_drive, "0020", "c20.extra.png", b"only seoul")
        put(self.se_drive, "demo/shots/020/0020/lgt/pub/nuke/png/Thumbs.db", b"junk")
        for number in range(4):
            self.frame(self.gw_drive, "0110", f"c110.{number}.png", b"missing")
        (self.se_drive / "demo/shots/020").mkdir(parents=True, exist_ok=True)

    def open_episode(self, kind="render", episode="020"):
        app = self.open()
        app.mode_var.set("sequence" if kind == "render" else "video")
        app.change_mode()
        self.settle()
        view = app.seq
        view.pages["project"][1].selection_set("demo")
        view.pick("project")
        self.settle()
        view.pages["episode"][1].selection_set(episode)
        view.pick("episode")
        self.settle()
        return view

    def take(self, view, *cuts, timeout=60):
        view.items.selection_set(*cuts)
        self.root.update()
        self.calls.clear()
        self.app.start_sequence()
        self.settle(timeout)
        return self.statuses()

    def test_the_table_tells_what_differs_and_ignores_system_files(self):
        self.build()
        view = self.open_episode()
        cuts = {info.name: info for info in view.infos}
        self.assertEqual(cuts["0010"].status, "same")
        self.assertEqual((cuts["0020"].new, cuts["0020"].size_diff, cuts["0020"].extra, cuts["0020"].target_count),
                         (2, 3, 1, 4))
        self.assertEqual(cuts["0110"].status, "miss")

    def test_importing_over_a_manual_sync_with_overwrite_all(self):
        self.build()
        source_before = snapshot(self.gw_drive)
        view = self.open_episode()
        statuses = self.take(view, "0020", "0110")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        png = self.se_drive / "demo/shots/020"
        self.assertEqual((png / "0020/lgt/pub/nuke/png/c20.0.png").read_bytes(), b"gw-new")
        self.assertEqual((png / "0020/lgt/pub/nuke/png/c20.extra.png").read_bytes(), b"only seoul")
        self.assertEqual((png / "0110/lgt/pub/nuke/png/c110.3.png").read_bytes(), b"missing")
        self.assertEqual(snapshot(self.gw_drive), source_before)
        self.assertEqual({info.name: info.status for info in view.infos},
                         {"0010": "same", "0020": "same", "0110": "same"})

    def test_after_an_import_the_table_updates_without_asking_the_nas_again(self):
        self.build()
        view = self.open_episode()
        self.take(view, "0110")
        self.assertEqual(sorted(self.calls), ["fetchmany", "manifest", "receiptmany"])

    def test_choosing_frames_below_a_cut_takes_only_those_frames(self):
        self.build()
        view = self.open_episode()
        view.fill_frames("0110")
        self.take(view, "0110/c110.1.png", "0110/c110.2.png")
        png = self.se_drive / "demo/shots/020/0110/lgt/pub/nuke/png"
        self.assertEqual(sorted(path.name for path in png.iterdir()), ["c110.1.png", "c110.2.png"])

    def test_same_sized_frames_dated_later_here_are_not_differences(self):
        for number in range(3):
            self.frame(self.gw_drive, "0010", f"a.{number}.png", b"same", OLD)
            self.frame(self.se_drive, "0010", f"a.{number}.png", b"same", NEW)
        self.frame(self.gw_drive, "0020", "b.0.png", b"fresh", NEW)
        view = self.open_episode()
        cut = next(info for info in view.infos if info.name == "0010")
        self.assertEqual((cut.status, cut.kept, cut.bytes_to_copy), ("same", 3, 0))
        self.assertIn("날짜만 최신) 3", view.items.set("0010", "compare"))
        view.only_diff.set(True); view.draw_items()
        self.assertEqual(list(view.items.get_children()), ["0020"])
        view.only_diff.set(False); view.draw_items()
        view.select_different()
        self.assertEqual(view.items.selection(), ("0020",))

    def test_newer_frames_here_are_kept_unless_explicitly_replaced(self):
        self.build()
        newer = self.frame(self.se_drive, "0020", "c20.4.png", b"seoul-is-newer", NEW + 10**12)
        view = self.open_episode()
        self.take(view, "0020")
        self.assertEqual(newer.read_bytes(), b"seoul-is-newer")

    def test_retry_after_a_cut_off_import_only_asks_for_what_is_left(self):
        self.build()
        view = self.open_episode()
        original = self.ftp.on_payload
        self.ftp.on_payload = lambda body: body[: len(body) // 2]
        self.take(view, "0110")
        self.assertEqual(len(self.app.failed_items), 4)
        self.assertEqual(str(self.app.failed_button.cget("state")), "normal")
        self.ftp.on_payload = original
        self.app.retry_failed()
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"}, self.statuses())

    def test_edit_videos_are_taken_one_by_one(self):
        render = "demo/editorial/mov/epi_020/04_render"
        put(self.gw_drive, f"{render}/a.mov", b"A" * 100)
        put(self.gw_drive, f"{render}/b.mp4", b"B" * 50)
        view = self.open_episode("edit", "epi_020")
        statuses = self.take(view, "b.mp4")
        self.assertEqual(list(statuses.values()), ["성공"])
        self.assertEqual((self.se_drive / render / "b.mp4").read_bytes(), b"B" * 50)
        self.assertFalse((self.se_drive / render / "a.mov").exists())

    def test_every_folder_under_mov_is_offered_with_only_the_videos_directly_in_it(self):
        mov = "demo/editorial/mov"
        put(self.gw_drive, f"{mov}/_S01/top.mov", b"T" * 10)
        put(self.gw_drive, f"{mov}/_S01/second.mp4", b"S" * 12)
        put(self.gw_drive, f"{mov}/_S01/_bk/past.mp4", b"P" * 20)
        put(self.gw_drive, f"{mov}/_S01/sub/deep.mp4", b"D" * 20)
        put(self.gw_drive, f"{mov}/_S01/notes.txt", b"not a video")
        put(self.gw_drive, f"{mov}/epi_020/04_render/a.mov", b"A")
        put(self.gw_drive, f"{mov}/epi_020/04_render/old_takes/b.mov", b"B")
        put(self.gw_drive, f"{mov}/epi_020/work/draft.mov", b"draft")
        with patch.object(sequence, "MANIFEST_PAGE", 1):
            view = self.open_episode("edit", "_S01")
        self.assertEqual(list(view.pages["episode"][1].get_children()), ["_S01", "epi_020"])
        self.assertEqual(sorted(view.items.get_children()), ["second.mp4", "top.mov"])
        statuses = self.take(view, "top.mov", "second.mp4")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        self.assertEqual(set(snapshot(self.se_drive)), {f"{mov}/_S01/top.mov", f"{mov}/_S01/second.mp4"})
        self.assertEqual({row[2] for row in view.videos}, {"same"})
        view.go("episode")
        view.pages["episode"][1].selection_set("epi_020")
        view.pick("episode")
        self.settle()
        self.assertEqual(list(view.items.get_children()), ["a.mov"])
        for outside in (("demo", "editorial", "mov", "_S01", "sub", "deep.mp4"),
                        ("demo", "editorial", "mov", "epi_020", "work", "draft.mov"),
                        ("demo", "editorial", "mov", "_S01", "notes.txt"),
                        ("demo", "editorial", "mov", "loose.mov")):
            self.assertFalse(sequence.allowed_file(outside), outside)

    def test_the_old_folder_of_mov_is_listed_only_when_asked(self):
        put(self.gw_drive, "demo/editorial/mov/_old/past.mov", b"P")
        put(self.gw_drive, "demo/editorial/mov/epi_020/04_render/a.mov", b"A")
        view = self.open_episode("edit", "epi_020")
        self.assertEqual(list(view.pages["episode"][1].get_children()), ["epi_020"])
        view.go("episode")
        view.show_old.set(True); view.toggle_old(); self.settle()
        self.assertEqual(list(view.pages["episode"][1].get_children()), ["_old", "epi_020"])
        view.pages["episode"][1].selection_set("_old")
        view.pick("episode")
        self.settle()
        self.assertEqual(list(view.items.get_children()), ["past.mov"])

    def test_the_video_tab_shows_both_files_and_each_tab_keeps_its_own_place(self):
        render = "demo/editorial/mov/epi_020/04_render"
        put(self.gw_drive, f"{render}/a.mov", b"A" * 100, NEW)
        put(self.se_drive, f"{render}/a.mov", b"a" * 40, OLD)
        put(self.gw_drive, f"{render}/b.mp4", b"B" * 50)
        self.build()
        view = self.open_episode("edit", "epi_020")
        self.assertEqual([button.cget("text") for button in self.app.mode_buttons],
                         ["일반", "시퀀스", "영상", "어셋", "애니데이터"])
        theirs_time, theirs_size, mine_time, mine_size, compare, size = view.items.item("a.mov", "values")
        self.assertRegex(theirs_time, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertRegex(mine_time, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual((theirs_size, mine_size), ("100 B", "40 B"))
        self.assertTrue(compare.startswith(f"▲ {view.site.office} 최신"), compare)
        self.assertEqual((view.items.set("b.mp4", "dst_time"), view.items.set("b.mp4", "dst_size")), ("—", "—"))
        self.assertEqual(view.items.heading("src_size", "text"), f"{view.site.office} 크기")
        self.assertEqual(view.items.heading("dst_time", "text"), f"{view.site.my_office} 수정일")
        view.sort_by("size")
        self.assertEqual(list(view.items.get_children()), ["b.mp4", "a.mov"])
        view.sort_by("size")
        self.assertEqual(list(view.items.get_children()), ["a.mov", "b.mp4"])

        self.app.mode_var.set("sequence"); self.app.change_mode(); self.settle()
        sequence = self.app.seq
        self.assertIsNot(sequence, view)
        self.assertEqual((sequence.kind, sequence.step), ("render", "project"))
        self.assertFalse(view.frame.winfo_manager())
        self.app.mode_var.set("video"); self.app.change_mode(); self.settle()
        self.assertEqual((self.app.seq, view.step, view.episode), (view, "items", "epi_020"))

    def test_refresh_reads_the_list_on_screen_again_only_when_asked(self):
        self.build()
        view = self.open_episode()
        view.items.selection_set("0020")
        self.frame(self.gw_drive, "0200", "new.png", b"new cut")
        put(self.gw_drive, "demo/shots/030/0010/lgt/pub/nuke/png/a.png", b"new episode")
        (self.gw_drive / "newshow" / "shots").mkdir(parents=True)
        self.calls.clear()
        self.root.update()
        self.assertEqual(self.calls, [])
        self.assertNotIn("0200", view.items.get_children())

        view.reload()
        self.settle()
        self.assertIn("0200", view.items.get_children())
        self.assertEqual(view.items.selection(), ("0020",))

        view.go("episode")
        view.reload()
        self.settle()
        self.assertIn("030", view.pages["episode"][1].get_children())

        view.go("project")
        self.app.refresh_shortcut()  # F5
        self.settle()
        self.assertIn("newshow", view.pages["project"][1].get_children())

    def test_show_only_different_hides_the_same_cuts_frames_and_videos(self):
        self.build()
        render = "demo/editorial/mov/epi_020/04_render"
        for name, mine in (("same.mp4", MID), ("newer.mp4", OLD)):
            put(self.gw_drive, f"{render}/{name}", b"v", MID)
            put(self.se_drive, f"{render}/{name}", b"v", mine)
        put(self.gw_drive, f"{render}/missing.mp4", b"v", MID)
        view = self.open_episode()
        view.items.item("0020", open=True)
        view.fill_frames("0020")
        frames = len(view.items.get_children("0020"))
        view.only_diff.set(True)
        view.draw_items()
        self.assertEqual(list(view.items.get_children()), ["0020", "0110"])
        shown = view.items.get_children("0020")
        self.assertLessEqual(len(shown), frames)
        self.assertNotIn("같음", [view.items.set(row, "compare") for row in shown])

        self.app.mode_var.set("video"); self.app.change_mode(); self.settle()
        videos = self.app.seq
        videos.pages["project"][1].selection_set("demo"); videos.pick("project"); self.settle()
        videos.pages["episode"][1].selection_set("epi_020"); videos.pick("episode"); self.settle()
        self.assertEqual(set(videos.items.get_children()), {"same.mp4", "newer.mp4", "missing.mp4"})
        videos.only_diff.set(True)
        videos.draw_items()
        self.assertEqual(set(videos.items.get_children()), {"newer.mp4", "missing.mp4"})

    def test_a_large_cut_travels_in_pages_and_bundles(self):
        for number in range(2100):
            self.frame(self.gw_drive, "0300", f"f.{number:05d}.png", b"z")
        (self.se_drive / "demo/shots/020").mkdir(parents=True)
        view = self.open_episode()
        self.assertEqual(view.infos[0].source_count, 2100)
        statuses = self.take(view, "0300", timeout=400)
        self.assertEqual(len(statuses), 2100)
        self.assertEqual(set(statuses.values()), {"성공"})
        self.assertLessEqual(self.calls.count("fetchmany"), 11)
        self.assertEqual(self.calls.count("fetch"), 0)

class ControlScenarios(SequenceScenarios):
    """Pause, stop, clicks during work, and moving between the two modes."""

    def many(self, count=30):
        for number in range(count):
            put(self.gwangju, f"f/{number:02d}.txt", b"q" * (number + 1))

    def start_general(self, *names):
        self.source_tree().selection_set(*names)
        self.root.update()
        self.app.start()

    def pump(self, condition, timeout=30):
        end = time.monotonic() + timeout
        while not condition():
            self.root.update()
            time.sleep(0.01)
            self.assertLess(time.monotonic(), end, "condition not reached")

    def slow_bundles(self):
        def slow(body):
            time.sleep(0.4)
            return body

        self.ftp.on_payload = slow
        patcher = patch("filetransfer.remote_copy.MAX_BUNDLE_ITEMS", 5)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pause_holds_between_bundles_and_resume_finishes(self):
        self.many()
        self.slow_bundles()
        app = self.open()
        self.start_general("f")
        self.pump(lambda: len(snapshot(self.seoul)) >= 5)
        app.toggle_pause()
        count = None
        for _ in range(150):
            self.root.update()
            time.sleep(0.01)
        count = len(snapshot(self.seoul))
        for _ in range(100):
            self.root.update()
            time.sleep(0.01)
        self.assertEqual(len(snapshot(self.seoul)), count)
        self.assertLess(count, 30)
        self.assertIsNotNone(app.running)
        app.toggle_pause()
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"})

    def test_close_during_a_copy_asks_then_stops_safely_and_closes(self):
        self.many()
        self.slow_bundles()
        app = self.open()
        closed = []
        with patch.object(app.root, "destroy", side_effect=lambda: closed.append(True)),                 patch.object(local, "WorkDialog", return_value=Mock(result="stop")) as dialog:
            self.start_general("f")
            self.pump(lambda: len(snapshot(self.seoul)) >= 5)
            app.close()
            self.pump(lambda: closed)
        dialog.assert_called_once()
        files = snapshot(self.seoul)
        self.assertLess(len(files), 30)
        self.assertFalse([name for name in files if name.endswith(".tmp")])
        statuses = self.statuses()
        self.assertEqual(len(statuses), 30)
        self.assertEqual(list(statuses.values()).count("성공"), len(files))

    def test_clicks_during_a_copy_ask_nothing_because_the_window_stays_usable(self):
        self.many()
        self.slow_bundles()
        app = self.open()
        with patch.object(local, "WorkDialog") as dialog:
            self.start_general("f")
            self.pump(lambda: len(snapshot(self.seoul)) >= 5)
            for widget in (app.refresh_button, app.hide_same_button, app.transfer_button, app.mode_buttons[1]):
                app.on_busy_click(SimpleNamespace(widget=widget))
                for _ in range(3):
                    self.root.update()
                    time.sleep(0.01)
            dialog.assert_not_called()
            self.assertEqual(self.refusals(), [])
            self.settle()

    def refusals(self):
        return [text for text in self.hints() if "할 수 없습니다" in text]

    def test_moving_is_blocked_while_checking_but_not_while_copying(self):
        self.many()
        put(self.gwangju, "other/x.txt", b"x")
        self.slow_bundles()
        app = self.open()
        self.start_general("f")
        app.toggle_pause()                                  # 확인(분석) 중에 멈춰 둔다
        self.assertIsNotNone(app.job)
        tree = self.source_tree()
        tree.focus("other")
        attempts = (
            lambda: app.open_folder(app.source_site),                      # 폴더 더블클릭·Enter
            app.transfer_shortcut,                                         # Ctrl+Enter
            app.refresh_shortcut,                                          # F5
            lambda: app.on_busy_click(SimpleNamespace(widget=app.mode_buttons[1])),
        )
        for number, attempt in enumerate(attempts, start=1):
            attempt()
            for _ in range(5):
                self.root.update()
                time.sleep(0.01)
            self.assertEqual(len(self.refusals()), number, number)
        self.assertEqual(app.relative, Path())
        with patch.object(local, "WorkDialog") as dialog:    # 꺼진 단추도 같은 안내 하나, 일시 정지를 묻지 않는다
            app.on_busy_click(SimpleNamespace(widget=app.refresh_button))
            app.on_busy_click(SimpleNamespace(widget=app.pause_button))
            for _ in range(5):
                self.root.update()
                time.sleep(0.01)
            dialog.assert_not_called()
        self.assertEqual(len(self.refusals()), len(attempts) + 1)
        attempts += (None,)
        app.toggle_pause()
        self.pump(lambda: app.running is not None and len(snapshot(self.seoul)) >= 1)
        self.source_tree().focus("other")
        app.open_folder(app.source_site)
        self.assertEqual(app.relative, Path("other"))
        app.go_to(Path())
        self.assertEqual(app.relative, Path())
        self.assertEqual(len(self.refusals()), len(attempts))
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"})

    def test_sync_tab_can_be_browsed_during_an_import(self):
        self.build()
        for number in range(30):
            self.frame(self.gw_drive, "0300", f"f{number:02d}.png", b"x")
        (self.gw_drive / "demo/shots/030/0010/lgt/pub/nuke/png").mkdir(parents=True)
        view = self.open_episode()
        self.slow_bundles()
        view.items.selection_set("0300")
        self.root.update()
        self.app.start_sequence()
        self.pump(lambda: self.app.running is not None)
        view.go("project")
        self.assertEqual(view.step, "project")
        self.assertEqual(self.refusals(), [])
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"})

    def test_the_main_window_does_not_close_under_a_confirm_window(self):
        self.many(5)
        app = self.open()
        destroyed = []

        def confirm(parent, message, counts, **options):
            holder = local.tk.Toplevel(app.root)
            holder.grab_set()
            with patch.object(app.root, "destroy", side_effect=lambda: destroyed.append(True)):
                app.close()
            holder.grab_release()
            holder.destroy()
            return Mock(result=False)

        with patch.object(local, "BatchConfirmDialog", side_effect=confirm):
            self.start_general("f")
            self.settle()
        self.assertEqual(destroyed, [])

    def test_each_transfer_is_its_own_log_group_and_the_log_follows_the_newest_line(self):
        for number in range(40):
            put(self.gwangju, f"first/{number:02d}.txt", b"1")
        put(self.gwangju, "second.txt", b"2")
        app = self.open()
        self.root.deiconify()
        app.toggle_dock()                      # 로그를 보려면 결과·로그를 펼쳐야 한다(평소에는 접혀 있다)
        self.transfer("first")
        self.transfer("second.txt")
        feedback = app.feedback
        names = feedback.job_choice.cget("values")
        self.assertEqual(len(names), 3)
        self.assertIn("second.txt", names[1])
        self.assertIn("first", names[2])

        def shown():
            self.root.update()
            return str(feedback.log.tk.call(feedback.log, "get", "-displaychars", "1.0", "end"))

        self.assertIn("first", shown())
        feedback.job_choice.current(1)                 # 가장 최근 전송
        feedback.choose_job()
        text = shown()
        self.assertIn("second.txt", text)
        self.assertIn("▶ 전송 시작", text)
        self.assertNotIn("first", text)
        self.assertNotIn("목록 조회", text)
        feedback.job_choice.current(0)
        feedback.choose_job()
        self.assertIn("first", shown())
        self.assertAlmostEqual(feedback.log.yview()[1], 1.0, places=2)
        feedback.log.yview_moveto(0)                   # 사용자가 위로 올려 읽는 중
        feedback.note_position()
        feedback.add_logs([("10:00:00", "new line", "")], grouped=False)
        self.assertEqual(feedback.log.yview()[0], 0.0)
        feedback.log.yview_moveto(1)                   # 맨 아래로 돌아오면 다시 따라간다
        feedback.note_position()
        feedback.add_logs([("10:00:01", f"line {n}", "") for n in range(30)], grouped=False)
        self.root.update()
        self.assertAlmostEqual(feedback.log.yview()[1], 1.0, places=2)

        # 긴 줄이 있는 상태에서 창 크기를 바꿔도 화면이 반복 갱신에 빠지지 않는다
        feedback.add_logs([("10:00:02", "x" * 400, "")], grouped=False)
        for size in ("1100x700", "1500x950", "1101x701", "1280x760"):
            self.root.geometry(size)
            began = time.monotonic()
            self.root.update()
            self.assertLess(time.monotonic() - began, 5, size)

    def buttons(self):
        return tuple((str(button.cget("text")), str(button.cget("state")))
                     for button in (self.app.pause_button, self.app.stop_button))

    def test_pause_then_stop_ends_the_job_and_the_rest_can_be_retried(self):
        self.many()
        self.slow_bundles()
        app = self.open()
        self.assertEqual(self.buttons(), (("일시 정지", "disabled"), ("중단", "disabled")))
        self.start_general("f")
        self.pump(lambda: len(snapshot(self.seoul)) >= 5)
        app.toggle_pause()
        self.assertEqual(self.buttons(), (("이어서 진행", "normal"), ("중단", "normal")))
        self.answers.change = False                  # 중단 확인에서 "아니오"
        app.stop_button.invoke()
        self.assertTrue(app.active_control.paused.is_set())
        self.assertFalse(app.active_control.stopped.is_set())
        self.answers.change = True
        app.stop_button.invoke()
        self.assertEqual(self.buttons(), (("일시 정지", "disabled"), ("중단", "disabled")))
        app.toggle_pause()                            # 중단 중에는 다시 일시 정지가 되지 않는다
        self.assertFalse(app.active_control.paused.is_set())
        self.settle()
        self.assertEqual(self.buttons(), (("일시 정지", "disabled"), ("중단", "disabled")))
        self.assertIsNone(app.job)
        statuses = list(self.statuses().values())
        done = len(snapshot(self.seoul))
        self.assertEqual((len(statuses), statuses.count("성공"), statuses.count("보류")), (30, done, 30 - done))
        self.assertLess(done, 30)
        app.retry_failed()
        self.settle()
        self.assertEqual(len(snapshot(self.seoul)), 30)

    def test_pausing_and_resuming_many_times_runs_the_job_only_once(self):
        self.many()
        self.slow_bundles()
        app = self.open()
        self.calls.clear()
        self.start_general("f")
        app.toggle_pause()                            # 분석 중 일시 정지
        for _ in range(60):
            self.root.update()
            time.sleep(0.01)
        self.assertEqual([entry for entry in self.asked if entry[0] == "plan"], [])  # 멈춘 동안 다음 창이 뜨지 않는다
        for _ in range(7):
            app.toggle_pause()
            self.root.update()
        self.assertFalse(app.control.paused.is_set())
        self.pump(lambda: len(snapshot(self.seoul)) >= 5)
        for _ in range(10):
            app.toggle_pause()
            for _ in range(3):
                self.root.update()
                time.sleep(0.01)
        self.settle()
        self.assertEqual(len([entry for entry in self.asked if entry[0] == "plan"]), 1)
        self.assertEqual((self.calls.count("manifest"), self.calls.count("fetchmany")), (1, 6))
        self.assertEqual(set(self.statuses().values()), {"성공"})
        self.assertEqual(len(self.statuses()), 30)

    def test_a_long_file_keeps_saying_what_is_happening(self):
        put(self.gwangju, "movie.mp4", b"m" * (3 * 1024 * 1024))
        original = self.ftp.retrbinary
        seen = []

        def note():
            self.root.update_idletasks()
            seen.append(str(self.app.status.cget("text")))

        def in_slow_blocks(command, callback, **options):  # 1 MiB씩 천천히 도착한다
            def split(data):
                for start in range(0, len(data), 1 << 20):
                    time.sleep(0.5)
                    callback(data[start:start + (1 << 20)])
                time.sleep(0.5)

            return original(command, split, **options)

        with patch.object(remote_copy, "SMALL_FILE_BYTES", 10), patch.object(self.ftp, "retrbinary", in_slow_blocks):
            app = self.open()
            self.start_general("movie.mp4")
            app.work_started("전송")  # 파일 하나 전송에서도 대기 표시를 확인할 수 있게
            end, paused = time.monotonic() + 30, False
            while app.job is not None or app.running is not None:
                self.root.update()
                seen.append(str(app.status.cget("text")))
                if not paused and "받는 중" in seen[-1]:
                    paused = True
                    app.toggle_pause()
                time.sleep(0.05)
                self.assertLess(time.monotonic(), end)
        self.assertTrue(any("받는 중 · " in text and "/ 3.0 MB" in text and "movie.mp4" in text for text in seen), seen)
        self.assertTrue(any("일시 정지 대기(지금 것까지 마침)" in text for text in seen), seen)
        self.assertGreater(len({text for text in seen if "movie.mp4" in text}), 3)   # 계속 바뀐다

    def test_close_with_keep_going_does_not_close(self):
        self.many(10)
        self.slow_bundles()
        app = self.open()
        with patch.object(local, "WorkDialog", return_value=Mock(result=None)):
            self.start_general("f")
            app.close()
            self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"})
        self.assertTrue(app.root.winfo_exists())

    def test_after_a_sequence_import_a_general_transfer_still_goes_to_the_work_folder(self):
        self.build()
        put(self.gwangju, "docs/a.txt", b"general-a")
        put(self.gwangju, "docs/b.txt", b"general-b")
        (self.seoul / "docs").mkdir()
        view = self.open_episode()
        self.take(view, "0110")
        drive_before = snapshot(self.se_drive)
        self.app.mode_var.set("normal")
        self.app.change_mode()
        self.settle()
        self.enter("docs")
        statuses = self.transfer("a.txt", "b.txt")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        self.assertEqual((self.seoul / "docs/a.txt").read_bytes(), b"general-a")
        self.assertEqual(snapshot(self.se_drive), drive_before)
        statuses = self.transfer("a.txt")
        self.assertEqual(snapshot(self.se_drive), drive_before)

    def test_nothing_is_written_when_the_receiving_path_is_not_the_folder_on_screen(self):
        put(self.gwangju, "a.txt", b"a")
        put(self.gwangju, "b.txt", b"b")
        app = self.open()
        stray = self.work / "stray"
        stray.mkdir()
        app.target = stray                                  # 어떤 실수로 받는 경로가 바뀌었다고 가정
        for names in (("a.txt", "b.txt"), ("a.txt",)):
            with self.subTest(names=names):
                self.source_tree().selection_set(*names)
                self.root.update()
                with patch.object(app, "refresh", return_value=True), patch.object(app, "require_matching_target", return_value=True):
                    app.start()
                    self.settle()
                self.assertEqual(snapshot(stray), {})
                self.assertEqual(snapshot(self.seoul), {})

    def test_going_back_to_general_without_importing_and_returning_keeps_both_working(self):
        self.build()
        put(self.gwangju, "one.txt", b"1")
        view = self.open_episode()
        self.app.mode_var.set("normal"); self.app.change_mode(); self.settle()
        self.assertEqual(self.transfer("one.txt"), {"one.txt": "성공"})
        self.app.mode_var.set("sequence"); self.app.change_mode(); self.settle()
        self.assertEqual(set(self.take(view, "0110").values()), {"성공"})

    def test_expanding_or_filtering_while_a_read_is_running_is_ignored_not_broken(self):
        put(self.gwangju, "folder/x.txt", b"x")
        put(self.gwangju, "other/y.txt", b"y")
        for name in ("folder", "other"):
            (self.seoul / name).mkdir()  # 양쪽에 있는 폴더만 하위를 읽는다
        app = self.open()
        original = app.remote.tree

        def slow_tree(*args):
            time.sleep(0.6)
            return original(*args)

        outcome = []

        def meddle():
            tree = self.source_tree()
            tree.focus("folder")
            outcome.append(app.change_expansion(app.source_site, True))
            app.start()

        app.remote.tree = slow_tree
        app.only_missing.set(True)
        self.root.after(150, meddle)
        app.apply_filters()
        self.settle()
        self.assertEqual(outcome, ["break"])
        self.assertEqual(app.branch_errors, set())
        self.assertNotIn("fetch", self.calls)


for _name in [name for name in dir(SequenceScenarios) if name.startswith("test_")]:
    setattr(ControlScenarios, _name, None)


if __name__ == "__main__":
    unittest.main()
