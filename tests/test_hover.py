"""Mouse-over behavior (UIX-03, UI_SPEC 14.6): row highlight, tips and the hand cursor."""
import stat
import tkinter as tk
from tkinter import ttk
import unittest

from filetransfer.transfer import FileState
from filetransfer.ui import theme
from filetransfer.ui.keyboard import Tooltip, hover_rows
from filetransfer.ui.local import FilePane


def state(size):
    return FileState(size, 1_700_000_000_000_000_000, 0, 1, 1, stat.S_IFREG | 0o644, False)


class HoverTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        theme.install(self.root)
        self.addCleanup(self.root.destroy)

    def test_only_the_row_under_the_pointer_is_brightened_and_its_other_tags_stay(self):
        tree = ttk.Treeview(self.root, columns=("a",))
        tree.insert("", "end", iid="one", tags=("cmp_missing",))
        tree.insert("", "end", iid="two")
        rows = {"y1": "one", "y2": "two", "none": ""}
        tree.identify_row = lambda y: rows[y] if isinstance(y, str) else ("one" if y == 1 else "two" if y == 2 else "")
        hover_rows(tree, theme.surface_pick)
        self.assertEqual(str(tree.tag_configure("hover", "background")), theme.surface_pick)
        tree.event_generate("<Motion>", x=1, y=1)
        self.assertEqual(tree.item("one", "tags"), ("cmp_missing", "hover"))
        tree.event_generate("<Motion>", x=1, y=2)
        self.assertEqual((tree.item("one", "tags"), tree.item("two", "tags")), (("cmp_missing",), ("hover",)))
        tree.event_generate("<Leave>")
        self.assertEqual(list(tree.item("two", "tags")), [])

    def test_the_size_cell_tells_the_exact_bytes_and_other_cells_say_nothing_unless_cut_off(self):
        pane = FilePane(self.root, "광주 원본")
        pane.states = {"a.psd": state(48_213_504)}
        self.assertEqual(pane.cell_tip("a.psd", "#2"), "48,213,504 B")
        self.assertIsNone(pane.cell_tip("missing.psd", "#2"))
        self.assertIsNone(pane.cell_tip("a.psd", "#1"))

    def test_a_tip_can_explain_why_a_button_is_disabled_and_stays_quiet_when_there_is_nothing_to_say(self):
        button = ttk.Button(self.root, text="전송")
        reasons = {"text": "먼저 항목을 고르세요"}
        tip = Tooltip(button, lambda: reasons["text"])
        tip.show()
        self.assertIsNotNone(tip.popup)
        tip.hide()
        self.assertIsNone(tip.popup)
        reasons["text"] = ""
        tip.show()
        self.assertIsNone(tip.popup)

    def test_pressable_widgets_get_a_hand_and_disabled_ones_the_usual_arrow(self):
        frame = ttk.Frame(self.root)
        on, off = ttk.Button(frame, text="a"), ttk.Button(frame, text="b", state="disabled")
        on.pack()
        off.pack()
        theme.hand_cursor(frame)
        on.event_generate("<Enter>")
        off.event_generate("<Enter>")
        self.assertEqual((str(on.cget("cursor")), str(off.cget("cursor"))), ("hand2", ""))


if __name__ == "__main__":
    unittest.main()
