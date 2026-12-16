"""The list of items that could not be received (CTL-06): kept on disk, per connection, removed only by success or by the user."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from filetransfer.pending import PENDING_FILE, SAME_FILE_REASONS, PendingStore, scope_id

GROUP = ("normal", "project/shots")
SITES = ("광주", "서울")


class PendingStoreTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / PENDING_FILE
        self.store = PendingStore(self.path, "scope-a")

    def hold(self, store=None, group=GROUP, policy="new", held=(), resolved=()):
        return (store or self.store).update(group, policy, *SITES, held, resolved)

    def test_held_items_survive_a_restart_and_keep_what_a_retry_needs(self):
        self.hold(held=[("a.psd", "실패", "연결이 끊어졌습니다."), ("sub/b.psd", "보류", "상대가 받는 중입니다.")])
        again = PendingStore(self.path, "scope-a").items()
        self.assertEqual(sorted((item.path, item.status) for item in again), [("a.psd", "실패"), ("sub/b.psd", "보류")])
        first = next(item for item in again if item.path == "a.psd")
        self.assertEqual((first.mode, first.base, first.policy, first.source_site, first.target_site, first.tries),
                         ("normal", "project/shots", "new", "광주", "서울", 1))
        self.assertEqual(first.full_path, "project/shots/a.psd")

    def test_a_received_item_leaves_the_list_and_a_failed_again_item_is_updated_not_duplicated(self):
        self.hold(held=[("a.psd", "실패", "첫 번째"), ("b.psd", "보류", "대기")])
        items = self.hold(held=[("a.psd", "보류", "두 번째")], resolved=["b.psd"])
        self.assertEqual([(item.path, item.status, item.reason, item.tries) for item in items],
                         [("a.psd", "보류", "두 번째", 2)])

    def test_an_item_that_is_already_the_same_is_taken_off_like_a_received_one(self):
        self.hold(held=[("a.psd", "실패", "x")])
        self.assertTrue(all(reason for reason in SAME_FILE_REASONS))
        self.assertEqual(self.hold(resolved=["a.psd"]), [])

    def test_the_same_path_in_another_folder_or_mode_is_another_item(self):
        self.hold(held=[("a.psd", "실패", "x")])
        self.hold(group=("normal", "other"), held=[("a.psd", "실패", "y")])
        self.hold(group=("sequence", "project/shots"), held=[("a.psd", "보류", "z")])
        self.assertEqual(len(self.store.items()), 3)
        self.hold(resolved=["a.psd"])
        self.assertEqual({item.group for item in self.store.items()}, {("normal", "other"), ("sequence", "project/shots")})

    def test_another_connection_never_sees_or_removes_these_items(self):
        self.hold(held=[("a.psd", "실패", "x")])
        other = PendingStore(self.path, "scope-b")
        self.assertEqual(other.items(), [])
        self.hold(other, held=[("c.psd", "실패", "y")])
        other.remove([("normal", "project/shots", "a.psd")])
        self.assertEqual([item.path for item in self.store.items()], ["a.psd"])
        self.assertEqual([item.path for item in other.items()], ["c.psd"])

    def test_removing_items_touches_only_the_list(self):
        business_file = self.path.parent / "keep.psd"
        business_file.write_bytes(b"data")
        self.hold(held=[("keep.psd", "실패", "x"), ("b.psd", "실패", "y")])
        remaining = self.store.remove([("normal", "project/shots", "keep.psd")])
        self.assertEqual([item.path for item in remaining], ["b.psd"])
        self.assertEqual(business_file.read_bytes(), b"data")

    def test_a_connection_is_told_apart_by_office_server_and_folder_only(self):
        settings = SimpleNamespace(office="seoul", host="h", port=200, remote="/r", user="u", password="secret")
        same = SimpleNamespace(office="seoul", host="h", port=200, remote="/r", user="other", password="x")
        self.assertEqual(scope_id(settings), scope_id(same))
        self.assertNotEqual(scope_id(settings), scope_id(SimpleNamespace(office="gwangju", host="h", port=200, remote="/r")))
        self.assertNotEqual(scope_id(settings), scope_id(SimpleNamespace(office="seoul", host="h2", port=200, remote="/r")))
        self.assertNotIn("secret", scope_id(settings))

    def test_a_link_or_folder_in_place_of_the_file_is_refused(self):
        folder = self.path.parent / "dir.sqlite3"
        folder.mkdir()
        with self.assertRaises(OSError):
            PendingStore(folder, "x")


if __name__ == "__main__":
    unittest.main()
