import hashlib
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from filetransfer import security
from tools.build_windows import write_sha256


class SecurityArtifactsTests(TestCase):
    def test_security_log_rotates_with_a_fixed_backup_count(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            root = Path(folder)
            logger = logging.Logger("test-security")
            with patch.object(security, "LOGGER", logger), patch.object(security, "state_path", side_effect=root.joinpath):
                security.configure_audit()
                handler = logger.handlers[0]
                self.assertEqual(handler.maxBytes, 256 * 1024)
                self.assertEqual(handler.backupCount, 3)
                try:
                    handler.maxBytes = 128
                    for _ in range(50):
                        security.audit("signature_mismatch")
                finally:
                    handler.close()
            self.assertEqual(len(list(root.glob("security.log*"))), 4)

    def test_checksum_file_matches_artifact(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            executable = Path(folder) / "dummy.exe"
            executable.write_bytes(b"dummy executable")
            digest = hashlib.sha256(executable.read_bytes()).hexdigest()
            self.assertEqual(write_sha256(executable).read_text().strip(), f"{digest}  dummy.exe")
