from contextlib import nullcontext
from ftplib import FTP, FTP_TLS, error_perm
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from filetransfer import connection_check, ftps_trust, relay
from test_relay import FakeFTPS


class TrustTests(TestCase):
    def setUp(self):
        self.der = b"dummy DER"
        self.pin = sha256(self.der).hexdigest()
        self.details = {"notBefore": "Jan  1 00:00:00 2020 GMT",
                        "notAfter": "Jan  1 00:00:00 2099 GMT"}

    def test_control_mismatch_blocks_ftp_login(self):
        settings = SimpleNamespace(host="nas.invalid", port=200, pin=self.pin,
                                   user="dummy", remote="/test")
        with patch.object(FTP_TLS, "connect"), patch.object(FTP_TLS, "auth", autospec=True) as auth, patch.object(FTP_TLS, "login") as login:
            def attach(ftp):
                ftp.sock = Mock()
                ftp.sock.getpeercert.return_value = b"different"
            auth.side_effect = attach
            with self.assertRaises(ftps_trust.CertificateRejected), relay.connect(settings, "dummy"):
                self.fail("unexpected connection")
            login.assert_not_called()

    def test_data_connection_rejects_different_certificate_and_closes(self):
        client = ftps_trust.PinnedFTP(self.pin)
        client._prot_p = True
        client.sock = Mock()
        client.host = "nas.invalid"
        raw, secured = Mock(), Mock()
        secured.getpeercert.return_value = b"different"
        with patch.object(FTP, "ntransfercmd", return_value=(raw, 5)), patch.object(client.context, "wrap_socket", return_value=secured) as wrap:
            with self.assertRaises(ftps_trust.CertificateRejected):
                client.ntransfercmd("RETR dummy")
        secured.close.assert_called_once()
        self.assertIs(wrap.call_args.kwargs["session"], client.sock.session)

    def test_matching_certificate_still_requires_validity(self):
        socket = Mock()
        socket.getpeercert.return_value = self.der
        with patch.object(ftps_trust, "certificate_details", return_value=self.details):
            ftps_trust.verify_pin(socket, self.pin)
        self.details["notAfter"] = "Jan  2 00:00:00 2020 GMT"
        with patch.object(ftps_trust, "certificate_details", return_value=self.details):
            with self.assertRaises(ftps_trust.CertificateRejected):
                ftps_trust.verify_pin(socket, self.pin)

    def test_inspection_never_logs_in(self):
        socket = Mock()
        socket.getpeercert.return_value = self.der
        ftp = Mock(sock=socket)
        with patch.object(ftps_trust, "FTP_TLS", return_value=nullcontext(ftp)), patch.object(ftps_trust, "certificate_details", return_value=self.details):
            self.assertEqual(ftps_trust.inspect_certificate("nas.invalid", 200), self.details)
        ftp.auth.assert_called_once()
        ftp.login.assert_not_called()


class ConnectionCheckTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = SimpleNamespace(root=self.root)
        self.key = bytes(32)
        self.ftp = FakeFTPS(self.root, self.key)
        self.ftp.files["existing.txt"] = b"keep"
        self.stages = []
        network = patch.object(connection_check, "connect", side_effect=self.connect)
        network.start()
        self.addCleanup(network.stop)

    def connect(self, _settings, _password, progress=None):
        if progress:
            for stage in ("server", "tls", "login", "folder"):
                progress(stage)
        return nullcontext(self.ftp)

    def run_check(self):
        return connection_check.check_connection(self.settings, "", self.key, self.stages.append)

    def test_all_checks_cleanup_and_confirm_peer_key(self):
        with patch.object(relay, "connect", return_value=nullcontext(self.ftp)):
            self.assertIn("공유 키 일치", self.run_check())
        self.assertEqual(self.stages, list(connection_check.STEPS))
        self.assertEqual(self.ftp.files, {"existing.txt": b"keep"})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_absent_peer_does_not_block_local_configuration(self):
        with patch.object(connection_check, "exchange_request", side_effect=relay.PeerUnavailable):
            self.assertIn("공유 키는 미확인", self.run_check())

    def test_wrong_key_cannot_confirm_peer(self):
        self.ftp.key = bytes([1]) * 32
        with patch.object(relay, "connect", return_value=nullcontext(self.ftp)), patch.object(relay.time, "sleep"):
            self.assertIn("인증된 응답이 없습니다", self.run_check())

    def test_rename_failure_reports_stage_and_cleans_dummy(self):
        with patch.object(self.ftp, "rename", side_effect=error_perm("550 denied")):
            with self.assertRaises(error_perm):
                self.run_check()
        self.assertEqual(self.stages[-1], "rename")
        self.assertEqual(self.ftp.files, {"existing.txt": b"keep"})

    def test_list_diagnostics_distinguish_options_from_listing(self):
        for method, command in (("sendcmd", "OPTS MLST"), ("retrlines", "MLSD")):
            with self.subTest(command=command):
                ftp = FTP_TLS()
                error = error_perm("550 Listing denied")
                with patch.object(ftp, method, side_effect=error), patch.object(
                    ftp, "sendcmd", side_effect=error if method == "sendcmd" else None
                ), self.assertRaises(error_perm) as failure:
                    relay.names_in(ftp)
                self.assertEqual(connection_check.list_failure_detail(failure.exception),
                                 f"{command} · 서버 응답 550 Listing denied")

    def test_nas_can_list_when_optional_mlst_options_are_unsupported(self):
        ftp = FTP_TLS()
        options_error = error_perm("501 OPTS command is not defined for MLST.")

        def list_default(command, collect):
            self.assertEqual(command, "MLSD")
            collect("type=file;size=7; example.txt")
            collect("type=dir; folder")

        with patch.object(ftp, "sendcmd", side_effect=options_error), patch.object(
            ftp, "retrlines", side_effect=list_default
        ):
            self.assertEqual(relay.names_in(ftp), {"example.txt"})
