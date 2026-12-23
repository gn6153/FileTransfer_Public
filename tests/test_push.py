"""Sending: Seoul asks Gwangju to pull what Seoul approved. Both offices run behind the fake server."""
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import tkinter as tk
from tkinter import ttk

from filetransfer import push, relay
from filetransfer.remote_copy import state_values
from filetransfer.remote_site import RemoteSite
from filetransfer.transfer import FileState, TransferControl, inspect_file
from filetransfer.ui import local, theme
from test_relay import FakeFTPS
from test_scenarios import MID, NEW, OLD, Window, put, snapshot


class TwoOffices(FakeFTPS):
    """Each office answers its own requests with its own folders and push hub."""

    def __init__(self, key, sides):
        super().__init__(None, key)
        self.sides = sides   # {office: (root, database, drive, hub)}
        self.guard = RLock()

    def rename(self, old, name):
        with self.guard:
            self.files[name] = self.files.pop(old)
            if not relay.REQUEST_NAME.fullmatch(name):
                return
            for office, (root, database, drive, hub) in self.sides.items():
                self.drive = drive
                relay.process_office_requests(self, root, self.key, office,
                                              receipt=partial(self.record_receipt, root, database), drive=drive,
                                              push=None if hub is None else hub.handle)


class Offices(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        work = Path(sandbox.name)
        self.seoul, self.gwangju = work / "seoul", work / "gwangju"
        self.se_drive, self.gw_drive = work / "se_drive", work / "gw_drive"
        for folder in (self.seoul, self.gwangju, self.se_drive, self.gw_drive):
            folder.mkdir()
        self.key = bytes(range(32))
        self.hubs = {"seoul": push.PushHub(), "gwangju": push.PushHub()}
        self.hubs["gwangju"].allow = True
        self.ftp = TwoOffices(self.key, {
            "seoul": (self.seoul, work / "se.sqlite3", self.se_drive, self.hubs["seoul"]),
            "gwangju": (self.gwangju, work / "gw.sqlite3", self.gw_drive, self.hubs["gwangju"]),
        })
        for patcher in (patch.object(relay, "connect", return_value=nullcontext(self.ftp)),
                        patch("filetransfer.remote_site.baseline_path", return_value=work / "gw-copies.sqlite3")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sender = self.site("seoul", self.seoul, self.se_drive)
        self.receiver = self.site("gwangju", self.gwangju, self.gw_drive)
        self.decide = lambda offer: True
        self.errors = []

    def site(self, office, root, drive):
        settings = SimpleNamespace(office=office, root=root, drive=drive, host="h", port=200, user="u", remote="/r")
        general = RemoteSite(settings, "", self.key, Event())
        return {None: general,
                "drive": RemoteSite(settings, "", self.key, general.cancel, area="drive", link=general.link)}

    def plan(self, names, rule="newer", area=None, base=".", only=None):
        root = self.seoul if area is None else self.se_drive
        return push.plan_send(root, area, self.sender[area].exchange, base, names, rule, only=only)

    def send(self, plan, rule="newer", area=None, base="."):
        """Send an approved plan while Gwangju's side takes the offer the way its window would."""
        hub, finished = self.hubs["gwangju"], Event()

        def gwangju():
            while not finished.is_set():
                offer = hub.pending_offer()
                if offer is None:
                    time.sleep(0.01)
                    continue
                if not self.decide(offer):
                    hub.refuse(offer, "busy")
                    continue
                control = TransferControl()
                hub.start(offer, control)
                try:
                    push.receive(hub, offer, self.receiver[None], self.receiver[offer.area], control)
                except Exception as error:
                    self.errors.append(error)

        worker = Thread(target=gwangju, daemon=True)
        worker.start()
        try:
            with patch.object(push, "STATUS_SECONDS", 0.05):
                results = push.send(self.hubs["seoul"], self.sender[None], area, base, rule, plan, TransferControl())
        finally:
            finished.set()
            worker.join(20)
        return {path.as_posix(): result for path, result in results}

    def statuses(self, results):
        return {name: result.status for name, result in results.items()}


class Sending(Offices):
    def build(self):
        put(self.seoul, "new.txt", b"new from seoul", NEW)
        put(self.seoul, "newer.txt", b"seoul is newer", NEW)
        put(self.seoul, "older.txt", b"seoul is older", OLD)
        put(self.seoul, "same.txt", b"same", MID)
        put(self.seoul, "deep/a/b.txt", b"deep", MID)
        put(self.gwangju, "newer.txt", b"gwangju old", OLD)
        put(self.gwangju, "older.txt", b"gwangju has the newer one", NEW)
        put(self.gwangju, "same.txt", b"same", MID)
        put(self.gwangju, "theirs.txt", b"only gwangju", MID)
        return ["new.txt", "newer.txt", "older.txt", "same.txt", "deep"]

    def test_new_and_newer_files_arrive_and_nothing_else_changes(self):
        names = self.build()
        before = snapshot(self.seoul)
        plan = self.plan(names)
        self.assertEqual(snapshot(self.gwangju)["newer.txt"], b"gwangju old", "planning writes nothing")
        self.assertFalse((self.gwangju / "deep").exists())
        results = self.send(plan)
        self.assertEqual(self.statuses(results), {"new.txt": "성공", "newer.txt": "성공", "older.txt": "건너뜀",
                                                  "same.txt": "건너뜀", "deep/a/b.txt": "성공"}, self.errors)
        self.assertEqual(snapshot(self.gwangju), {
            "new.txt": b"new from seoul", "newer.txt": b"seoul is newer", "older.txt": b"gwangju has the newer one",
            "same.txt": b"same", "deep/a/b.txt": b"deep", "theirs.txt": b"only gwangju"})
        self.assertEqual(snapshot(self.seoul), before)
        self.assertEqual(inspect_file(self.gwangju / "new.txt").modified_ns, NEW)
        self.assertEqual(self.hubs["seoul"].outbox, {})

    def test_program_files_are_sent_like_any_other_file(self):
        # Windows marks .exe/.bat/.cmd as executable only when it looks at the name, not on an open handle (실제 시험에서 보류됨)
        for name in ("tool.exe", "run.bat", "step.cmd"):
            put(self.seoul, name, b"MZ" + name.encode(), NEW)
        results = self.send(self.plan(["tool.exe", "run.bat", "step.cmd"]))
        self.assertEqual(self.statuses(results), {"tool.exe": "성공", "run.bat": "성공", "step.cmd": "성공"}, self.errors)
        self.assertEqual(snapshot(self.gwangju), {"tool.exe": b"MZtool.exe", "run.bat": b"MZrun.bat",
                                                  "step.cmd": b"MZstep.cmd"})

    def test_the_new_only_rule_overwrites_nothing(self):
        names = self.build()
        self.send(self.plan(names, rule="new"), rule="new")
        self.assertEqual(snapshot(self.gwangju)["newer.txt"], b"gwangju old")
        self.assertEqual(snapshot(self.gwangju)["new.txt"], b"new from seoul")

    def test_a_folder_that_is_not_there_yet_is_made(self):
        put(self.seoul, "project/cut/x.txt", b"x")
        results = self.send(self.plan(["x.txt"], base="project/cut"), base="project/cut")
        self.assertEqual(self.statuses(results), {"x.txt": "성공"}, self.errors)
        self.assertEqual(snapshot(self.gwangju), {"project/cut/x.txt": b"x"})

    def test_nothing_is_written_when_receiving_is_off(self):
        names = self.build()
        before = snapshot(self.gwangju)
        self.hubs["gwangju"].allow = False
        with self.assertRaises(push.Refused) as raised:
            self.send(self.plan(names))
        self.assertEqual(raised.exception.code, "off")
        self.assertIn("받기를 허용하지 않았습니다", str(raised.exception))
        self.assertEqual(snapshot(self.gwangju), before)

    def test_nothing_is_written_when_the_other_pc_is_busy(self):
        names = self.build()
        before = snapshot(self.gwangju)
        self.decide = lambda offer: False
        with self.assertRaises(push.Refused) as raised:
            self.send(self.plan(names))
        self.assertEqual(raised.exception.code, "busy")
        self.assertEqual(snapshot(self.gwangju), before)

    def test_an_office_that_cannot_receive_says_so(self):
        names = self.build()
        side = self.ftp.sides["gwangju"]
        self.ftp.sides["gwangju"] = (*side[:3], None)
        with self.assertRaises(push.Refused) as raised:
            self.send(self.plan(names))
        self.assertEqual(raised.exception.code, "unsupported")

    def test_a_dropped_request_does_not_lose_the_whole_send(self):
        names = self.build()
        plan = self.plan(names)
        dropped = []
        for office in (self.sender, self.receiver):
            original = office[None].exchange

            def flaky(action, original=original, **fields):
                if action in ("push", "pushplan", "manifest", "pushstatus") and action not in dropped:
                    dropped.append(action)
                    if action == "push":
                        original(action, **fields)  # the offer arrives, only the answer is lost
                    raise TimeoutError("The read operation timed out")
                return original(action, **fields)

            office[None].exchange = flaky
        with patch.object(push, "RETRY_SECONDS", 0.01):
            results = self.send(plan)
        self.assertEqual(sorted(dropped), ["manifest", "push", "pushplan", "pushstatus"])
        self.assertEqual(sorted(set(self.statuses(results).values())), ["건너뜀", "성공"], (results, self.errors))
        self.assertEqual(snapshot(self.gwangju)["newer.txt"], b"seoul is newer")

    def answer_unknown(self, times):
        """The sender's status questions are taken by another PC of the same office that does not know this send."""
        original, left = self.sender[None].exchange, [times]

        def exchange(action, **fields):
            if action == "pushstatus" and left[0] > 0:
                left[0] -= 1
                return {"state": "unknown"}
            return original(action, **fields)

        self.sender[None].exchange = exchange

    def test_a_few_unknown_answers_from_another_pc_do_not_lose_the_send(self):
        plan = self.plan(self.build())
        self.answer_unknown(push.UNKNOWN_ANSWERS - 1)
        results = self.send(plan)
        self.assertEqual(sorted(set(self.statuses(results).values())), ["건너뜀", "성공"], (results, self.errors))
        self.assertEqual(snapshot(self.gwangju)["newer.txt"], b"seoul is newer")

    def test_unknown_answers_to_the_end_are_told_without_claiming_a_restart(self):
        self.build()
        plan = self.plan(["new.txt"])
        self.answer_unknown(1000)
        results = self.send(plan)
        reason = results["new.txt"].reason
        self.assertEqual(results["new.txt"].status, "보류")
        self.assertIn("다른 PC", reason)
        self.assertNotIn("다시 시작되어 이 보내기를 잃었습니다", reason)

    def test_files_that_changed_after_the_approval_are_held(self):
        names = self.build()
        plan = self.plan(names)
        put(self.gwangju, "newer.txt", b"edited in gwangju after approval", OLD + 1)
        put(self.seoul, "new.txt", b"edited in seoul after approval", NEW + 1)
        put(self.gwangju, "deep/a/b.txt", b"appeared in gwangju", MID)
        results = self.send(plan)
        self.assertEqual({name: results[name].status for name in ("new.txt", "newer.txt", "deep/a/b.txt")},
                         {"new.txt": "보류", "newer.txt": "보류", "deep/a/b.txt": "보류"}, self.errors)
        self.assertEqual(snapshot(self.gwangju)["newer.txt"], b"edited in gwangju after approval")
        self.assertEqual(snapshot(self.gwangju)["deep/a/b.txt"], b"appeared in gwangju")
        self.assertNotIn("new.txt", snapshot(self.gwangju))

    def test_a_file_the_receiver_edited_since_the_last_copy_is_held(self):
        put(self.seoul, "scene.txt", b"first", OLD)
        self.send(self.plan(["scene.txt"]))
        put(self.gwangju, "scene.txt", b"worked on in gwangju", MID)
        put(self.seoul, "scene.txt", b"second from seoul", NEW)
        results = self.send(self.plan(["scene.txt"]))
        self.assertEqual(results["scene.txt"].status, "보류", self.errors)
        self.assertEqual(snapshot(self.gwangju)["scene.txt"], b"worked on in gwangju")


class SendingFromTheDrive(Offices):
    def test_videos_and_animation_data_can_be_sent(self):
        put(self.se_drive, "demo/editorial/mov/_S01/a.mp4", b"video")
        results = self.send(self.plan(["_S01"], area="drive", base="demo/editorial/mov"), area="drive",
                            base="demo/editorial/mov")
        self.assertEqual(self.statuses(results), {"_S01/a.mp4": "성공"}, self.errors)
        put(self.se_drive, "demo/shots/020/0110/anm/a.ma", b"anim")
        put(self.se_drive, "demo/shots/020/0110/lay/b.ma", b"layout")
        put(self.se_drive, "demo/shots/020/0110/lgt/pub/nuke/png/f.png", b"render")
        only = {"demo/shots/020/0110/anm/a.ma", "demo/shots/020/0110/lay/b.ma"}
        plan = self.plan(["0110"], area="drive", base="demo/shots/020", only=only)
        results = self.send(plan, area="drive", base="demo/shots/020")
        self.assertEqual(set(self.statuses(results).values()), {"성공"}, self.errors)
        self.assertEqual(set(snapshot(self.gw_drive)), {"demo/editorial/mov/_S01/a.mp4", *only})

    def test_render_frames_and_assets_are_refused_by_the_receiver(self):
        for base, path in (("demo/shots/020", "demo/shots/020/0110/lgt/pub/nuke/png/f.png"),
                           ("demo/assets/chr", "demo/assets/chr/hero/rig/pub/maya/hero_rig_engine_v000.ma"),
                           ("demo/editorial/mov", "demo/editorial/mov/_S01/a.exe")):
            source = put(self.se_drive, path, b"data")
            state = inspect_file(source)
            relative = Path(*Path(path).relative_to(base).parts)
            plan = [push.DownloadItem(path, relative, state)]
            with self.assertRaises(push.Refused, msg=path) as raised:
                self.send(plan, area="drive", base=base)
            self.assertEqual(raised.exception.code, "rules")
        self.assertEqual(snapshot(self.gw_drive), {})


class Rules(unittest.TestCase):
    state = state_values(FileState(1, 1, 1, 1, 1, 0o100644, False))

    def test_the_list_cannot_leave_its_folder(self):
        for area, base, path in ((None, "a", "b/c.txt"), (None, "a", "a/../b.txt"), (None, ".", "../x"),
                                 (None, ".", "C:/x"), (None, ".", "/x"), ("other", ".", "x"),
                                 ("drive", "demo", "demo/x.mp4"), ("drive", "demo/shots/020", "demo/shots/020/x"),
                                 (None, ".", "a/C:/x"), (None, ".", "D:x"), (None, ".", "a./x"), (None, ".", "CON")):
            with self.assertRaises(ValueError, msg=(area, base, path)):
                push.check_offer(area, base, [[path, self.state, None]])
        with self.assertRaises(ValueError):
            push.check_offer(None, ".", [["x", self.state, None], ["x", self.state, None]])
        self.assertEqual(list(push.check_offer(None, "a", [["a/c.txt", self.state, None]])), ["a/c.txt"])

    def test_offers_are_checked_and_one_at_a_time(self):
        hub = push.PushHub()
        offer = {"action": "push", "push": "a" * 32, "area": None, "folder": ".", "rule": "newer", "count": 1}
        self.assertEqual(hub.handle(offer), {"refused": "off"})
        hub.allow = True
        for broken in ({"rule": "all"}, {"count": 0}, {"area": "x"}, {"push": "../x"}):
            with self.assertRaises(ValueError):
                hub.handle({**offer, **broken})
        self.assertEqual(hub.handle(offer), {"accepted": True})
        self.assertEqual(hub.handle({**offer, "push": "b" * 32}), {"refused": "busy"})
        control = TransferControl()
        hub.start(hub.pending_offer(), control)
        hub.handle({"action": "pushstop", "push": "a" * 32})
        self.assertTrue(control.stopped.is_set())
        self.assertEqual(hub.handle({"action": "pushstatus", "push": "c" * 32}), {"state": "unknown"})
        self.assertEqual(hub.handle({"action": "pushplan", "push": "a" * 32}), {"refused": "gone"})


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


class ConfirmWindow(unittest.TestCase):
    def test_no_button_takes_the_keyboard_and_enter_or_space_does_not_send(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        theme.install(root)
        seen = {}

        def inspect(tries=0):
            dialog = next((child for child in root.winfo_children()
                           if isinstance(child, local.SendConfirmDialog)), None)
            if dialog is None and tries < 40:
                root.after(50, inspect, tries + 1)
                return
            buttons = [widget for widget in walk(dialog) if isinstance(widget, ttk.Button)]
            seen["buttons"] = sorted(str(button.cget("text")) for button in buttons if str(button.cget("takefocus")) in ("0", ""))
            for key in ("<Return>", "<space>"):
                dialog.event_generate(key)
                dialog.update()
            seen["open"] = bool(dialog.winfo_exists())
            dialog.cancel()

        old = FileState(300, OLD, 0, 0, 0, 0o100644, False)
        new = FileState(400, NEW, 0, 0, 0, 0o100644, False)
        root.after(300, inspect)
        dialog = local.SendConfirmDialog(root, "서울", "광주", "x", [push.DownloadItem("a", Path("a"), new, old)], 0, 0)
        self.assertEqual(seen, {"buttons": sorted(["취소", "광주에 덮어쓰고 보내기"]), "open": True})
        self.assertFalse(dialog.result)


    def test_the_window_says_that_same_size_files_with_identical_content_are_skipped(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        theme.install(root)
        seen = {}
        note = "크기가 같은 파일은 수정 시각만 달라도 내용이 같으면 덮어쓰지 않고 건너뜁니다."

        def inspect(tries=0):
            dialog = next((child for child in root.winfo_children()
                           if isinstance(child, local.SendConfirmDialog)), None)
            if dialog is None and tries < 40:
                root.after(50, inspect, tries + 1)
                return
            seen["note"] = any(str(widget.cget("text")) == note for widget in walk(dialog) if isinstance(widget, tk.Label))
            dialog.cancel()

        same_size_old = FileState(400, OLD, 0, 0, 0, 0o100644, False)
        new = FileState(400, NEW, 0, 0, 0, 0o100644, False)
        different = FileState(300, OLD, 0, 0, 0, 0o100644, False)
        for target, expected in ((same_size_old, True), (different, False)):
            seen.clear()
            root.after(300, inspect)
            local.SendConfirmDialog(root, "서울", "광주", "x", [push.DownloadItem("a", Path("a"), new, target)], 0, 0)
            self.assertEqual(seen["note"], expected)

class SendingScreen(Window):
    """Seoul's window sending to, and receiving from, a Gwangju that runs behind the fake server."""

    def setUp(self):
        super().setUp()
        self.hubs = {"seoul": push.PushHub(), "gwangju": push.PushHub()}
        self.hubs["gwangju"].allow = True
        self.ftp = TwoOffices(self.key, {
            "seoul": (self.seoul, self.work / "se-peer.sqlite3", self.se_drive, self.hubs["seoul"]),
            "gwangju": (self.gwangju, self.work / "gw.sqlite3", self.gw_drive, self.hubs["gwangju"]),
        })
        self.confirm_send = True
        self.sends = []
        for patcher in (patch.object(relay, "connect", return_value=nullcontext(self.ftp)),
                        patch.object(local, "SendConfirmDialog", side_effect=self.approve),
                        patch.object(push, "STATUS_SECONDS", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def approve(self, parent, mine, other, folder, overwritten, new, kept, **options):
        self.sends.append((mine, other, sorted(item.relative.as_posix() for item in overwritten), new, kept))
        return Mock(result=self.confirm_send)

    def open_connected(self):
        def settings(office, root, drive):
            return SimpleNamespace(office=office, root=root, drive=drive, host="h", port=200, user="u", remote="/r")

        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close_window)
        mine = settings("seoul", self.seoul, self.se_drive)
        site = RemoteSite(mine, "", self.key, Event())
        drive = RemoteSite(mine, "", self.key, site.cancel, area="drive", link=site.link)
        self.app = local.TransferApp(self.root, site.root, self.seoul, self.work / "t.log", remote=site, drive=drive,
                                     hub=self.hubs["seoul"])
        theirs = settings("gwangju", self.gwangju, self.gw_drive)
        general = RemoteSite(theirs, "", self.key, Event())
        self.there = {None: general,
                      "drive": RemoteSite(theirs, "", self.key, general.cancel, area="drive", link=general.link)}
        finished = Event()

        def gwangju():
            hub = self.hubs["gwangju"]
            while not finished.is_set():
                offer = hub.pending_offer()
                if offer is None:
                    time.sleep(0.01)
                    continue
                control = TransferControl()
                hub.start(offer, control)
                push.receive(hub, offer, self.there[None], self.there[offer.area], control)

        worker = Thread(target=gwangju, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 20)
        self.addCleanup(finished.set)
        self.settle()
        return self.app

    def sending(self):
        self.app.way.set("send")
        self.app.change_way()
        self.settle()

    def send(self, *names):
        self.source_tree().selection_set(*names)
        self.root.update()
        self.app.start()
        self.settle()
        return self.statuses()

    def pane_title(self, office):
        return self.app.panes[office].title.cget("text")

    def titles(self):
        return [title for title, _ in self.asked]

    def test_sending_turns_the_screen_round_and_puts_the_files_there(self):
        put(self.seoul, "new.txt", b"new", NEW)
        put(self.seoul, "newer.txt", b"seoul newer", NEW)
        put(self.seoul, "kept.txt", b"seoul older", OLD)
        put(self.gwangju, "newer.txt", b"gwangju old", OLD)
        put(self.gwangju, "kept.txt", b"gwangju newer one", NEW)
        app = self.open_connected()
        self.assertEqual(app.transfer_button.cget("text"), "가져오기")
        self.sending()
        self.assertEqual((app.source_label.cget("text"), app.target_label.cget("text")), ("서울", "광주"))
        self.assertEqual(str(app.target_label.cget("style")), "Gwangju.Office.App.TLabel")
        self.assertEqual(self.pane_title("서울"), "보내는 곳 · 서울")
        self.assertEqual(self.pane_title("광주"), "받는 곳 · 광주 (파일이 바뀜)")
        self.assertEqual(self.source_tree().set("new.txt", "comparison"), "● 광주에 없음")
        self.source_tree().selection_set("new.txt")
        self.root.update()
        self.assertEqual(app.transfer_button.cget("text"), "광주로 항목 1개 보내기")
        statuses = self.send("new.txt", "newer.txt", "kept.txt")
        self.assertEqual(statuses, {"new.txt": "성공", "newer.txt": "성공", "kept.txt": "건너뜀"}, self.asked)
        self.assertEqual(self.sends, [("서울", "광주", ["newer.txt"], 1, 1)])
        self.assertEqual(snapshot(self.gwangju), {"new.txt": b"new", "newer.txt": b"seoul newer",
                                                  "kept.txt": b"gwangju newer one"})
        self.assertEqual(self.source_tree().set("new.txt", "comparison"), "같음")
        self.assertEqual(self.strip()[:3], ("ok", "보내기 완료 · 2개", "보냄 2 · 건너뜀 1"))
        self.assertNotIn("보내기 완료", self.titles(), "창은 뜨지 않는다")
        app.way.set("recv"); app.change_way(); self.settle()
        self.assertEqual((app.source_label.cget("text"), str(app.target_label.cget("style"))), ("광주", "Seoul.Office.App.TLabel"))
        self.assertEqual(self.pane_title("광주"), "광주 원본")
        self.assertEqual(app.transfer_button.cget("text"), "가져오기")

    def test_a_range_selected_over_a_collapsed_folder_sends_its_contents_too(self):
        """Shift+click over a collapsed folder also selects its hidden placeholder row; it is not an item."""
        put(self.seoul, "dir/inner.txt", b"inner", NEW)
        put(self.seoul, "new.txt", b"new", NEW)
        app = self.open_connected()
        self.sending()
        tree = self.source_tree()
        placeholder = "dir/:placeholder"
        self.assertTrue(tree.exists(placeholder))
        tree.selection_set("dir", placeholder, "new.txt")
        self.root.update()
        self.assertEqual(app.transfer_button.cget("text"), "광주로 항목 2개 보내기")
        app.start()
        self.settle()
        self.assertEqual(snapshot(self.gwangju), {"dir/inner.txt": b"inner", "new.txt": b"new"}, self.asked)

    def test_cancelling_the_confirmation_writes_nothing(self):
        put(self.seoul, "new.txt", b"new")
        self.open_connected()
        self.sending()
        self.confirm_send = False
        self.send("new.txt")
        self.assertEqual(snapshot(self.gwangju), {})

    def test_a_refused_send_is_kept_and_can_be_sent_again(self):
        put(self.seoul, "folder/new.txt", b"new")
        self.hubs["gwangju"].allow = False
        app = self.open_connected()
        self.sending()
        self.send("folder")
        kind, title, reason, _ = self.strip()
        self.assertEqual((kind, title), ("err", "보내지 못했습니다"))
        self.assertIn("받기를 허용하지 않았습니다", reason)
        self.assertEqual(snapshot(self.gwangju), {})
        self.assertEqual([(item.mode, item.path) for item in app.pending_items], [("normal:send", "folder/new.txt")])
        self.assertEqual(app.failed_button.cget("text"), "남은 항목 다시 보내기 (1)")
        app.way.set("recv"); app.change_way(); self.settle()
        self.hubs["gwangju"].allow = True
        app.retry_failed()
        self.settle()
        self.assertTrue(app.sending)
        self.assertEqual(snapshot(self.gwangju), {"folder/new.txt": b"new"})
        self.assertEqual(list(app.pending_items), [])

    def test_videos_and_animation_data_are_sent_from_their_tabs(self):
        put(self.se_drive, "demo/editorial/mov/_S01/a.mp4", b"video")
        put(self.se_drive, "demo/shots/020/0110/anm/a.ma", b"anim")
        put(self.se_drive, "demo/shots/020/0110/lay/b.ma", b"layout")
        app = self.open_connected()
        for mode, steps, row, button in (
                ("video", (("project", "demo"), ("episode", "_S01")), "a.mp4", "광주로 영상 1개 보내기"),
                ("shot", (("project", "demo"), ("episode", "020")), "0110", "광주로 컷 1개 보내기")):
            app.mode_var.set(mode); app.change_mode(); self.settle()
            self.sending()
            view = app.seq
            self.assertTrue(view.sending)
            for step, value in steps:
                view.pages[step][1].selection_set(value)
                view.pick(step)
                self.settle()
            view.items.selection_set(row)
            self.root.update()
            self.assertEqual(app.transfer_button.cget("text"), button)
            app.start_sequence()
            self.settle()
            self.assertEqual(set(self.statuses().values()), {"성공"}, (self.asked, self.statuses()))
        self.assertEqual(set(snapshot(self.gw_drive)), {"demo/editorial/mov/_S01/a.mp4",
                                                        "demo/shots/020/0110/anm/a.ma",
                                                        "demo/shots/020/0110/lay/b.ma"})
        self.assertEqual(next(info for info in app.seq.infos if info.name == "0110").status, "same")
        app.mode_var.set("normal"); app.change_mode(); self.settle()
        self.assertFalse(app.sending)
        self.assertEqual((app.source_site, self.pane_title("광주")), ("광주", "광주 원본"))

    def test_sequence_and_asset_tabs_have_no_sending(self):
        app = self.open_connected()
        self.sending()
        for mode in ("sequence", "asset"):
            app.mode_var.set(mode); app.change_mode(); self.settle()
            self.assertFalse(app.sending)
            self.assertEqual(app.way_frame.winfo_manager(), "")
        app.mode_var.set("video"); app.change_mode(); self.settle()
        self.assertEqual(app.way_frame.winfo_manager(), "pack")

    def from_gwangju(self):
        """Gwangju approves and sends scene.txt to this window; returns what Gwangju is told."""
        plan = push.plan_send(self.gwangju, None, self.there[None].exchange, ".", ["scene.txt"], "newer")
        told = []

        def run():
            try:
                told.extend(push.send(self.hubs["gwangju"], self.there[None], None, ".", "newer", plan,
                                      TransferControl()))
            except push.Refused as error:
                told.append(error.code)

        worker = Thread(target=run, daemon=True)
        worker.start()
        end = time.monotonic() + 30
        while worker.is_alive() or self.app.job is not None or self.app.running is not None:
            self.root.update()
            time.sleep(0.01)
            self.assertLess(time.monotonic(), end)
        self.settle()
        return told

    def test_this_window_receives_what_the_other_office_sends_only_when_allowed(self):
        put(self.gwangju, "scene.txt", b"from gwangju", NEW)
        app = self.open_connected()
        self.assertEqual(app.allow_button.cget("text"), "광주가 보내는 파일 받기")
        self.assertEqual(self.from_gwangju(), ["off"])
        self.assertEqual(snapshot(self.seoul), {})
        app.allow.set(True); app.change_allow()
        told = self.from_gwangju()
        self.assertEqual([result.status for _, result in told], ["성공"], told)
        self.assertEqual(snapshot(self.seoul), {"scene.txt": b"from gwangju"})
        self.assertEqual(self.strip("received")[:2], ("ok", "광주에서 받음 · 1건 1개"))
        self.assertNotIn("광주에서 보낸 파일", self.titles(), "창은 뜨지 않는다")
        self.assertTrue(self.source_tree().exists("scene.txt"))

    def test_a_busy_window_turns_a_send_down(self):
        put(self.gwangju, "scene.txt", b"from gwangju", NEW)
        app = self.open_connected()
        app.allow.set(True); app.change_allow()
        app.set_busy(True)
        try:
            self.assertEqual(self.from_gwangju(), ["busy"])
        finally:
            app.set_busy(False)
        self.assertEqual(snapshot(self.seoul), {})

if __name__ == "__main__":
    unittest.main()
