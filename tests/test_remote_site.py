"""The main window reads the other office through the relay and pulls files into this PC."""
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from filetransfer import relay
from filetransfer.remote_site import PeerWaiting, RemoteError, RemotePath, RemoteSite
from filetransfer.transfer import Stopped, TransferControl, TransferResult
from test_relay import FakeFTPS


class RemoteBase(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.key = bytes(range(32))
        self.gwangju = self.root / "gwangju"
        self.seoul = self.root / "seoul"
        (self.gwangju / "scenes").mkdir(parents=True)
        (self.seoul / "scenes").mkdir(parents=True)
        (self.gwangju / "scenes" / "컷.txt").write_bytes(b"hello")
        self.ftp = FakeFTPS(self.gwangju, self.key)
        self.network = patch.object(relay, "connect", return_value=nullcontext(self.ftp))
        self.network.start()
        self.addCleanup(self.network.stop)
        # 서울 PC가 광주를 읽는다.
        self.settings = SimpleNamespace(office="seoul", root=self.seoul, host="h", port=200, user="u", remote="/r")
        self.site = RemoteSite(self.settings, "", self.key, Event())


class RemoteSiteTests(RemoteBase):
    def test_names_and_display_path(self):
        self.assertEqual((self.site.office, self.site.my_office), ("광주", "서울"))
        self.assertIsInstance(self.site.root, RemotePath)
        self.assertFalse(hasattr(self.site.root, "iterdir"), "원격 경로는 파일 시스템 메서드를 가지면 안 된다")

    def test_list_reads_the_other_office_without_creating_files_there(self):
        entries = self.site.list_files(self.site.root / "scenes")
        self.assertEqual(list(entries), ["컷.txt"])
        self.assertTrue(entries["컷.txt"].regular)
        self.assertEqual(entries["컷.txt"].size, 5)
        self.assertEqual(self.ftp.files, {})
        self.assertEqual(self.site.display(self.site.root / "scenes"), str(self.gwangju / "scenes"))

    def test_unanswered_peer_is_a_waiting_state(self):
        with patch("filetransfer.remote_site.exchange_request", side_effect=relay.PeerUnavailable("없음")):
            with self.assertRaises(PeerWaiting):
                self.site.list_files(self.site.root)

    def test_unexpected_ftp_errors_become_screen_errors_not_crashes(self):
        for failure in (relay.error_perm("550 denied"), relay.error_temp("421 bye"), EOFError()):
            with patch("filetransfer.remote_site.exchange_request", side_effect=failure):
                with self.assertRaises(OSError):
                    self.site.list_files(self.site.root)

    def test_missing_other_office_folder_reads_as_absent(self):
        with self.assertRaises(FileNotFoundError):
            self.site.list_files(self.site.root / "없는폴더")

    def test_pull_goes_through_plan_and_signed_download(self):
        plan = self.site.plan(self.seoul, ["scenes/컷.txt"], "all")
        self.assertEqual([str(item.relative) for item in plan], [str(Path("scenes") / "컷.txt")])
        results = self.site.execute(self.seoul, plan)
        self.assertEqual(results[0][1].status, "성공")
        self.assertEqual((self.seoul / "scenes" / "컷.txt").read_bytes(), b"hello")
        self.assertEqual((self.gwangju / "scenes" / "컷.txt").read_bytes(), b"hello")

    def test_pull_from_a_viewed_subfolder_uses_the_folder_on_the_other_pc(self):
        deep = self.gwangju / "episode" / "기획"
        (deep / "170 변경된 미션").mkdir(parents=True)
        (deep / "170 변경된 미션" / "안.txt").write_bytes(b"inside")
        (deep / "보드.txt").write_bytes(b"board")
        target = self.seoul / "episode" / "기획"
        target.mkdir(parents=True)
        plan = self.site.plan(target, ["170 변경된 미션", "보드.txt"], "all", "episode/기획")
        self.assertEqual({str(item.relative) for item in plan},
                         {str(Path("170 변경된 미션") / "안.txt"), "보드.txt"})
        self.assertTrue(all(item.result is None and item.source is not None for item in plan))
        results = self.site.execute(target, plan)
        self.assertEqual({result.status for _, result in results}, {"성공"})
        self.assertEqual((target / "170 변경된 미션" / "안.txt").read_bytes(), b"inside")

    def test_pull_of_a_nested_selection_keeps_the_viewed_folder(self):
        deep = self.gwangju / "episode"
        (deep / "sub").mkdir(parents=True)
        (deep / "sub" / "x.txt").write_bytes(b"x")
        target = self.seoul / "episode"
        (target / "sub").mkdir(parents=True)
        plan = self.site.plan(target, ["sub/x.txt"], "all", "episode")
        self.assertEqual([str(item.relative) for item in plan], [str(Path("sub") / "x.txt")])
        self.assertEqual(plan[0].source_path, "episode/sub/x.txt")

    def test_tree_lists_everything_below_folders_and_reports_what_it_could_not_read(self):
        (self.gwangju / "a" / "b").mkdir(parents=True)
        (self.gwangju / "a" / "b" / "x.txt").write_bytes(b"x")
        (self.gwangju / "a" / "b" / "y.txt").write_bytes(b"y")
        (self.gwangju / "empty").mkdir()
        known, unknown = self.site.tree(".", ["a", "empty"])
        self.assertEqual(set(known), {"a/b/x.txt", "a/b/y.txt", "empty"})
        self.assertTrue(known["empty"].directory)
        self.assertEqual(unknown, set())
        with patch("filetransfer.remote_site.MAX_TREE_ITEMS", 1), patch("filetransfer.remote_copy.MANIFEST_PAGE", 2):
            known, unknown = self.site.tree(".", ["a", "empty"])
        self.assertEqual(unknown, {"a", "empty"})   # 상한을 넘으면 남은 폴더는 확인하지 않은 것으로 둔다
        self.assertEqual(len(known), 2)

    def test_items_inside_a_folder_that_does_not_exist_yet_can_be_planned_and_received(self):
        deep = self.gwangju / "episode" / "170 변경된 미션" / "하위"
        deep.mkdir(parents=True)
        (deep / "안.txt").write_bytes(b"inside")
        (self.gwangju / "episode" / "170 변경된 미션" / "직속.txt").write_bytes(b"direct")
        target = self.seoul / "episode"
        target.mkdir(parents=True)
        plan = self.site.plan(target, ["170 변경된 미션/직속.txt", "170 변경된 미션/하위"], "all", "episode")
        self.assertEqual({str(item.relative) for item in plan},
                         {str(Path("170 변경된 미션") / "직속.txt"), str(Path("170 변경된 미션") / "하위" / "안.txt")})
        self.assertFalse((target / "170 변경된 미션").exists())     # 승인 전에는 만들지 않는다
        results = self.site.execute(target, plan)
        self.assertEqual({result.status for _, result in results}, {"성공"})
        self.assertEqual((target / "170 변경된 미션" / "하위" / "안.txt").read_bytes(), b"inside")

    def test_existing_file_without_history_is_held_until_confirmed(self):
        (self.seoul / "scenes" / "컷.txt").write_bytes(b"seoul edit")
        plan = self.site.plan(self.seoul, ["scenes/컷.txt"], "all")
        with patch("filetransfer.remote_site.baseline_path", return_value=self.root / "base.sqlite3"):
            held = self.site.execute(self.seoul, plan)[0][1]
            self.assertEqual(held.status, "보류")
            self.assertEqual((self.seoul / "scenes" / "컷.txt").read_bytes(), b"seoul edit")
            plan = self.site.plan(self.seoul, ["scenes/컷.txt"], "all")
            done = self.site.execute(self.seoul, plan, allow_unknown=True)[0][1]
        self.assertEqual(done.status, "성공")
        self.assertEqual((self.seoul / "scenes" / "컷.txt").read_bytes(), b"hello")

    def test_source_files_are_never_changed(self):
        before = (self.gwangju / "scenes" / "컷.txt").read_bytes()
        plan = self.site.plan(self.seoul, ["scenes/컷.txt"], "all")
        self.site.execute(self.seoul, plan)
        self.assertEqual((self.gwangju / "scenes" / "컷.txt").read_bytes(), before)
        self.assertEqual(sorted(p.name for p in (self.gwangju / "scenes").iterdir()), ["컷.txt"])

    def test_progress_and_results_are_reported_per_file(self):
        seen = []
        plan = self.site.plan(self.seoul, ["scenes/컷.txt"], "all")
        self.site.execute(self.seoul, plan, progress=lambda done, total: seen.append((done, total)),
                          on_result=seen.append, on_start=seen.append)
        self.assertEqual(seen[0][1:], (1, 1))
        self.assertEqual(seen[1], (5, 5))
        self.assertIsInstance(seen[2][1], TransferResult)


class LargeFolderTests(RemoteBase):
    """Folders larger than one request: split into pages and batches, never silently cut short."""

    def many(self, count=25):
        folder = self.gwangju / "frames"
        folder.mkdir()
        for number in range(count):
            (folder / f"컷_{number:04d}.png").write_bytes(b"x" * (number + 1))
        return folder

    def counting(self):
        calls = []
        original = self.site.exchange

        def counted(action, **fields):
            calls.append((action, fields))
            return original(action, **fields)

        self.site.exchange = counted
        return calls

    def test_a_listing_longer_than_one_page_is_gathered_completely(self):
        self.many(25)
        calls = self.counting()
        with patch("filetransfer.remote_copy.LIST_PAGE", 10):
            entries = self.site.list_files(self.site.root / "frames")
        self.assertEqual(len(entries), 25)
        self.assertEqual(sorted(entries), [f"컷_{n:04d}.png" for n in range(25)])
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(fields.get("page") for _, fields in calls))

    def test_a_listing_over_the_overall_cap_is_an_error_not_a_short_list(self):
        self.many(25)
        with patch("filetransfer.remote_copy.LIST_PAGE", 10), patch("filetransfer.remote_site.MAX_FOLDER_ENTRIES", 15):
            with self.assertRaises(RemoteError):
                self.site.list_files(self.site.root / "frames")
        self.assertNotIn("frames", self.site.listings)

    def test_a_plan_larger_than_one_page_covers_every_file_once(self):
        folder = self.many(23)
        (folder / "sub" / "deep").mkdir(parents=True)
        for number in range(9):
            (folder / "sub" / "deep" / f"d{number}.txt").write_bytes(b"d")
        (folder / "empty").mkdir()
        target = self.seoul / "frames"
        target.mkdir()
        calls = self.counting()
        with patch("filetransfer.remote_copy.MANIFEST_PAGE", 7):
            plan = self.site.plan(self.seoul, ["frames"], "all")
        manifests = [fields for action, fields in calls if action == "manifest"]
        self.assertGreater(len(manifests), 3)
        expected = {str(Path("frames") / f"컷_{n:04d}.png") for n in range(23)}
        expected |= {str(Path("frames") / "sub" / "deep" / f"d{n}.txt") for n in range(9)}
        expected.add(str(Path("frames") / "empty"))
        paths = [str(item.relative) for item in plan]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(set(paths), expected)
        self.assertTrue(all(item.result is None for item in plan))

    def test_every_resume_point_continues_exactly_where_the_page_ended(self):
        from filetransfer.remote_copy import manifest_walk
        folder = self.many(6)
        (folder / "sub" / "deep").mkdir(parents=True)
        (folder / "sub" / "deep" / "a.txt").write_bytes(b"a")
        (folder / "sub" / "b.txt").write_bytes(b"b")
        (folder / "empty").mkdir()
        everything = [path for path, _ in manifest_walk(self.gwangju, Path(), ["frames"], None)]
        self.assertGreater(len(everything), 8)
        for index, path in enumerate(everything):
            resumed = [item for item, _ in manifest_walk(self.gwangju, Path(), ["frames"], Path(path))]
            self.assertEqual(resumed, everything[index + 1:], path)

    def test_more_than_256_selected_names_are_split_into_requests(self):
        folder = self.many(10)
        calls = self.counting()
        names = [f"컷_{n:04d}.png" for n in range(10)]
        with patch("filetransfer.remote_copy.MAX_NAMES_PER_REQUEST", 3):
            plan = self.site.plan(self.seoul / "frames" if (self.seoul / "frames").mkdir() is None else None, names, "all", "frames")
        manifests = [fields for action, fields in calls if action == "manifest"]
        self.assertEqual([len(fields["names"]) for fields in manifests], [3, 3, 3, 1])
        self.assertEqual(len(plan), 10)

    def test_a_plan_over_the_total_limit_is_refused_whole(self):
        self.many(12)
        (self.seoul / "frames").mkdir()
        with patch("filetransfer.remote_copy.MAX_PLAN_ITEMS", 5):
            with self.assertRaises(ValueError):
                self.site.plan(self.seoul, ["frames"], "all")

    def test_requests_without_paging_keep_the_old_behaviour_and_limits(self):
        self.many(5)
        reply = self.site.exchange("list", folder="frames")
        self.assertEqual(len(reply["rows"]), 5)
        self.assertNotIn("next", reply)
        bad = relay.encode({"id": "seoul-" + "a" * 32, "time": __import__("time").time(), "action": "list",
                            "folder": "frames", "page": True, "after": ["x"]}, self.key)
        with self.assertLogs("filetransfer.security"):
            self.assertIsNone(relay.make_reply(self.gwangju, "seoul-" + "a" * 32, bad, self.key))

    def test_a_cursor_outside_the_selected_folder_is_rejected(self):
        self.many(3)
        with self.assertRaises(ValueError):
            self.site.exchange("manifest", folder="frames", names=["x"], page=True, after="other/file.txt")


class BundleBase(RemoteBase):
    def setUp(self):
        super().setUp()
        self.db = self.root / "gwangju.sqlite3"
        self.ftp.offices = {"gwangju": (self.gwangju, self.db)}
        self.baseline = patch("filetransfer.remote_site.baseline_path", return_value=self.root / "seoul.sqlite3")
        self.baseline.start()
        self.addCleanup(self.baseline.stop)
        self.calls = []
        original = self.site.exchange

        def counted(action, **fields):
            self.calls.append(action)
            return original(action, **fields)

        self.site.exchange = counted

    def make(self, count, folder="frames", size=40):
        base = self.gwangju / folder
        base.mkdir(parents=True, exist_ok=True)
        for number in range(count):
            (base / f"컷_{number:04d}.png").write_bytes(bytes([number % 251]) * (size + number))
        (self.seoul / folder).mkdir(parents=True, exist_ok=True)
        return base

    def pull(self, names=("frames",), **options):
        plan = self.site.plan(self.seoul, list(names), "all")
        return plan, self.site.execute(self.seoul, plan, **options)


class BundleTests(BundleBase):
    """Small files travel together; every file is still checked, conflict-tested and published alone."""

    def test_many_small_files_need_a_few_requests_not_three_per_file(self):
        base = self.make(120)
        plan, results = self.pull()
        self.assertEqual({result.status for _, result in results}, {"성공"})
        self.assertEqual(len(results), 120)
        for number in range(120):
            copied = self.seoul / "frames" / f"컷_{number:04d}.png"
            self.assertEqual(copied.read_bytes(), (base / copied.name).read_bytes())
            self.assertEqual(copied.stat().st_mtime_ns, (base / copied.name).stat().st_mtime_ns)
        self.assertEqual(self.calls.count("fetchmany"), 1)
        self.assertEqual(self.calls.count("receiptmany"), 1)
        for single in ("fetch", "verify", "receipt"):
            self.assertNotIn(single, self.calls)
        self.assertEqual(self.ftp.files, {})
        self.assertEqual(sorted(path.name for path in (self.seoul / "frames").iterdir()), sorted(path.name for path in base.iterdir()))

    def test_bundles_are_cut_by_count_and_by_size_and_big_files_go_alone(self):
        base = self.make(25)
        (base / "big.bin").write_bytes(b"B" * 500)
        with (patch("filetransfer.remote_copy.MAX_BUNDLE_ITEMS", 10), patch("filetransfer.remote_copy.SMALL_FILE_BYTES", 100)):
            plan, results = self.pull()
        self.assertEqual({result.status for _, result in results}, {"성공"})
        self.assertEqual(self.calls.count("fetchmany"), 3)   # 25 small files, at most 10 each
        self.assertEqual(self.calls.count("fetch"), 1)       # the 500-byte file is received alone
        self.assertEqual((self.seoul / "frames" / "big.bin").read_bytes(), b"B" * 500)

    def test_subfolders_and_empty_folders_are_kept(self):
        base = self.make(6)
        (base / "sub" / "deep").mkdir(parents=True)
        (base / "sub" / "deep" / "x.txt").write_bytes(b"deep")
        (base / "empty").mkdir()
        plan, results = self.pull()
        self.assertEqual({result.status for _, result in results}, {"성공"})
        self.assertEqual((self.seoul / "frames" / "sub" / "deep" / "x.txt").read_bytes(), b"deep")
        self.assertTrue((self.seoul / "frames" / "empty").is_dir())

    def test_a_file_changed_after_the_plan_is_held_and_the_rest_arrive(self):
        base = self.make(12)
        plan = self.site.plan(self.seoul, ["frames"], "all")
        (base / "컷_0003.png").write_bytes(b"changed after approval")
        (base / "컷_0005.png").unlink()
        results = dict(self.site.execute(self.seoul, plan))
        statuses = {str(path.name): result.status for path, result in results.items()}
        self.assertEqual(statuses["컷_0003.png"], "보류")
        self.assertEqual(statuses["컷_0005.png"], "보류")
        self.assertEqual(sum(status == "성공" for status in statuses.values()), 10)
        self.assertFalse((self.seoul / "frames" / "컷_0003.png").exists())
        self.assertFalse((self.seoul / "frames" / "컷_0005.png").exists())

    def test_existing_target_without_history_is_held_per_file_not_per_bundle(self):
        self.make(8)
        (self.seoul / "frames" / "컷_0002.png").write_bytes(b"seoul version")
        plan, results = self.pull()
        statuses = {path.name: result.status for path, result in results}
        self.assertEqual(statuses["컷_0002.png"], "보류")
        self.assertEqual(sum(status == "성공" for status in statuses.values()), 7)
        self.assertEqual((self.seoul / "frames" / "컷_0002.png").read_bytes(), b"seoul version")

    def test_one_tampered_file_fails_alone(self):
        self.make(10, size=50)
        original = bytes([3]) * 53

        def tamper(body):
            return body.replace(original, bytes([9]) * 53, 1)

        self.ftp.on_payload = tamper
        plan, results = self.pull()
        statuses = {path.name: result.status for path, result in results}
        self.assertEqual(statuses["컷_0003.png"], "실패")
        self.assertEqual(sum(status == "성공" for status in statuses.values()), 9)
        self.assertFalse((self.seoul / "frames" / "컷_0003.png").exists())

    def test_a_cut_short_bundle_publishes_nothing_and_leaves_no_temp_files(self):
        self.make(10)
        self.ftp.on_payload = lambda body: body[: len(body) // 2]
        plan, results = self.pull()
        self.assertNotIn("성공", {result.status for _, result in results})
        self.assertEqual(sorted((self.seoul / "frames").iterdir()), [])

    def test_a_cancelled_bundle_is_held_and_cleaned_up(self):
        self.make(10)
        plan = self.site.plan(self.seoul, ["frames"], "all")
        self.site.cancel.set()
        results = self.site.execute(self.seoul, plan)
        self.assertEqual({result.status for _, result in results}, {"보류"})
        self.assertEqual(sorted((self.seoul / "frames").iterdir()), [])

    def test_a_malicious_bundle_request_is_refused(self):
        from filetransfer.remote_copy import respond
        self.make(2)
        state = [5, 1, 1, 1, 1, 0o100644, 0]
        for items in ([["../outside.txt", state]], [["C:/Windows/x", state]], [["frames/a", [5, 1, 1, 1, 1, 0o040755, 0]]],
                      [["frames/a", state]] * 300, []):
            with self.assertRaises(ValueError):
                respond(self.gwangju, {"action": "fetchmany", "folder": ".", "items": items}, lambda reader, callback: None)

    def test_progress_counts_files_and_bytes(self):
        self.make(30)
        seen = []
        plan, results = self.pull(progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(seen[-1][0], seen[-1][1])
        self.assertTrue(all(a[0] <= b[0] for a, b in zip(seen, seen[1:])))

    def test_the_other_office_learns_the_copies_for_later_conflict_checks(self):
        self.make(5)
        self.pull()
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM copies").fetchone()[0], 5)


class JunkFileTests(RemoteBase):
    """Operating-system view files are neither listed nor transferred, on either side."""

    def test_thumbs_db_and_friends_are_not_listed_or_planned(self):
        folder = self.gwangju / "frames"
        folder.mkdir()
        (folder / "a.png").write_bytes(b"a")
        for junk in ("Thumbs.db", "desktop.ini", ".DS_Store", "._a.png", "ehthumbs.db"):
            (folder / junk).write_bytes(b"junk")
        self.assertEqual(list(self.site.list_files(self.site.root / "frames")), ["a.png"])
        (self.seoul / "frames").mkdir()
        plan = self.site.plan(self.seoul, ["frames"], "all")
        self.assertEqual([str(item.relative) for item in plan], [str(Path("frames") / "a.png")])

    def test_the_filter_scan_reads_a_large_folder_to_the_end_and_can_be_stopped(self):
        for number in range(30):
            folder = self.gwangju / f"f{number:02d}"
            folder.mkdir()
            for frame in range(10):
                (folder / f"x{frame}.png").write_bytes(b"x")
        names = [f"f{number:02d}" for number in range(30)]
        with patch("filetransfer.remote_copy.MANIFEST_PAGE", 25):
            known, unknown = self.site.tree(".", names)
            self.assertEqual((len(known), unknown), (300, set()))

            stop, original, calls = Event(), self.site.exchange, []

            def stop_after_two(action, **fields):
                calls.append(action)
                if len(calls) == 2:
                    stop.set()
                return original(action, **fields)

            self.site.exchange = stop_after_two
            known, unknown = self.site.tree(".", names, stop)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(known), 50)
        self.assertEqual(unknown, set(names[4:]))   # 50개를 읽었다: 앞 폴더는 확인했고 나머지는 모름

    def test_a_slow_drive_answers_in_short_pages_instead_of_timing_out(self):
        for number in range(6):
            (self.gwangju / "slow" / f"d{number}").mkdir(parents=True)
            (self.gwangju / "slow" / f"d{number}" / "a.png").write_bytes(b"x")
        calls, original = [], self.site.exchange
        self.site.exchange = lambda action, **fields: (calls.append(action), original(action, **fields))[1]
        with patch("filetransfer.remote_copy.PAGE_SECONDS", 0):   # 한 항목을 읽을 때마다 시간이 다 된 상황
            entries = self.site.list_files(self.site.root / "slow")
            plan = self.site.plan(self.seoul, ["slow"], "all")
        self.assertEqual(len(entries), 6)
        self.assertEqual(sorted(item.source_path for item in plan), [f"slow/d{n}/a.png" for n in range(6)])
        self.assertEqual((calls.count("list"), calls.count("manifest")), (6, 6))


class ApprovalAndControlTests(BundleBase):
    """An overwrite the user chose is applied to files with no transfer history; pause and stop act between bundles."""

    def existing(self, count=12):
        self.make(count)
        for number in range(count):
            (self.seoul / "frames" / f"컷_{number:04d}.png").write_bytes(b"old on this pc")

    def test_chosen_overwrite_replaces_files_without_history(self):
        self.existing()
        plan = self.site.plan(self.seoul, ["frames"], "all")
        held = self.site.execute(self.seoul, plan)
        self.assertEqual({result.status for _, result in held}, {"보류"})
        plan = self.site.plan(self.seoul, ["frames"], "all")
        done = self.site.execute(self.seoul, plan, allow_unknown=True)
        self.assertEqual({result.status for _, result in done}, {"성공"})
        self.assertEqual((self.seoul / "frames" / "컷_0003.png").read_bytes(), bytes([3]) * 43)

    def test_holding_for_no_history_does_not_read_the_target_files(self):
        self.existing()
        plan = self.site.plan(self.seoul, ["frames"], "all")
        with patch("filetransfer.remote_copy.file_digest", side_effect=AssertionError("target was read")):
            results = self.site.execute(self.seoul, plan)
        self.assertEqual({result.status for _, result in results}, {"보류"})

    def test_a_file_changed_here_after_the_last_copy_is_still_held_even_when_overwriting(self):
        self.make(3)
        self.pull()
        (self.seoul / "frames" / "컷_0001.png").write_bytes(b"edited here after the copy")
        plan = self.site.plan(self.seoul, ["frames"], "all")
        results = {path.name: result.status for path, result in self.site.execute(self.seoul, plan, allow_unknown=True)}
        self.assertEqual(results["컷_0001.png"], "보류")
        self.assertEqual((self.seoul / "frames" / "컷_0001.png").read_bytes(), b"edited here after the copy")

    def test_stop_finishes_the_current_bundle_and_holds_the_rest(self):
        self.make(30)
        control = TransferControl()
        plan = self.site.plan(self.seoul, ["frames"], "all")
        with patch("filetransfer.remote_copy.MAX_BUNDLE_ITEMS", 10):
            results = self.site.execute(self.seoul, plan, control=control,
                                        on_result=lambda entry: control.stopped.set())
        statuses = [result.status for _, result in results]
        self.assertEqual(statuses.count("성공"), 10)
        self.assertEqual(statuses.count("보류"), 20)
        self.assertEqual(len(list((self.seoul / "frames").iterdir())), 10)

    def test_pause_waits_between_bundles_until_resumed(self):
        from threading import Thread
        self.make(20)
        control = TransferControl()
        control.paused.set()
        plan = self.site.plan(self.seoul, ["frames"], "all")
        outcome = []
        worker = Thread(target=lambda: outcome.extend(self.site.execute(self.seoul, plan, control=control)))
        worker.start()
        worker.join(0.5)
        self.assertTrue(worker.is_alive())
        self.assertEqual(list((self.seoul / "frames").iterdir()), [])
        control.paused.clear()
        worker.join(30)
        self.assertEqual({result.status for _, result in outcome}, {"성공"})

    def test_stop_during_planning_raises_instead_of_returning_a_partial_plan(self):
        self.make(5)
        control = TransferControl()
        control.stopped.set()
        with self.assertRaises(Stopped):
            self.site.plan(self.seoul, ["frames"], "all", control=control)


class RelayLinkTests(unittest.TestCase):
    def setUp(self):
        self.ftp = FakeFTPS(Path("."), bytes(range(32)))
        self.opened = 0

        def make(*_args):
            self.opened += 1
            return nullcontext(self.ftp)

        patcher = patch.object(relay, "connect", side_effect=make)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.link = relay.RelayLink(SimpleNamespace(), "", "test")

    def test_one_connection_serves_many_steps(self):
        for _ in range(5):
            with self.link.session() as ftp:
                self.assertIs(ftp, self.ftp)
        self.assertEqual(self.opened, 1)

    def test_idle_connection_is_checked_and_replaced_only_when_dead(self):
        with self.link.session():
            pass
        self.link.last_used -= relay.LIVENESS_AFTER + 1
        with self.link.session():
            pass
        self.assertEqual(self.opened, 1)
        self.link.last_used -= relay.LIVENESS_AFTER + 1
        with patch.object(self.ftp, "voidcmd", side_effect=EOFError()):
            with self.link.session():
                pass
        self.assertEqual(self.opened, 2)

    def test_connection_is_dropped_after_an_error_but_kept_after_a_clean_failure(self):
        with self.link.session():
            pass
        with self.assertRaises(ValueError):
            with self.link.session():
                raise relay.CleanFailure(ValueError("거부된 응답"))
        with self.link.session():
            pass
        self.assertEqual(self.opened, 1)
        with self.assertRaises(OSError):
            with self.link.session():
                raise OSError("끊김")
        with self.link.session():
            pass
        self.assertEqual(self.opened, 2)

    def test_two_threads_never_share_the_connection_at_once(self):
        from threading import Thread
        inside, overlap = [0], []

        def use():
            for _ in range(20):
                with self.link.session():
                    inside[0] += 1
                    if inside[0] > 1:
                        overlap.append(True)
                    inside[0] -= 1

        threads = [Thread(target=use) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(overlap, [])

    def test_close_is_idempotent_and_the_next_use_reconnects(self):
        with self.link.session():
            pass
        self.link.close()
        self.link.close()
        with self.link.session():
            pass
        self.assertEqual(self.opened, 2)

    def test_exchanges_reuse_the_kept_connection(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.ftp.root = Path(sandbox.name)
        settings = SimpleNamespace(office="seoul")
        for _ in range(3):
            relay.exchange_request(settings, "", self.ftp.key, "list", folder=".", link=self.link)
        self.assertEqual(self.opened, 1)
        self.assertEqual(self.ftp.files, {})

    def test_polling_is_quick_only_while_in_use(self):
        self.assertEqual(relay.next_poll(100, 0), relay.IDLE_POLL)
        self.assertEqual(relay.next_poll(100, 160), relay.ACTIVE_POLL)
        self.assertEqual(relay.next_poll(161, 160), relay.IDLE_POLL)
        self.assertTrue(3 <= relay.IDLE_POLL <= 5 and relay.ACTIVE_POLL == 1 and relay.ACTIVE_WINDOW == 60)


class SequenceTests(RemoteBase):
    """The work drive opens only the sequence paths, and cuts are compared as whole folders."""

    def setUp(self):
        super().setUp()
        self.drive_src = self.gwangju
        self.drive_dst = self.seoul
        self.ftp.drive = self.drive_src
        self.ftp.offices = {"gwangju": (self.gwangju, self.root / "g.sqlite3")}
        self.settings.drive = self.drive_dst
        self.site = RemoteSite(self.settings, "", self.key, Event(), area="drive")
        self.patch = patch("filetransfer.remote_site.baseline_path", return_value=self.root / "s.sqlite3")
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def png(self, root, project, episode, cut, name, data=b"x", when=None):
        folder = root / project / "shots" / episode / cut / "lgt" / "pub" / "nuke" / "png"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(data)
        if when:
            os.utime(path, ns=(when, when))
        return path

    def build(self):
        w = 1_700_000_000_000_000_000
        for n in range(4):
            self.png(self.drive_src, "demo", "020", "0010", f"f{n}.png", b"a", w)
            self.png(self.drive_dst, "demo", "020", "0010", f"f{n}.png", b"a", w)          # 같음
        for n in range(3):
            self.png(self.drive_src, "demo", "020", "0020", f"f{n}.png", b"new!", w)
        self.png(self.drive_dst, "demo", "020", "0020", "f0.png", b"old", w)               # 다름(변경 1, 신규 2)
        self.png(self.drive_dst, "demo", "020", "0020", "stale.png", b"s", w)              # 서울에만
        self.png(self.drive_src, "demo", "020", "0110", "g0.png", b"g")                    # 서울에 없음
        (self.drive_src / "demo" / "shots" / "020" / "0030").mkdir()                       # png 폴더 없는 컷
        (self.drive_src / "secret").mkdir(); (self.drive_src / "secret" / "x.txt").write_bytes(b"no")
        (self.drive_src / "demo" / "docs").mkdir(); (self.drive_src / "demo" / "docs" / "y.txt").write_bytes(b"no")
        (self.drive_src / "demo" / "shots" / "020" / "0010" / "anim").mkdir()
        (self.drive_src / "demo" / "shots" / "020" / "0010" / "anim" / "z.ma").write_bytes(b"no")

    def test_only_projects_with_shots_or_editorial_are_listed_and_names_only(self):
        self.build()
        from filetransfer import sequence_sync as sync
        self.assertEqual(sync.project_list(self.site), ["demo"])
        self.assertEqual(sync.episode_list(self.site, "demo", "render"), ["020"])
        self.assertEqual(sync.cut_list(self.site, "demo", "020"), ["0010", "0020", "0030", "0110"])

    def test_paths_outside_the_rules_are_refused_by_the_providing_side(self):
        from filetransfer import sequence as rules
        self.build()
        self.assertEqual(self.site.exchange("list", folder="secret", page=True)["rows"], [])   # 프로젝트가 아니면 보일 것이 없다
        for folder in ("demo/docs", "demo/shots/020/0010", "demo/shots/020/0010/anim", "demo/shots/020/0010/lgt"):
            with self.assertRaises(ValueError):
                self.site.exchange("list", folder=folder, page=True)
        with self.assertRaises(ValueError):
            self.site.exchange("fetch", folder="demo/docs/y.txt", state={"size": 2, "modified_ns": 1, "created_or_changed_ns": 1,
                                                                        "device": 0, "inode": 0, "mode": 0o100644, "reparse": False})
        self.assertFalse(rules.allowed_file(("demo", "shots", "020", "0010", "anim", "z.ma")))
        self.assertFalse(rules.allowed_file(("demo", "shots", "020", "0010", "lgt", "pub", "nuke", "png", "a.exr")))
        self.assertFalse(rules.allowed_file(("demo", "shots", "020", "..", "lgt", "pub", "nuke", "png", "a.png")))
        self.assertTrue(rules.allowed_file(("demo", "shots", "020", "0010", "lgt", "pub", "nuke", "png", "a.PNG")))
        self.assertTrue(rules.allowed_file(("demo", "editorial", "mov", "epi_020", "04_render", "a.mp4")))
        self.assertTrue(rules.allowed_file(("demo", "editorial", "mov", "020", "a.mp4")))
        self.assertFalse(rules.allowed_file(("demo", "editorial", "mov", "020", "04_render", "a.mp4")))
        self.assertFalse(rules.allowed_file(("demo", "editorial", "mov", "epi_020", "work", "a.mp4")))

    def test_the_drive_area_is_closed_when_the_providing_side_has_no_drive_configured(self):
        self.build()
        self.ftp.drive = None
        with self.assertRaises(ValueError):
            self.site.exchange("list", folder=".", page=True)

    def test_a_cut_is_different_when_any_frame_differs(self):
        self.build()
        from filetransfer import sequence_sync as sync
        cuts = {cut.name: cut for cut in sync.compare_render(self.site, self.drive_dst, "demo", "020",
                                                            ["0010", "0020", "0030", "0110"])}
        self.assertEqual(cuts["0010"].status, "same")
        self.assertEqual((cuts["0020"].status, cuts["0020"].new, cuts["0020"].changed, cuts["0020"].extra), ("diff", 2, 1, 1))
        self.assertEqual((cuts["0110"].status, cuts["0110"].target_count, cuts["0110"].new), ("miss", None, 1))
        self.assertEqual(cuts["0030"].source_count, 0)
        self.assertEqual(cuts["0020"].bytes_to_copy, 12)     # three 4-byte frames: 2 new + 1 changed

    def test_importing_a_cut_creates_the_whole_path_and_copies_only_png_frames(self):
        self.build()
        names = ["0110"]
        target_root = self.drive_dst / "demo" / "shots" / "020"
        plan = self.site.plan(target_root, names, "all", "demo/shots/020")
        self.assertFalse((self.drive_dst / "demo" / "shots" / "020" / "0110").exists())   # 승인 전에는 아무것도 만들지 않는다
        results = self.site.execute(target_root, plan)
        self.assertEqual({result.status for _, result in results}, {"성공"})
        copied = target_root / "0110" / "lgt" / "pub" / "nuke" / "png" / "g0.png"
        self.assertEqual(copied.read_bytes(), b"g")
        self.assertFalse((target_root / "0010" / "anim").exists())

    def test_the_receiving_side_rejects_a_plan_outside_the_rules(self):
        self.build()
        with self.assertRaises(ValueError):
            self.site.prepare_target(self.drive_dst / "demo" / "docs")
        with self.assertRaises(ValueError):
            self.site.prepare_target(self.drive_dst / "demo" / "shots")
        with self.assertRaises(ValueError):
            self.site.prepare_target(self.drive_dst / ".." / "elsewhere")

    def test_edit_videos_are_listed_and_compared(self):
        render = self.drive_src / "demo" / "editorial" / "mov" / "epi_020" / "04_render"
        render.mkdir(parents=True)
        (render / "a.mov").write_bytes(b"1"); (render / "b.mp4").write_bytes(b"22"); (render / "notes.txt").write_bytes(b"no")
        from filetransfer import sequence_sync as sync
        self.assertEqual(sync.episode_list(self.site, "demo", "edit"), ["epi_020"])
        rows = sync.compare_edit(self.site, self.drive_dst, "demo", "epi_020")
        self.assertEqual([(name, status) for name, _, status, _ in rows], [("a.mov", "miss"), ("b.mp4", "miss")])




if __name__ == "__main__":
    unittest.main()
