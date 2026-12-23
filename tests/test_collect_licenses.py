import importlib.util
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("collect_licenses", ROOT / "tools" / "collect_licenses.py")
cl = importlib.util.module_from_spec(spec)
sys.modules["collect_licenses"] = cl
spec.loader.exec_module(cl)


class CollectLicensesTests(unittest.TestCase):
    def test_refuses_source_and_outside_locations(self):
        with self.assertRaises(SystemExit):
            cl._prepare_target(ROOT)
        with self.assertRaises(SystemExit):
            cl._prepare_target(ROOT.parent)

    def test_keeps_unmarked_folder_and_recreates_marked_one(self):
        dest = ROOT / "build" / "_unittest_licenses"
        keep = dest / "licenses" / "user_file.txt"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text("x", encoding="utf-8")
        try:
            with self.assertRaises(SystemExit):
                cl._prepare_target(dest)
            self.assertTrue(keep.is_file())
            (dest / "licenses" / cl.MARKER).write_text("m", encoding="utf-8")
            target = cl._prepare_target(dest)
            self.assertFalse(keep.exists())
            self.assertTrue((target / cl.MARKER).is_file())
        finally:
            shutil.rmtree(dest, ignore_errors=True)

    def test_audit_flags_unknown_and_uncollected_members(self):
        found = cl.audit(["python314.dll", "zlib1.dll", "mystery.dll", "libcrypto-3.dll"], {"OpenSSL"})
        text = "\n".join(found)
        self.assertIn("mystery.dll", text)
        self.assertIn("zlib1.dll", text)
        self.assertNotIn("libcrypto", text)

    def test_status_table_matches_folders(self):
        folders = {p.name for p in (ROOT / "licenses" / "third_party").iterdir() if p.is_dir()}
        self.assertEqual(folders, set(cl.THIRD_PARTY))


if __name__ == "__main__":
    unittest.main()
