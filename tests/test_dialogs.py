"""The dialogs share one frame and one set of colors (UIX-02, UI_SPEC 14.5). Each test opens the real dialog on a hidden
window, looks at it from a timer, and closes it."""
import stat
import tkinter as tk
from tkinter import ttk
import unittest

from filetransfer.transfer import FileState
from filetransfer.ui import local, popup, theme


def state(size, seconds):
    return FileState(size, seconds * 1_000_000_000 + 123_456_789, 0, 1, 1, stat.S_IFREG | 0o644, False)


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


def texts(window):
    found = []
    for widget in walk(window):
        try:
            text = widget.cget("text")
        except tk.TclError:
            continue
        if text:
            found.append(str(text))
    return found


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        theme.install(self.root)
        self.addCleanup(self.root.destroy)

    def look(self, open_dialog, inspect):
        """Open a dialog, run `inspect(dialog)` once it is on screen, then close it. Returns what inspect returned
        and the dialog object (whose .result is what the user chose)."""
        seen = {}

        def act():
            window = next(child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            seen["value"] = inspect(window)
            seen["window"] = window
            if seen["window"].winfo_exists():
                window.destroy()

        self.root.after(200, act)
        dialog = open_dialog()
        return seen["value"], dialog

    def test_a_message_says_its_kind_and_keeps_a_long_list_in_a_box_of_five_rows(self):
        items = [(f"folder/file_{number}.png", "경로가 너무 깁니다") for number in range(7)]

        def inspect(window):
            trees = [widget for widget in walk(window) if isinstance(widget, ttk.Treeview)]
            return texts(window), len(trees[0].get_children()), int(str(trees[0].cget("height")))

        (found, rows, height), _ = self.look(lambda: popup.showwarning("받지 못한 파일", "7개를 받지 못했습니다.", items=items,
                                                                       parent=self.root), inspect)
        self.assertIn("주의", found)
        self.assertEqual((rows, height), (7, popup.LIST_ROWS))
        self.assertEqual(popup.width_for("짧은 글"), popup.NARROW)
        self.assertEqual(popup.width_for("긴 글" * 40), popup.NORMAL)
        self.assertEqual(popup.width_for("짧은 글", items=True), popup.WIDE)

    def test_every_kind_has_a_word_a_symbol_and_a_color_that_is_not_the_only_sign(self):
        self.assertEqual({kind: word for kind, (word, _, _) in popup.KINDS.items()},
                         {"info": "안내", "warning": "주의", "error": "오류", "question": "질문"})
        self.assertEqual(len({symbol for _, symbol, _ in popup.KINDS.values()}), 4)

    def test_the_overwrite_question_shows_seconds_not_nanoseconds_and_says_which_side_is_newer(self):
        newer, older = state(48_213_504, 1_733_647_331), state(47_902_118, 1_733_300_000)
        found, _ = self.look(lambda: local.OverwriteDialog(self.root, "a/b.psd", newer, older, "광주", "서울"),
                             lambda window: texts(window))
        joined = "\n".join(found)
        self.assertNotIn("123456789", joined)
        self.assertRegex(joined, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d   ▲ 최신")
        self.assertIn("46.0 MB", found)
        self.assertIn("정확한 크기  48,213,504 B / 47,902,118 B", found)

    def test_the_plan_numbers_have_one_color_each_and_always_their_words(self):
        counts = {"신규": 100, "덮어쓰기": 20, "건너뜀": 8, "실패": 1}

        def inspect(window):
            return {str(widget.cget("text")): str(widget.cget("foreground")) for widget in walk(window)
                    if isinstance(widget, tk.Label) and widget.cget("text")}

        colors, _ = self.look(lambda: local.BatchConfirmDialog(self.root, "광주 → 서울", counts), inspect)
        self.assertEqual(colors["받기 120개"], theme.text)
        self.assertEqual(colors["신규 100"], theme.ok)
        self.assertEqual(colors["덮어쓰기 20"], theme.warn)
        self.assertEqual(colors["그대로 두기 8개"], theme.text_mute)
        self.assertEqual(colors["실패 1개"], theme.red_text)

    def test_a_rule_card_is_chosen_by_clicking_anywhere_on_it_and_the_button_waits_for_a_choice(self):
        parts =(("받기", 3), ("덮어쓰기", 2), ("신규", 1), ("그대로 두기", 0))
        previews = {key: local.Preview("총 3개 중 3개 받기", parts, 3, "내 쪽이 더 최신인 1개는 아래에서 고를 때만 덮어씁니다" if key == "all" else "")
                    for key in ("all", "newer", "new")}

        def inspect(window):
            before = str(window.confirm.cget("state"))
            box, _, widgets = window.cards["newer"]
            widgets[-1].event_generate("<ButtonRelease-1>")  # 카드 안 아무 곳이나 누르면 고른 것이다
            window.update()
            after = (window.choice.get(), str(window.confirm.cget("state")), str(box.cget("highlightbackground")))
            colors = {str(widget.cget("text")): str(widget.cget("foreground")) for widget in walk(window)
                      if isinstance(widget, tk.Label) and str(widget.cget("text")).startswith(("받기 ", "덮어쓰기 ", "신규 ", "그대로 두기 "))}
            window.accept()
            return before, after, colors

        (before, after, colors), dialog = self.look(
            lambda: local.OverwriteChoiceDialog(self.root, 3, 0, ["a", "b", "c"], "광주", "서울", previews), inspect)
        self.assertEqual(before, "disabled")
        self.assertEqual(after, ("newer", "normal", theme.brand_red))
        self.assertEqual((colors["받기 3"], colors["덮어쓰기 2"], colors["신규 1"], colors["그대로 두기 0"]),
                         (theme.text, theme.warn, theme.ok, theme.text_mute))
        self.assertEqual(dialog.result, ("newer", False, False))

    def test_the_two_risky_overwrites_start_unticked_and_the_numbers_follow_the_boxes(self):
        def previews(older, same):
            count = 1 + older + same
            parts = (("받기", count), ("덮어쓰기", count), ("신규", 0), ("그대로 두기", 3 - count))
            return {key: local.Preview("", parts, 3) for key in ("all", "newer", "new")}

        def inspect(window):
            start = str(window.older_box.cget("state")), window.older.get(), window.same.get()
            window.choice.set("all")
            window.update()
            window.older_box.invoke()
            window.same_box.invoke()
            ticked = str(window.confirm.cget("text")), window.numbers["all", "받기"].cget("text")
            window.choice.set("new")          # 다른 규칙으로 바꾸면 더 최신 파일 칸은 꺼진다
            window.update()
            changed = window.older.get(), str(window.older_box.cget("state")), str(window.confirm.cget("text"))
            found = texts(window)
            window.accept()
            return start, ticked, changed, found

        (start, ticked, changed, found), dialog = self.look(
            lambda: local.OverwriteChoiceDialog(self.root, 3, 1, ["a", "b", "c"], "광주", "서울", previews,
                                                newer_count=1, summary="광주 원본  X", others=(("보류", 2),),
                                                queued=0), inspect)
        self.assertEqual(start, ("disabled", False, False))
        self.assertEqual(ticked, ("3개 가져오기", "받기 3"))
        self.assertEqual(changed, (False, "disabled", "2개 가져오기"))
        self.assertIn("광주 원본  X", found)
        self.assertIn("보류 2개", found)
        self.assertEqual(dialog.result, ("new", False, True))

    def test_the_fingerprint_window_cannot_register_an_empty_answer_and_returns_what_was_typed(self):
        facts = [("발급 대상", "nas.example.local")]

        def inspect(window):
            before = str(window.register.cget("state"))
            window.entered.set("AB:CD")
            window.update()
            after = str(window.register.cget("state"))
            found = texts(window)
            window.accept()
            return before, after, found

        (before, after, found), dialog = self.look(
            lambda: popup.FingerprintDialog(self.root, "서버 인증서", facts, "AB:CD:EF:01:23:45:67:89:AB:CD"), inspect)
        self.assertEqual((before, after), ("disabled", "normal"))
        self.assertIn("등록", found)
        self.assertIn("취소", found)
        self.assertEqual(dialog.result, "AB:CD")


class ConnectionFormTests(unittest.TestCase):
    """The connection window marks the field that is wrong, and the message says what is wrong."""

    VALUES = {"key": "ab" * 32, "host": "nas.example.local", "user": "u", "password": "p", "port": "200",
              "remote": "/example/_FileTransfer", "root": "C:\\Work\\FileTransfer", "drive": "", "ca_file": "",
              "office": "seoul"}

    def wrong(self, **changes):
        from filetransfer.ui import login
        with self.assertRaises(login.FieldError) as caught:
            login.validate({**self.VALUES, **changes})
        return caught.exception.field

    def test_each_wrong_value_names_its_field(self):
        self.assertEqual(self.wrong(key="short"), "key")
        self.assertEqual(self.wrong(host=" "), "host")
        self.assertEqual(self.wrong(user=""), "user")
        self.assertEqual(self.wrong(password=""), "password")
        self.assertEqual(self.wrong(port="abc"), "port")
        self.assertEqual(self.wrong(remote="/"), "remote")
        self.assertEqual(self.wrong(root="relative\\folder"), "root")

    def test_the_error_is_still_a_value_error_for_code_that_catches_those(self):
        from filetransfer.ui import login
        self.assertTrue(issubclass(login.FieldError, ValueError))


if __name__ == "__main__":
    unittest.main()
