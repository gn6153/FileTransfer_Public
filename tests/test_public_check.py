"""공개 점검 도구(tools/check_public_files.py)가 약해지지 않았는지 합성 저장소로 확인한다."""
import hashlib
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "check_public_files.py"


class PublicCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        spec = importlib.util.spec_from_file_location("check_public_files", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "tools").mkdir()
        self.tool.ROOT = root
        self.root = root

    def findings(self, name, data, markers=()):
        return list(self.tool.content_findings(name, data, markers))

    def test_flags_non_demo_address_unc_and_user_path(self):
        # 점검 도구가 이 파일 자체를 걸러내지 않도록 문자열을 조각으로 만든다
        self.assertTrue(self.findings("a.md", ("서버 10.20." + "30.40 에 접속").encode()))
        self.assertTrue(self.findings("a.md", ("\\\\corp" + "-nas\\share\\x").encode()))
        self.assertTrue(self.findings("a.md", ("C:\\Us" + "ers\\someone\\Desktop").encode()))
        self.assertFalse(self.findings("a.md", "예시 192.0.2.10 과 localhost".encode()))

    def test_flags_secrets_and_real_looking_email(self):
        self.assertTrue(self.findings("a.py", b'password = "hunter2hunter2"'))
        self.assertTrue(self.findings("a.md", ("문의: someone" + "@gmail.com").encode()))
        self.assertFalse(self.findings("a.md", "someone@users.noreply.github.com".encode()))

    def test_local_markers_block_filename_and_content(self):
        markers = (self.tool.normalized("secret-title"),)
        self.assertTrue(self.findings("notes/secret-title.md", b"x", markers))
        self.assertTrue(self.findings("a.md", b"see Secret-Title here", markers))

    def test_binary_blocked_until_hash_is_reviewed(self):
        data = b"\0\1\2binary"
        self.assertTrue(self.findings("a.bin", data))
        (self.root / "tools" / "reviewed-binaries.txt").write_text(f"{hashlib.sha256(data).hexdigest()}  a.bin\n")
        self.assertFalse(self.findings("a.bin", data))
        self.assertTrue(self.findings("a.bin", data + b"changed"))

    def test_reviewed_hash_also_clears_confirmed_text_false_positive(self):
        data = ("서버 10.20." + "30.40").encode()
        self.assertTrue(self.findings("a.py", data))
        (self.root / "tools" / "reviewed-binaries.txt").write_text(f"{hashlib.sha256(data).hexdigest()}  a.py\n")
        self.assertFalse(self.findings("a.py", data))
        self.assertTrue(self.findings("a.py", data + b" x"))


if __name__ == "__main__":
    unittest.main()
