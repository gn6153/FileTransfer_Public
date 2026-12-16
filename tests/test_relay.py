from contextlib import nullcontext
from ftplib import error_perm
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch

from filetransfer import relay
from filetransfer.remote_copy import (
    execute_download, paired_snapshot, plan_download, recheck_download, record_peer_receipt, require_space,
)
from filetransfer.security import ReplayWindow


class FakeFTPS:
    def __init__(self, root, key):
        self.root = root
        self.key = key
        self.files = {}
        self.on_payload = lambda body: body
        self.auto_process = True
        self.offices = {}
        self.drive = None

    def record_receipt(self, root, database, request):
        from filetransfer.remote_copy import record_peer_receipts
        record = record_peer_receipts if request["action"] == "receiptmany" else record_peer_receipt
        if request.get("area") == "drive" and self.drive is not None:
            root = self.drive
        return record(root, self.key, request, database)

    def voidcmd(self, command):
        return "200 OK"

    def size(self, name):
        return len(self.files[name])

    def storbinary(self, command, stream, blocksize=8192, callback=None):
        blocks = []
        while block := stream.read(blocksize):
            blocks.append(block)
            if callback:
                callback(block)
        self.files[command.removeprefix("STOR ")] = b"".join(blocks)

    def rename(self, old, name):
        self.files[name] = self.files.pop(old)
        match = relay.REQUEST_NAME.fullmatch(name)
        if match and self.auto_process:
            if self.offices:
                for office, (root, database) in self.offices.items():
                    receipt = partial(self.record_receipt, root, database)
                    relay.process_office_requests(self, root, self.key, office, receipt=receipt, drive=self.drive)
            else:
                relay.process_request(self, self.root, self.key, name, match[1], drive=self.drive)

    def mlsd(self, facts):
        return [(name, {"type": "file", "modify": "20200101120000"}) for name in list(self.files)]

    def retrbinary(self, command, callback, blocksize=8192):
        name = command.removeprefix("RETR ")
        body = self.files[name]
        callback(self.on_payload(body) if name.startswith("data-") else body)

    def delete(self, name):
        if name not in self.files:
            raise error_perm("550 Not found")
        del self.files[name]


class RelayTests(TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.key = bytes(range(32))
        self.origin = self.root / "origin"
        self.target = self.root / "target"
        self.target.mkdir()
        (self.origin / "scenes").mkdir(parents=True)
        self.source_file = self.origin / "scenes" / "컷.txt"
        self.target_file = self.target / "scenes" / "컷.txt"
        self.source_file.write_bytes(b"hello")
        self.ftp = FakeFTPS(self.origin, self.key)
        self.network = patch.object(relay, "connect", return_value=nullcontext(self.ftp))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.exchange = partial(relay.exchange_request, None, "", self.key)
        self.db = self.root / "baseline.sqlite3"

    def test_round_trip_from_seoul_through_relay_to_gwangju(self):
        rows = relay.request_rows(None, "", self.key, "scenes")
        self.assertEqual([row[:2] for row in rows], [["컷.txt", False]])
        self.assertEqual(self.ftp.files, {})

    def test_worker_only_claims_requests_for_its_office(self):
        request_id = f"seoul-{'a' * 32}"
        name = f"request-{request_id}.json"
        self.ftp.auto_process = False
        self.ftp.files[name] = relay.encode(
            {"id": request_id, "time": time(), "folder": ".", "action": "list"}, self.key
        )
        relay.process_office_requests(self.ftp, self.origin, self.key, "gwangju")
        self.assertIn(name, self.ftp.files)
        seoul = self.target / "seoul.txt"
        seoul.write_text("local")
        relay.process_office_requests(self.ftp, self.target, self.key, "seoul")
        self.assertNotIn(name, self.ftp.files)
        reply = relay.decode(self.ftp.files[f"reply-{request_id}.json"], self.key)
        self.assertEqual([row[0] for row in reply["rows"]], [seoul.name])

    def add_request(self, token, *, folder=".", key=None, stamp=None, body=None):
        request_id = f"gwangju-{token * 32}"
        name = f"request-{request_id}.json"
        raw = relay.encode({"id": request_id, "time": time() if stamp is None else stamp,
                            "folder": folder}, self.key if key is None else key)
        self.ftp.files[name] = raw if body is None else body
        return name, request_id

    def test_oversized_and_invalid_requests_do_not_block_following_valid_request(self):
        self.ftp.auto_process = False
        oversized, _ = self.add_request("a", body=b"x" * (relay.REQUEST_LIMIT + 1))
        self.add_request("b", key=b"fake credential")
        self.add_request("c", stamp=time() - relay.TTL - 5)
        self.add_request("d", folder="../private-folder")
        self.add_request("e", body=b"{")
        _, valid = self.add_request("f")
        with self.assertLogs("filetransfer.security", "WARNING") as logs:
            relay.process_office_requests(self.ftp, self.origin, self.key, "gwangju")
        self.assertEqual([record.getMessage() for record in logs.records], [
            "oversized_request", "signature_mismatch", "request_expired", "path_denied", "malformed_request",
        ])
        self.assertNotIn(oversized, self.ftp.files)
        self.assertIn(f"reply-{valid}.json", self.ftp.files)

    def test_stream_extra_bytes_requires_new_connection_and_cleanup(self):
        self.ftp.auto_process = False
        name, request_id = self.add_request("a", body=b"x" * (relay.REQUEST_LIMIT + 1))
        with patch.object(self.ftp, "size", return_value=None), self.assertLogs("filetransfer.security"):
            with self.assertRaises(relay.InterruptedResponse) as failure:
                relay.process_request(self.ftp, self.origin, self.key, name, request_id)
        self.assertIn(f"working-{request_id}.json", failure.exception.artifacts)
        relay.delete_artifacts(self.ftp, failure.exception.artifacts)
        self.assertFalse(self.ftp.files)

    def test_replay_after_reply_cleanup_is_rejected_across_worker_restart(self):
        self.ftp.auto_process = False
        name, request_id = self.add_request("a")
        raw = self.ftp.files[name]
        path = self.root / "replay.sqlite3"
        relay.process_office_requests(self.ftp, self.origin, self.key, "gwangju", replay=ReplayWindow(path))
        self.assertIn(f"reply-{request_id}.json", self.ftp.files)
        self.ftp.delete(f"reply-{request_id}.json")
        self.ftp.files[name] = raw
        with self.assertLogs("filetransfer.security") as logs:
            relay.process_office_requests(self.ftp, self.origin, self.key, "gwangju", replay=ReplayWindow(path))
        self.assertIn("duplicate_request", logs.output[0])
        self.assertFalse(self.ftp.files)

    def test_replay_storage_fails_closed_at_limit(self):
        replay = ReplayWindow(self.root / "replay.sqlite3", maximum=1)
        self.assertIsNone(replay.claim("a", 10, 1))
        self.assertEqual(replay.claim("b", 20, 1), "replay_window_full")
        self.assertIsNone(replay.claim("b", 20, 11))

    def test_service_reconnects_with_backoff_and_reports_recovery(self):
        settings = SimpleNamespace(root=self.origin, mode="serve", office="gwangju")
        stop = Mock()
        stop.is_set.side_effect = (False, False, False, True)
        status = Mock()
        self.network.stop()
        with (patch.object(relay, "state_path", return_value=self.root / "replay.sqlite3"),
              patch.object(relay, "connect", side_effect=(OSError("hidden text"), EOFError(), nullcontext(self.ftp))),
              self.assertLogs("filetransfer.security") as logs):
            relay.serve(settings, "", self.key, stop, status)
        self.assertEqual(stop.wait.call_args_list, [call(3), call(6), call(relay.IDLE_POLL)])
        self.assertEqual([record.getMessage() for record in logs.records],
                         ["relay_connection_failed", "relay_connection_failed", "relay_reconnected"])
        self.assertIn("연결됨", status.call_args.args[0])

    def test_low_local_storage_does_not_start_fetch(self):
        with patch("filetransfer.remote_copy.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertLogs("filetransfer.security") as logs:
                with self.assertRaises(OSError):
                    require_space(self.target, 4)
            self.assertIn("local_disk_reserve", logs.output[0])
            with patch.object(self.ftp, "on_payload", side_effect=AssertionError("unexpected download")):
                [(_, result)] = self.copy()
        self.assertEqual(result.status, "실패")
        self.assertFalse(self.target_file.exists())

    def test_replaced_target_parent_is_not_used_for_publish_or_cleanup(self):
        self.copy()
        self.source_file.write_bytes(b"incoming")
        scope, plan = self.plan()
        previous_folder = self.target / "original-folder"

        def exchange(action, **fields):
            reply = self.exchange(action, **fields)
            if action == "verify":
                self.target_file.parent.rename(previous_folder)
                self.target_file.parent.mkdir()
                self.target_file.write_bytes(b"other folder")
            return reply

        with self.assertLogs("filetransfer.security") as logs:
            [(_, result)] = execute_download(exchange, self.db, "test", scope, self.target, plan)
        self.assertEqual(result.status, "보류")
        self.assertEqual(self.target_file.read_bytes(), b"other folder")
        self.assertEqual((previous_folder / self.target_file.name).read_bytes(), b"hello")
        self.assertIn("folder_identity_changed", "\n".join(logs.output))
        self.assertIn("local_cleanup_failed", "\n".join(logs.output))

    def test_bad_certificate_is_not_retried(self):
        settings = SimpleNamespace(root=self.origin, mode="serve", office="gwangju")
        stop = Mock()
        stop.is_set.return_value = False
        self.network.stop()
        with (patch.object(relay, "state_path", return_value=self.root / "replay.sqlite3"),
              patch.object(relay, "connect", side_effect=relay.ssl.SSLCertVerificationError()) as connection,
              self.assertLogs("filetransfer.security")):
            with self.assertRaises(relay.ssl.SSLCertVerificationError):
                relay.serve(settings, "", self.key, stop)
        self.assertEqual(connection.call_count, 1)
        stop.wait.assert_not_called()

    def test_listing_survives_non_utf8_names_in_the_relay_folder(self):
        artifact = "request-" + "a" * 32 + ".json"

        class Listing(relay.FTP_TLS):
            def __init__(self):
                self.encoding = "utf-8"

            def sendcmd(self, command):
                return "200 OK"

            def retrlines(self, command, callback):
                # 서버가 CP949 한글 이름을 그대로 보내는 경우. 이 바이트는 UTF-8로 읽을 수 없다.
                for raw in (f"type=file; {artifact}".encode(), "type=file; 한글.txt".encode("cp949")):
                    callback(raw.decode(self.encoding))

        ftp = Listing()
        self.assertEqual(relay.relay_entries(ftp, ["type"])[0], (artifact, {"type": "file"}))
        self.assertIn(artifact, relay.names_in(ftp))
        self.assertEqual(ftp.encoding, "utf-8")

    def test_both_offices_download_and_keep_conflict_history_when_direction_reverses(self):
        (self.target / "scenes").mkdir()
        seoul_db = self.root / "seoul.sqlite3"
        gwangju_db = self.root / "gwangju.sqlite3"
        self.ftp.offices = {"gwangju": (self.origin, gwangju_db), "seoul": (self.target, seoul_db)}
        seoul = partial(relay.exchange_request, SimpleNamespace(office="seoul"), "", self.key)
        gwangju = partial(relay.exchange_request, SimpleNamespace(office="gwangju"), "", self.key)

        def receive(exchange, root, database, filename):
            folder = root / "scenes"
            scope, plan = plan_download(exchange, "scenes", [filename], folder, "all")
            return execute_download(exchange, database, "test", scope, folder, plan,
                                    peer=(root, self.key))[0][1]

        self.assertEqual(receive(seoul, self.target, seoul_db, self.source_file.name).status, "성공")
        reverse_file = self.target / "scenes" / "seoul-only.txt"
        reverse_file.write_bytes(b"from seoul")
        self.assertEqual(receive(gwangju, self.origin, gwangju_db, reverse_file.name).status, "성공")
        self.assertEqual((self.origin / "scenes" / reverse_file.name).read_bytes(), b"from seoul")
        self.source_file.write_bytes(b"gwangju edit")
        self.target_file.write_bytes(b"seoul edit")
        conflict = receive(gwangju, self.origin, gwangju_db, self.source_file.name)
        self.assertEqual(conflict.status, "보류")
        self.assertIn("양쪽", conflict.reason)
        self.assertEqual(self.source_file.read_bytes(), b"gwangju edit")
        self.assertEqual(self.ftp.files, {})

    def test_send_click_rechecks_both_lists_without_downloading(self):
        folder = self.target / "scenes"
        folder.mkdir()
        self.target_file.write_bytes(b"seoul")
        removed = self.source_file.parent / "removed.txt"
        removed.write_bytes(b"before")
        before = paired_snapshot(self.exchange, "scenes", folder)
        removed.unlink()
        self.source_file.write_bytes(b"gwangju edited")
        self.target_file.write_bytes(b"seoul edited")
        added = folder / "new.txt"
        added.write_bytes(b"new")
        with patch.object(self.ftp, "on_payload", side_effect=AssertionError("download before approval")):
            _, changes, plan = recheck_download(self.exchange, "scenes", [self.source_file.name, removed.name],
                                                 folder, "all", before, "광주", "서울")
        self.assertIn(f"광주 · 삭제 · {removed.name}", changes)
        self.assertIn(f"광주 · 변경 · {self.source_file.name}", changes)
        self.assertIn(f"서울 · 변경 · {self.target_file.name}", changes)
        self.assertIn(f"서울 · 추가 · {added.name}", changes)
        self.assertTrue(any(item.result and item.result.status == "보류" for item in plan[1]))
        self.assertEqual(self.target_file.read_bytes(), b"seoul edited")

    def plan(self, policy="all", only=None):
        return plan_download(self.exchange, ".", ["scenes"], self.target, policy, only)

    def copy(self, prepared=None, allow_unknown=False):
        scope, plan = prepared or self.plan()
        results = execute_download(self.exchange, self.db, "test", scope, self.target, plan, allow_unknown)
        self.assertEqual(self.ftp.files, {})
        return results

    def test_download_preserves_relative_paths_then_tracks_both_side_conflicts(self):
        (self.origin / "scenes" / "empty").mkdir()
        untouched = self.target / "only-on-target.txt"
        untouched.write_bytes(b"keep")
        results = self.copy()
        self.assertEqual([item.status for _, item in results], ["성공", "성공"])
        self.assertTrue((self.target / "scenes" / "empty").is_dir())
        self.assertEqual(self.target_file.read_bytes(), b"hello")
        self.assertEqual(self.target_file.stat().st_mtime_ns, self.source_file.stat().st_mtime_ns)
        self.source_file.write_bytes(b"new from origin")
        results = self.copy()
        self.assertEqual(dict(results)["scenes/컷.txt"].status, "성공")
        self.target_file.write_bytes(b"seoul modified")
        self.source_file.write_bytes(b"gwangju modified")
        results = self.copy()
        self.assertEqual(dict(results)["scenes/컷.txt"].status, "보류")
        self.assertIn("양쪽", dict(results)["scenes/컷.txt"].reason)
        self.assertEqual(self.target_file.read_bytes(), b"seoul modified")
        self.assertEqual(untouched.read_bytes(), b"keep")

    def test_unknown_baseline_and_new_only_do_not_overwrite(self):
        self.target_file.parent.mkdir()
        self.target_file.write_bytes(b"existing")
        self.assertEqual(self.copy(self.plan("new"))[0][1].status, "건너뜀")
        self.assertEqual(self.copy()[0][1].status, "보류")
        self.assertEqual(self.target_file.read_bytes(), b"existing")
        self.assertEqual(self.copy(allow_unknown=True)[0][1].status, "성공")
        self.assertEqual(self.target_file.read_bytes(), b"hello")

    def test_disk_and_relay_data_are_preserved_or_cleaned_on_mid_transfer_changes(self):
        self.copy()
        for change, status in (("source", "보류"), ("target", "보류"), ("payload", "실패")):
            with self.subTest(change=change):
                self.target_file.write_bytes(b"hello")
                self.source_file.write_bytes(b"incoming")

                def mutate(body):
                    if change == "source":
                        self.source_file.unlink()
                    if change == "target":
                        self.target_file.write_bytes(b"new local edit")
                    return b"corrupt!" if change == "payload" else body

                self.ftp.on_payload = mutate
                self.assertEqual(self.copy()[0][1].status, status)
                expected = b"new local edit" if change == "target" else b"hello"
                self.assertEqual(self.target_file.read_bytes(), expected)
                self.assertEqual(list(self.target_file.parent.iterdir()), [self.target_file])

    def test_retry_reopens_only_failed_path(self):
        self.copy()
        (self.origin / "scenes" / "other.txt").write_bytes(b"do not retry other")
        self.source_file.write_bytes(b"retry content")
        results = self.copy(self.plan(only={"scenes/컷.txt"}))
        self.assertEqual([path for path, _ in results], ["scenes/컷.txt"])
        self.assertEqual(self.target_file.read_bytes(), b"retry content")
        self.assertFalse((self.target_file.parent / "other.txt").exists())

    def test_cancel_during_download_preserves_existing_target(self):
        self.copy()
        self.source_file.write_bytes(b"incoming")
        scope, plan = self.plan()
        cancel = Event()

        def cancel_on_payload(data):
            cancel.set()
            return data

        self.ftp.on_payload = cancel_on_payload
        exchange = partial(self.exchange, cancel=cancel)
        [(_, result)] = execute_download(exchange, self.db, "test", scope, self.target, plan)
        self.assertEqual(result.status, "보류")
        self.assertIn("중단", result.reason)
        self.assertEqual(self.target_file.read_bytes(), b"hello")
        self.assertEqual(self.ftp.files, {})

    def test_cleanup_removes_only_expired_generated_names(self):
        self.ftp.files = {"file.txt": b"keep", f"data-{'a' * 32}.bin": b"stale",
                          "reply-manual.json": b"keep"}
        relay.expire_artifacts(self.ftp, time())
        self.assertEqual(self.ftp.files, {"file.txt": b"keep", "reply-manual.json": b"keep"})

    def test_rejects_modified_expired_and_outside_requests(self):
        request = {"id": "id", "time": time(), "folder": "../outside"}
        data = relay.encode(request, self.key)
        reply = relay.decode(relay.make_reply(self.root, "id", data, self.key), self.key)
        self.assertIn("error", reply)
        self.assertIsNone(relay.make_reply(self.root, "id", data, b"another key"))
        request["time"] -= relay.TTL + 1
        self.assertIsNone(relay.make_reply(self.root, "id", relay.encode(request, self.key), self.key))
        for path in ("/absolute", "C:/absolute", ".. /outside", "folder\\outside"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                relay.folder_rows(self.root, path)

    def test_ftps_protects_control_and_data_connections(self):
        self.network.stop()
        settings = SimpleNamespace(ca_file=None, host="test.example", port=200,
                                   user="sample", remote="/relay")
        ftp = MagicMock()
        ftp.__enter__.return_value = ftp
        with patch.object(relay, "FTP_TLS", return_value=ftp) as constructor:
            with relay.connect(settings, "dummy"):
                pass
            context = constructor.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.minimum_version, relay.ssl.TLSVersion.TLSv1_2)
        self.assertEqual(ftp.method_calls, [
            call.connect("test.example", 200), call.auth(), call.login("sample", "dummy"),
            call.prot_p(), call.cwd("/relay"),
        ])
