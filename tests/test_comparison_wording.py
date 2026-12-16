"""One wording, one row color and one number format for every list (CMP-07, UI_SPEC 14.2 and 14.3).

These tests need no window: they check the functions that build the text of the comparison column.
"""
from datetime import datetime
import stat
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

from filetransfer import sequence_sync as sync
from filetransfer.transfer import FileState
from filetransfer.ui import theme
from filetransfer.ui.local import FilePane, compare_label, comparison, display_size
from filetransfer.ui.sequence import COLUMNS, SequenceView, cut_comparison, frame_cells, frame_columns, stamp_ns

OLD, MID, NEW = 1_700_000_000, 1_700_100_000, 1_700_200_000


def state(size, seconds):
    return FileState(size, seconds * 1_000_000_000, 0, 1, 1, stat.S_IFREG | 0o644, False)


class CompareLabelTests(unittest.TestCase):
    def test_every_state_has_one_wording_and_only_missing_and_source_newer_items_get_a_row_color(self):
        cases = {
            "서울 없음": ("● 서울에 없음", "cmp_missing"),
            "광주 최신 · 크기 다름": ("▲ 광주 최신 · 크기 다름", "cmp_newer"),
            "광주 최신 · 크기 같음": ("▲ 광주 최신 · 크기 같음", "cmp_newer"),
            "서울 최신 · 크기 같음": ("같음 · 서울 날짜만 최신", ""),
            "수정 시각 같음 · 크기 다름": ("△ 수정 시각 같음 · 크기 다름", ""),
            "수정 시각 같음 · 크기 같음": ("같음", ""),
            "양쪽에 폴더 있음": ("양쪽에 폴더 있음", ""),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(compare_label(text, "광주"), expected)

    def test_the_arrow_follows_which_office_is_the_source(self):
        self.assertEqual(compare_label("서울 최신 · 크기 다름", "서울")[0], "▲ 서울 최신 · 크기 다름")
        self.assertEqual(compare_label("서울 최신 · 크기 다름", "광주")[0], "▼ 서울 최신 · 크기 다름")

    def test_the_main_comparison_texts_still_feed_the_labels(self):
        self.assertEqual(compare_label(comparison(state(5, NEW), state(5, NEW)), "광주"), ("같음", ""))
        self.assertEqual(compare_label(comparison(state(5, NEW), None), "광주"), ("● 서울에 없음", "cmp_missing"))
        self.assertEqual(compare_label(comparison(state(5, NEW), state(4, OLD)), "광주")[0], "▲ 광주 최신 · 크기 다름")


class FormatTests(unittest.TestCase):
    def test_sizes_have_one_decimal_from_kilobytes_up(self):
        self.assertEqual([display_size(size) for size in (0, 1002, 1536, 48_213_504, 3 * 1024 ** 3)],
                         ["0 B", "1,002 B", "1.5 KB", "46.0 MB", "3.0 GB"])

    def test_dates_have_the_same_format_everywhere(self):
        self.assertRegex(stamp_ns(NEW * 1_000_000_000), r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(stamp_ns(0), "—")

    def test_cuts_and_videos_share_the_same_columns(self):
        self.assertEqual(COLUMNS, ("#0", "src_time", "src_size", "dst_time", "dst_size", "compare", "size"))
        frame = sync.Frame("a.mov", state(100, NEW), state(40, OLD))
        cells = frame_cells(frame, "▲ 광주 최신 · 크기 다름")
        self.assertEqual(len(cells), len(COLUMNS) - 1)
        self.assertEqual((cells[1], cells[3], cells[5]), ("100 B", "40 B", "100 B"))
        missing = frame_cells(sync.Frame("b.mp4", state(50, NEW), None), "● 서울에 없음")
        self.assertEqual((missing[2], missing[3]), ("—", "—"))


class FrameAndCutTests(unittest.TestCase):
    def test_a_frame_uses_the_words_of_the_main_list(self):
        self.assertEqual(frame_columns(sync.Frame("f", state(1, NEW), None), "광주", "서울"), ("● 서울에 없음", "cmp_missing"))
        self.assertEqual(frame_columns(sync.Frame("f", None, state(1, NEW)), "광주", "서울"), ("● 광주에 없음", "target_only"))
        self.assertEqual(frame_columns(sync.Frame("f", state(1, NEW), state(1, NEW)), "광주", "서울"), ("같음", ""))
        self.assertEqual(frame_columns(sync.Frame("f", state(2, NEW), state(1, OLD)), "광주", "서울"),
                         ("▲ 광주 최신 · 크기 다름", "cmp_newer"))
        self.assertEqual(frame_columns(sync.Frame("f", state(1, OLD), state(1, NEW)), "광주", "서울"),
                         ("같음 · 서울 날짜만 최신", ""))
        self.assertEqual(frame_columns(sync.Frame("f", state(2, OLD), state(1, NEW)), "광주", "서울"),
                         ("▼ 서울 최신 · 크기 다름", ""))
        self.assertEqual(frame_columns(sync.Frame("f", state(2, MID), state(1, MID)), "광주", "서울"),
                         ("△ 수정 시각 같음 · 크기 다름", ""))

    def test_a_cut_counts_its_frames_by_state_and_reads_its_numbers_from_what_is_already_known(self):
        source = {"new.png": state(10, NEW), "a.png": state(20, NEW), "b.png": state(30, OLD),
                  "c.png": state(40, MID), "same.png": state(5, MID), "dated.png": state(8, OLD)}
        target = {"a.png": state(19, OLD), "b.png": state(31, NEW), "c.png": state(41, MID),
                  "same.png": state(5, MID), "mine.png": state(7, OLD), "dated.png": state(8, NEW)}
        info = sync.cut_info("0010", source, target)
        self.assertEqual((info.new, info.newer, info.older, info.same_time, info.extra, info.kept), (1, 1, 1, 1, 1, 1))
        self.assertEqual((info.source_latest_ns, info.target_latest_ns), (NEW * 10 ** 9, NEW * 10 ** 9))
        self.assertEqual((info.total_bytes, info.target_bytes), (113, 111))
        self.assertEqual(cut_comparison(info, "광주", "서울"),
                         ("● 서울에 없음 1 · ▲ 광주 최신 1 · ▼ 서울 최신 1 · △ 수정 시각 같음 · 크기 다름 1 · ● 광주에 없음 1"
                          " · 같음(서울 날짜만 최신) 1",
                          "cmp_missing"))

    def test_a_cut_row_is_red_when_missing_here_amber_when_the_source_is_newer_and_light_red_when_only_mine_are_extra(self):
        same = state(5, MID)
        self.assertEqual(cut_comparison(sync.cut_info("a", {"f": same}, {"f": same}), "광주", "서울"), ("같음", ""))
        self.assertEqual(cut_comparison(sync.cut_info("a", {"f": same}, None), "광주", "서울"),
                         ("● 서울에 없음", "cmp_missing"))
        only_mine = sync.cut_info("a", {"f": same}, {"f": same, "x": same})
        self.assertEqual(cut_comparison(only_mine, "광주", "서울"), ("● 광주에 없음 1", "target_only"))
        newer = sync.cut_info("a", {"f": state(5, NEW)}, {"f": state(5, OLD), "x": same})
        self.assertEqual(cut_comparison(newer, "광주", "서울"), ("▲ 광주 최신 1 · ● 광주에 없음 1", "cmp_newer"))
        self.assertEqual(cut_comparison(sync.cut_info("a", {"f": state(5, NEW)}, {"f": state(5, OLD)}), "광주", "서울"),
                         ("▲ 광주 최신 1", "cmp_newer"))
        both = sync.cut_info("a", {"f": state(5, NEW), "g": state(5, NEW)}, {"f": state(5, OLD)})
        self.assertEqual(cut_comparison(both, "광주", "서울")[1], "cmp_missing")


class ListTests(unittest.TestCase):
    """The lists themselves, built on a hidden window: the same words in the main list, cuts and videos."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        theme.install(self.root)
        self.addCleanup(self.root.destroy)

    def test_the_main_list_uses_the_labels_and_colors_only_rows_that_are_missing_here(self):
        pane = FilePane(self.root, "광주 원본")
        pane.set_role("광주", True)
        files = {"a.psd": state(48_213_504, NEW), "b.psd": state(10, OLD), "c.psd": state(5, NEW)}
        comparisons = {"a.psd": "광주 최신 · 크기 다름", "b.psd": "서울 없음", "c.psd": "수정 시각 같음 · 크기 같음"}
        pane.update(files, datetime.now(), comparisons=comparisons, exists=True, opened=set(), folder_counts={},
                    branch_errors=set(), source=True)
        values = {key: pane.tree.item(key, "values") for key in files}
        self.assertEqual(values["a.psd"][1:], ("46.0 MB", "▲ 광주 최신 · 크기 다름"))
        self.assertRegex(values["a.psd"][0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(values["b.psd"][2], "● 서울에 없음")
        self.assertEqual(values["c.psd"][2], "같음")
        self.assertEqual({key: "cmp_missing" in pane.tree.item(key, "tags") for key in files},
                         {"a.psd": False, "b.psd": True, "c.psd": False})

    def test_cuts_and_videos_are_listed_in_the_same_columns_with_the_same_words(self):
        site = SimpleNamespace(office="광주", my_office="서울")
        source = {"a.png": state(20, NEW), "b.png": state(30, OLD)}
        target = {"a.png": state(19, OLD), "b.png": state(30, OLD)}
        cuts = SequenceView(MagicMock(), self.root, site, "render")
        cuts.episode, cuts.infos = "ep", [sync.cut_info("0010", source, target), sync.cut_info("0020", source, None)]
        cuts.draw_items()
        self.assertEqual(cuts.items["columns"], COLUMNS[1:])
        first, second = (cuts.items.item(name, "values") for name in ("0010", "0020"))
        self.assertEqual(first[1], "2개 · 50 B")
        self.assertEqual(first[3], "2개 · 49 B")
        self.assertEqual(first[4], "▲ 광주 최신 1")
        self.assertEqual((second[2], second[3], second[4]), ("—", "—", "● 서울에 없음"))
        self.assertEqual(cuts.items.heading("src_time", "text"), "광주 수정일")
        self.assertEqual(cuts.items.heading("dst_size", "text"), "서울 크기")
        self.assertEqual(cuts.items.item("0020", "tags"), ("cmp_missing",))

        videos = SequenceView(MagicMock(), self.root, site, "edit")
        videos.episode = "epi"
        videos.videos = [("a.mov", state(100, NEW), "diff", state(40, OLD)), ("b.mp4", state(50, NEW), "miss", None)]
        videos.draw_items()
        self.assertEqual(videos.items["columns"], cuts.items["columns"])
        self.assertEqual(videos.items.item("a.mov", "values")[1:], ("100 B", videos.items.item("a.mov", "values")[2], "40 B",
                                                                    "▲ 광주 최신 · 크기 다름", "100 B"))
        self.assertEqual(videos.items.item("b.mp4", "values")[2:5], ("—", "—", "● 서울에 없음"))


if __name__ == "__main__":
    unittest.main()
