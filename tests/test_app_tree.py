from pathlib import Path
from unittest import TestCase

from filetransfer.ui.tree_paths import file_key, relative_file_path, restore_open_paths, unique_selection


class TreePathTests(TestCase):
    def test_relative_key_round_trip_and_invalid_segments(self):
        self.assertEqual(file_key(Path("캐릭터 시트", "표정.psd")), "캐릭터 시트/표정.psd")
        self.assertEqual(relative_file_path("캐릭터 시트/표정.psd"), Path("캐릭터 시트", "표정.psd"))
        for value in ("../outside", "folder/../outside", "/absolute", "S:/work", r"folder\item", "", "."):
            with self.subTest(value=value), self.assertRaises(ValueError):
                relative_file_path(value)

    def test_drops_descendants_even_if_parent_is_selected_later(self):
        self.assertEqual(unique_selection(("Folder/file.txt", "other.txt", "folder",
                                           "folder/child/scene.txt", "other.txt")),
                         ("other.txt", "folder"))

    def test_reopens_available_folders_and_drops_missing_branches(self):
        folders = {"existing"}
        loaded = []

        def load(key):
            loaded.append(key)
            if key == "existing":
                folders.add("existing/child")

        self.assertEqual(restore_open_paths(
            {"existing/child", "existing", "missing", "missing/child", "existing/gone"},
            folders.__contains__, load,
        ), {"existing", "existing/child"})
        self.assertEqual(loaded, ["existing", "existing/child"])
