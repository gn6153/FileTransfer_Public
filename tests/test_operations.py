"""Things that happen in a working office: locked and growing files, long and odd names, full disks, NAS
errors, clock differences, a drive that disappears, an app killed mid-copy.

Same setup as test_scenarios: the real window (or the real providing loop) with a fake FTPS server and
dummy folders only.
"""
from contextlib import nullcontext
from ftplib import error_perm, error_temp
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from filetransfer import receiving, relay, remote_copy
from filetransfer.remote_site import RemoteSite
from filetransfer.transfer import TransferControl
from filetransfer.ui import popup
from test_scenarios import MID, NEW, OLD, Window, put, snapshot


class FileProblems(Window):
    def test_a_source_file_locked_by_another_program_is_reported_and_others_arrive(self):
        for number in range(6):
            put(self.gwangju, f"f/{number}.txt", b"data" * (number + 1))
        locked = (self.gwangju / "f/3.txt")
        real_open = Path.open

        def refuse(path, *args, **kwargs):
            if path == locked:
                raise PermissionError(32, "in use by another process")
            return real_open(path, *args, **kwargs)

        self.open()
        with patch.object(Path, "open", refuse):
            statuses = self.transfer("f")
        self.assertEqual(sum(value == "성공" for value in statuses.values()), 5,
                         (statuses, [r.reason for _, r in self.app.last_results], [a[:2] for a in self.asked]))
        self.assertFalse((self.seoul / "f/3.txt").exists())
        reason = next(result.reason for path, result in self.app.last_results if str(path).endswith("3.txt"))
        self.assertRegex(reason, "원본")

    def test_a_target_file_open_or_read_only_on_this_pc_fails_alone_and_stays_untouched(self):
        for number in range(6):
            put(self.gwangju, f"f/{number}.txt", b"new" * (number + 1), NEW)
            put(self.seoul, f"f/{number}.txt", b"old", OLD)
        protected = self.seoul / "f/2.txt"
        os.chmod(protected, stat.S_IREAD)
        self.addCleanup(lambda: protected.exists() and os.chmod(protected, stat.S_IWRITE))
        self.open()
        statuses = self.transfer("f")
        self.assertEqual(protected.read_bytes(), b"old")
        self.assertIn(statuses["f/2.txt"], ("실패", "보류"), statuses)
        self.assertEqual(sum(value == "성공" for value in statuses.values()), 5, statuses)
        self.assertFalse(list(self.seoul.rglob("*.tmp")))

    def test_a_render_still_writing_a_frame_does_not_deliver_a_half_file(self):
        for number in range(4):
            put(self.gwangju, f"r/{number}.png", b"p" * 100)
        growing = self.gwangju / "r/1.png"
        real_read = remote_copy.BundleReader.read
        done = []

        def read(reader, size=-1):
            data = real_read(reader, 40)
            if data and not done and reader.items[reader.index][0].name == "1.png":
                done.append(True)
                with growing.open("ab") as stream:
                    stream.write(b"more render output")
            return data

        self.open()
        with patch.object(remote_copy.BundleReader, "read", read):
            statuses = self.transfer("r")
        self.assertEqual(statuses["r/1.png"], "보류", statuses)
        self.assertFalse((self.seoul / "r/1.png").exists())
        self.assertEqual(sum(value == "성공" for value in statuses.values()), 3)

    def test_long_paths_and_names_used_in_production(self):
        deep = "ep_010_아주_긴_에피소드_이름_테스트용" * 1
        folder = "/".join([deep, "씬 001 (최종) [v2]", "컷#0010 & 보정%", "매우긴하위폴더이름" * 4, "렌더 패스 beauty"])
        names = ["frame.0001.png", "한글 파일 이름.txt", "v001 final (2).mov", "empty.dat", "a'b.txt", "100%.txt", "{x}.txt"]
        for name in names:
            put(self.gwangju, f"{folder}/{name}", b"" if name == "empty.dat" else name.encode())
        full = self.seoul / folder / "frame.0001.png"
        self.open()
        statuses = self.transfer(deep)
        self.assertEqual(set(statuses.values()), {"성공"}, {k[-30:]: v for k, v in statuses.items()} | {
            "length": len(str(full)), "reasons": {r.reason[:120] for _, r in self.app.last_results}})
        self.assertEqual(len(snapshot(self.seoul)), len(names))

    def test_source_file_and_target_folder_of_the_same_name_conflict_without_damage(self):
        put(self.gwangju, "f/thing", b"i am a file")
        put(self.seoul, "f/thing/inside.txt", b"i am a folder")
        put(self.gwangju, "f/ok.txt", b"ok")
        self.open()
        statuses = self.transfer("f")
        self.assertIn(statuses["f/thing"], ("보류", "실패"))
        self.assertEqual((self.seoul / "f/thing/inside.txt").read_bytes(), b"i am a folder")
        self.assertEqual(statuses["f/ok.txt"], "성공")

    def test_names_differing_only_in_case_are_treated_as_the_same_file(self):
        put(self.gwangju, "f/Shot_A.png", b"gwangju", NEW)
        put(self.seoul, "f/shot_a.png", b"seoul", OLD)
        self.open()
        statuses = self.transfer("f")
        self.assertEqual(list(statuses.values()), ["성공"], statuses)
        self.assertEqual([p.read_bytes() for p in (self.seoul / "f").iterdir()], [b"gwangju"])

    def test_a_full_disk_stops_with_a_clear_reason_and_nothing_half_written(self):
        for number in range(5):
            put(self.gwangju, f"f/{number}.txt", b"z" * 1000)
        self.open()
        with patch("filetransfer.remote_copy.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            statuses = self.transfer("f")
        self.assertNotIn("성공", statuses.values())
        self.assertEqual(snapshot(self.seoul), {})
        self.assertRegex(self.app.last_results[0][1].reason, "공간")

    def test_lost_transfer_records_after_a_crash_leave_the_next_run_able_to_finish(self):
        for number in range(12):
            put(self.gwangju, f"f/{number:02d}.txt", b"k" * (number + 3))
        for number in range(5):                              # 파일은 반영됐지만 기록을 쓰기 전에 꺼진 상황
            shutil.copy2(self.gwangju / f"f/{number:02d}.txt", put(self.seoul, f"f/{number:02d}.txt", b""))
        put(self.seoul, "f/.filetransfer-ftps-abcd1234.tmp", b"half")   # 남은 임시 파일
        self.open()
        self.assertNotIn("f/.filetransfer-ftps-abcd1234.tmp", self.source_tree().get_children())
        statuses = self.transfer("f")      # 다시 실행: 기록이 없어도 덮어쓰기 선택으로 마무리된다
        self.assertNotIn("보류", statuses.values(), statuses)
        self.assertEqual({k: v for k, v in snapshot(self.seoul).items() if not k.endswith(".tmp")}, snapshot(self.gwangju))


class NetworkProblems(Window):
    def test_a_full_nas_fails_the_items_and_recovers_on_retry(self):
        for number in range(5):
            put(self.gwangju, f"f/{number}.txt", b"n" * 10)
        self.open()
        real = self.ftp.storbinary

        def full(command, stream, *args, **kwargs):
            if "pending-" in command and kwargs.get("callback") is not None:
                raise error_temp("452 Insufficient storage space")
            return real(command, stream, *args, **kwargs)

        self.ftp.storbinary = full
        statuses = self.transfer("f")
        self.assertNotIn("성공", statuses.values())
        self.assertEqual(snapshot(self.seoul), {})
        self.ftp.storbinary = real
        self.ftp.files.clear()
        self.app.retry_failed()
        self.settle()
        self.assertEqual(set(self.statuses().values()), {"성공"}, self.statuses())

    def test_a_nas_that_refuses_listing_shows_an_error_and_the_window_survives(self):
        put(self.gwangju, "a.txt", b"a")
        app = self.open()
        with patch.object(self.ftp, "mlsd", side_effect=error_perm("550 Permission denied")):
            self.assertFalse(app.refresh())
        self.settle()
        self.assertTrue(app.refresh())
        self.assertIn("a.txt", self.source_tree().get_children())

    def test_leftovers_of_a_crashed_session_in_the_relay_folder_do_not_break_anything(self):
        put(self.gwangju, "a.txt", b"a")
        for name in ("request-gwangju-" + "1" * 32 + ".json", "working-gwangju-" + "2" * 32 + ".json",
                     "reply-seoul-" + "3" * 32 + ".json", "data-seoul-" + "4" * 32 + ".bin",
                     "data-seoul-" + "5" * 32 + ".bin", "pending-" + "6" * 32 + ".tmp", "다른사람파일.txt"):
            self.ftp.files[name] = b"junk"
        self.open()
        statuses = self.transfer("a.txt")
        self.assertEqual(list(statuses.values()), ["성공"], [r.reason for _, r in self.app.last_results])
        self.assertIn("다른사람파일.txt", self.ftp.files)


class ProvidingLoop(unittest.TestCase):
    """The real providing loop (as on the other office's PC) running in its own thread."""

    def setUp(self):
        from tempfile import TemporaryDirectory
        from test_relay import FakeFTPS
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.work = Path(sandbox.name)
        self.gwangju, self.seoul = self.work / "gwangju", self.work / "seoul"
        put(self.gwangju, "work/a.txt", b"a")
        self.seoul.mkdir()
        self.key = bytes(range(32))
        self.ftp = FakeFTPS(self.gwangju / "work", self.key)
        self.ftp.auto_process = False
        for patcher in (patch.object(relay, "connect", side_effect=lambda *a, **k: nullcontext(self.ftp)),
                        patch.object(relay, "state_path", side_effect=lambda name: self.work / name),
                        patch.object(relay, "baseline_path", return_value=self.work / "gw.sqlite3"),
                        patch.object(relay, "IDLE_POLL", 0.05), patch.object(relay, "ACTIVE_POLL", 0.05),
                        patch.object(relay, "CLIENT_POLL", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stop = Event()
        self.failure = []
        settings = SimpleNamespace(root=self.gwangju / "work", drive=None, mode="peer", office="gwangju")

        def run():
            try:
                relay.serve(settings, "", self.key, self.stop, lambda text: None)
            except BaseException as error:
                self.failure.append(error)

        self.thread = Thread(target=run, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.stop.set(), self.thread.join(10)))
        time.sleep(0.5)  # 첫 정리(모의 서버의 옛 날짜 파일 삭제)가 끝난 뒤에 요청한다

    def ask(self, wait=8, **fields):
        return relay.exchange_request(SimpleNamespace(office="seoul"), "", self.key, "list", folder=".", wait=wait,
                                      **fields)

    def names(self):
        return [row[0] for row in self.ask()["rows"]]

    def test_answers_and_keeps_running(self):
        self.assertEqual(self.names(), ["a.txt"])
        self.assertTrue(self.thread.is_alive())

    def test_survives_a_work_drive_that_disappears_and_comes_back(self):
        self.assertEqual(self.names(), ["a.txt"])
        away = self.work / "unplugged"
        (self.gwangju / "work").rename(away)       # 네트워크 드라이브가 잠시 끊긴 상황
        time.sleep(0.5)
        away.rename(self.gwangju / "work")
        time.sleep(4)
        self.assertTrue(self.thread.is_alive(), self.failure)
        self.assertEqual(self.names(), ["a.txt"])

    def test_survives_the_work_folder_being_replaced_by_a_new_one(self):
        self.assertEqual(self.names(), ["a.txt"])
        (self.gwangju / "work").rename(self.work / "old_work")   # 폴더를 지우고 같은 이름으로 다시 만든 상황
        put(self.gwangju, "work/b.txt", b"b")
        time.sleep(1)
        self.assertTrue(self.thread.is_alive(), self.failure)

    def test_survives_unexpected_errors_from_the_server_and_its_own_records(self):
        self.assertEqual(self.names(), ["a.txt"])
        for failure in (RuntimeError("strange server library error"), sqlite3.OperationalError("database is locked"),
                        UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")):
            with patch.object(self.ftp, "mlsd", side_effect=failure):
                time.sleep(0.4)
            time.sleep(0.2)
            self.assertTrue(self.thread.is_alive(), (failure, self.failure))
        time.sleep(4)
        self.assertEqual(self.names(), ["a.txt"])

    def test_a_clock_two_minutes_off_is_refused_and_recorded(self):
        request_id = "gwangju-" + "a" * 32
        request = relay.encode({"id": request_id, "time": time.time() - 600, "action": "list", "folder": "."}, self.key)
        with self.assertLogs("filetransfer.security") as logs:
            self.assertIsNone(relay.make_reply(self.gwangju / "work", request_id, request, self.key))
        self.assertIn("request_expired", logs.output[0])


class SingleInstance(unittest.TestCase):
    def test_only_one_instance_gets_the_slot_until_it_is_released(self):
        from filetransfer import single_instance
        name = "Local\\FileTransfer-test-" + str(os.getpid())
        first = single_instance.acquire(name)
        self.assertIsNotNone(first)
        self.assertIsNone(single_instance.acquire(name))
        single_instance.release(first)
        again = single_instance.acquire(name)
        self.assertIsNotNone(again)
        single_instance.release(again)

    def test_a_second_start_shows_a_message_and_opens_nothing(self):
        from filetransfer import __main__ as entry, single_instance
        with patch.object(single_instance, "acquire", return_value=None), \
                patch.object(single_instance, "show_already_running") as shown, \
                patch("filetransfer.ui.login.login") as login, patch("filetransfer.ui.local.open_window") as window:
            entry.main([])
            entry.main(["--local"])
        self.assertEqual(shown.call_count, 2)
        login.assert_not_called()
        window.assert_not_called()


class BothOfficesAtOnce(unittest.TestCase):
    """Seoul pulls from Gwangju while Gwangju pulls from Seoul, each PC providing and receiving at once."""

    def test_both_offices_can_receive_at_the_same_time(self):
        from tempfile import TemporaryDirectory
        from threading import current_thread
        from test_relay import FakeFTPS
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        work = Path(sandbox.name)
        roots = {"seoul": work / "seoul", "gwangju": work / "gwangju"}
        for number in range(40):
            put(roots["gwangju"], f"from_gwangju/{number:02d}.png", b"G" * (number + 1))
            put(roots["seoul"], f"from_seoul/{number:02d}.png", b"S" * (number + 1))
        key = bytes(range(32))
        ftp = FakeFTPS(roots["gwangju"], key)
        ftp.auto_process = False
        pc = lambda: "seoul" if current_thread().name.startswith("seoul") else "gwangju"

        def baseline():
            return work / f"{pc()}.sqlite3"

        for patcher in (patch.object(relay, "connect", side_effect=lambda *a, **k: nullcontext(ftp)),
                        patch.object(relay, "state_path", side_effect=lambda name: work / f"{pc()}-{name}"),
                        patch.object(relay, "baseline_path", side_effect=baseline),
                        patch("filetransfer.remote_site.baseline_path", side_effect=baseline),
                        patch.object(remote_copy, "MAX_BUNDLE_ITEMS", 5), patch.object(relay, "IDLE_POLL", 0.05),
                        patch.object(relay, "ACTIVE_POLL", 0.05), patch.object(relay, "CLIENT_POLL", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)
        stop, failures, outcome, order = Event(), [], {}, []

        def provide(office):
            settings = SimpleNamespace(root=roots[office], drive=None, mode="peer", office=office)
            try:
                relay.serve(settings, "", key, stop, lambda text: None)
            except BaseException as error:
                failures.append((office, error))

        def receive(office, folder):
            try:
                settings = SimpleNamespace(office=office, root=roots[office], drive=None, host="h", port=200,
                                           user="u", remote="/r")
                site = RemoteSite(settings, "", key, Event())
                plan = site.plan(roots[office], [folder], "all")
                outcome[office] = site.execute(roots[office], plan, on_result=lambda entry: order.append(office))
            except BaseException as error:
                failures.append((office, error))

        providers = [Thread(target=provide, args=(office,), name=f"{office}-provide", daemon=True) for office in roots]
        for thread in providers:
            thread.start()
        self.addCleanup(lambda: (stop.set(), [thread.join(10) for thread in providers]))
        time.sleep(0.5)
        receivers = [Thread(target=receive, args=("seoul", "from_gwangju"), name="seoul-receive"),
                     Thread(target=receive, args=("gwangju", "from_seoul"), name="gwangju-receive")]
        for thread in receivers:
            thread.start()
        for thread in receivers:
            thread.join(120)
        self.assertEqual(failures, [])
        for office in roots:
            self.assertEqual({result.status for _, result in outcome[office]}, {"성공"},
                             {result.reason for _, result in outcome[office]})
        for number in range(40):
            self.assertEqual((roots["seoul"] / f"from_gwangju/{number:02d}.png").read_bytes(), b"G" * (number + 1))
            self.assertEqual((roots["gwangju"] / f"from_seoul/{number:02d}.png").read_bytes(), b"S" * (number + 1))
        # 정말로 겹쳐서 진행됐는지: 한쪽이 다 끝난 뒤에 다른 쪽이 시작한 것이 아니다
        first_done = max(i for i, office in enumerate(order) if office == order[0])
        self.assertTrue(any(office != order[0] for office in order[:first_done]), order)


class PathsAndNames(Window):
    VERBATIM = chr(92) * 2 + "?" + chr(92)  # Windows가 거부하는 이름을 만들 때 쓰는 접두어

    def refused(self, path):
        with open(self.VERBATIM + str(path), "wb") as stream:
            stream.write(b"x")
        self.addCleanup(lambda: os.path.exists(self.VERBATIM + str(path)) and os.remove(self.VERBATIM + str(path)))

    def warnings(self):
        return [message for title, message in self.asked if title == "가져오지 못한 파일이 있습니다"]

    def test_spaces_and_symbols_and_very_long_paths_arrive(self):
        names = ["a!b.txt", " leading.txt", "a#%&[](){}';=+@^~`$,.txt", "한글 이름 !! (최종).txt"]
        for name in names:
            put(self.gwangju, f"sp ec!al [1]/{name}", b"data")
        deep = "/".join(["긴폴더이름_abcdefghij_" * 3] * 5)
        put(self.gwangju, f"sp ec!al [1]/{deep}/{'z' * 80}.png", b"deep")
        self.open()
        statuses = self.transfer("sp ec!al [1]")
        self.assertEqual(set(statuses.values()), {"성공"}, statuses)
        self.assertEqual(len(statuses), 5)
        self.assertEqual(self.warnings(), [])

    def test_one_unusable_name_does_not_fail_the_folder_and_is_explained(self):
        put(self.gwangju, "bad/good.txt", b"g")
        put(self.gwangju, "bad/also good.txt", b"g")
        self.refused(self.gwangju / "bad" / "ends with dot.")
        self.refused(self.gwangju / "bad" / "CON.txt")
        self.open()
        for page in (2000, 1):  # 쪽 경계가 문제 이름에 걸려도 이어서 읽는다
            with patch.object(remote_copy, "MANIFEST_PAGE", page):
                self.asked.clear()
                statuses = self.transfer("bad")
            self.assertEqual((statuses["bad/good.txt"], statuses["bad/also good.txt"]), ("성공" if page == 2000 else "건너뜀",) * 2)
            self.assertEqual(sorted(value for key, value in statuses.items() if "good" not in key), ["보류", "보류"])
            [message] = self.warnings()
            self.assertIn("CON.txt", message)
            self.assertIn("경로를 확인한 뒤 재시도해 주세요", message)
            self.answers.matching = False

    def test_a_path_too_long_for_this_pc_says_so(self):
        deep = "/".join(["folder_name_" * 8] * 3)
        put(self.gwangju, f"long/{deep}/file.txt", b"x")
        self.open()
        # 긴 경로 지원이 꺼진 PC처럼, 임시 파일을 만들 때 Windows 오류가 난다
        with patch("filetransfer.remote_copy.tempfile.NamedTemporaryFile",
                   side_effect=FileNotFoundError(2, "No such file or directory")):
            statuses = self.transfer("long")
        self.assertNotIn("성공", statuses.values())
        [message] = self.warnings()
        self.assertIn("자로 깁니다", message)
        self.assertIn("긴 경로 지원", message)


class SamePathInBothDirections(unittest.TestCase):
    """The other office must not pull back a file this office is receiving at that moment."""

    def setUp(self):
        from tempfile import TemporaryDirectory
        from threading import current_thread
        from test_relay import FakeFTPS
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        work = Path(sandbox.name)
        self.roots = {"seoul": work / "seoul", "gwangju": work / "gwangju"}
        self.key = bytes(range(32))
        ftp = FakeFTPS(self.roots["gwangju"], self.key)
        ftp.auto_process = False
        pc = lambda: "seoul" if current_thread().name.startswith("seoul") else "gwangju"

        def baseline():
            return work / f"{pc()}.sqlite3"

        for patcher in (patch.object(relay, "connect", side_effect=lambda *a, **k: nullcontext(ftp)),
                        patch.object(relay, "state_path", side_effect=lambda name: work / f"{pc()}-{name}"),
                        patch.object(relay, "baseline_path", side_effect=baseline),
                        patch("filetransfer.remote_site.baseline_path", side_effect=baseline),
                        patch.object(relay, "IDLE_POLL", 0.05), patch.object(relay, "ACTIVE_POLL", 0.05),
                        patch.object(relay, "CLIENT_POLL", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for number in range(4):
            put(self.roots["gwangju"], f"cut/{number}.png", b"from gwangju %d" % number)
        put(self.roots["seoul"], "keep.txt", b"keep")
        (self.roots["seoul"] / "cut").mkdir()
        stop = Event()

        def provide(office):
            settings = SimpleNamespace(root=self.roots[office], drive=None, mode="peer", office=office)
            relay.serve(settings, "", self.key, stop, lambda text: None)

        threads = [Thread(target=provide, args=(office,), name=f"{office}-provide", daemon=True)
                   for office in self.roots]
        for thread in threads:
            thread.start()
        self.addCleanup(lambda: (stop.set(), [thread.join(10) for thread in threads]))
        self.addCleanup(receiving._paths.clear)
        time.sleep(0.3)

    def site(self, office):
        settings = SimpleNamespace(office=office, root=self.roots[office], drive=None, host="h", port=200,
                                   user="u", remote="/r")
        return RemoteSite(settings, "", self.key, Event())

    def pull_into_seoul(self, hold_after_plan=(), hold_before_plan=()):
        outcome = {}

        def run():
            site = self.site("seoul")
            receiving.hold(self.roots["gwangju"], hold_before_plan)
            plan = site.plan(self.roots["seoul"], ["cut"], "all")
            outcome["planned"] = {str(item.relative.as_posix()) for item in plan
                                  if item.result is not None and item.result.reason == receiving.BUSY_REASON}
            receiving.hold(self.roots["gwangju"], hold_after_plan)
            outcome["results"] = {path.as_posix(): result for path, result in site.execute(self.roots["seoul"], plan)}

        thread = Thread(target=run, name="seoul-receive")
        thread.start()
        thread.join(60)
        return outcome

    def assert_only_held(self, outcome, held):
        for number in range(4):
            name = f"cut/{number}.png"
            result = outcome["results"][name]
            target = self.roots["seoul"] / name
            if name in held:
                self.assertEqual((result.status, result.reason), ("보류", receiving.BUSY_REASON))
                self.assertFalse(target.exists())
            else:
                self.assertEqual(result.status, "성공", result.reason)
                self.assertEqual(target.read_bytes(), b"from gwangju %d" % number)
        self.assertEqual([p.name for p in (self.roots["seoul"] / "cut").iterdir() if p.suffix == ".tmp"], [])

    def test_files_the_other_office_is_receiving_are_left_out_when_planning(self):
        outcome = self.pull_into_seoul(hold_before_plan=["cut/1.png"])
        self.assertEqual(outcome["planned"], {"cut/1.png"})
        self.assert_only_held(outcome, {"cut/1.png"})

    def test_a_receive_that_starts_after_the_plan_is_refused_inside_a_bundle(self):
        outcome = self.pull_into_seoul(hold_after_plan=["cut/1.png", "cut/2.png"])
        self.assertEqual(outcome["planned"], set())
        self.assert_only_held(outcome, {"cut/1.png", "cut/2.png"})

    def test_a_receive_that_starts_after_the_plan_is_refused_for_a_single_file(self):
        with patch.object(remote_copy, "MAX_BUNDLE_ITEMS", 1):
            outcome = self.pull_into_seoul(hold_after_plan=["cut/3.png"])
        self.assert_only_held(outcome, {"cut/3.png"})

    def test_a_paused_job_protects_its_files_until_it_ends(self):
        control, done, started = TransferControl(), {}, Event()
        control.paused.set()

        def gwangju_pulls():
            # 광주가 서울의 cut을 받는다. 서울에는 같은 이름의 파일이 하나 있다.
            site = self.site("gwangju")
            plan = site.plan(self.roots["gwangju"], ["cut"], "all")
            started.set()
            done["results"] = site.execute(self.roots["gwangju"], plan, allow_unknown=True, control=control)

        put(self.roots["seoul"], "cut/0.png", b"from seoul 0")
        first = Thread(target=gwangju_pulls, name="gwangju-receive")
        first.start()
        self.assertTrue(started.wait(30))
        time.sleep(0.3)
        outcome = self.pull_into_seoul()
        self.assertEqual(outcome["results"]["cut/0.png"].reason, receiving.BUSY_REASON)
        self.assertEqual((self.roots["seoul"] / "cut/0.png").read_bytes(), b"from seoul 0")
        self.assertEqual(outcome["results"]["cut/1.png"].status, "성공")  # 광주가 받지 않는 파일은 그대로 받는다
        control.paused.clear()
        first.join(60)
        self.assertEqual([result.status for _, result in done["results"]], ["성공"])
        self.assertEqual((self.roots["gwangju"] / "cut/0.png").read_bytes(), b"from seoul 0")
        self.assertEqual(receiving._paths, set())  # 끝나면 풀린다


class PopupsIgnoreTheKeyboard(unittest.TestCase):
    def test_enter_and_space_choose_nothing(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        seen = {}

        def press(attempts=50):
            window = next((child for child in root.winfo_children() if isinstance(child, tk.Toplevel)), None)
            if window is None or window.grab_current() is None:
                root.after(50, press, attempts - 1)
                return
            window.focus_force()
            window.update()
            for key in ("<Return>", "<KP_Enter>", "<space>", "<Tab>", "<space>", "<Return>"):
                (window.focus_get() or window).event_generate(key, when="now")
            window.update()
            seen["open"] = bool(window.winfo_exists())
            seen["focus"] = window.focus_get()
            window.destroy()

        root.after(100, press)
        answer = popup.askyesno("확인", "덮어쓸까요?", parent=root)
        self.assertTrue(seen["open"])
        self.assertNotIsInstance(seen["focus"], ttk.Button)
        self.assertFalse(answer)


for _name in [name for name in dir(Window) if name.startswith("test_")]:
    setattr(FileProblems, _name, None)


if __name__ == "__main__":
    unittest.main()
