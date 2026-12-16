"""Notice strips (UI_SPEC 14.8) and the wait for a slow other office: no window, a hint, and a way to give up."""
from collections import Counter
from pathlib import Path
from threading import Event
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from filetransfer.ui import local, theme
from filetransfer.ui.notices import MINE, RECEIVED, Notices
from test_scenarios import Window, put


class StripTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        theme.install(self.root)
        self.opened, self.results, self.retried = [], [], []
        self.notices = Notices(self.root, show_results=lambda: self.results.append(1),
                               open_folder=self.opened.append, retry_failed=lambda: self.retried.append(1))
        self.notices.frame.pack()

    def test_a_clean_pull_is_one_green_line_with_the_folder_button(self):
        self.notices.add_mine(Counter({"성공": 24}), sent=False, folder=Path("received"))
        kind, title, sub, buttons = self.notices.shown[MINE]
        self.assertEqual((kind, title, sub, buttons), ("ok", "가져오기 완료 · 24개", "가져옴 24", ["받은 폴더 열기"]))

    def test_more_results_are_merged_into_the_same_line_and_never_add_a_third(self):
        for _ in range(5):
            self.notices.add_mine(Counter({"성공": 3}), sent=False, folder=Path("a"))
            self.notices.add_received("사무실 B", Counter({"성공": 2}), overwritten=1, folder=Path("r"))
        self.assertEqual(set(self.notices.shown), {MINE, RECEIVED})
        self.assertEqual(len(self.notices.frame.winfo_children()), 2)
        self.assertEqual(self.notices.shown[MINE][1], "내가 한 작업 · 5건 완료")
        self.assertEqual(self.notices.shown[RECEIVED][1], "사무실 B에서 받음 · 5건 10개")
        self.assertIn("덮어쓴 파일 5개", self.notices.shown[RECEIVED][2])

    def test_one_problem_turns_the_line_orange_and_offers_the_results_and_a_retry(self):
        self.notices.add_mine(Counter({"성공": 22}), sent=False, folder=Path("a"))
        self.notices.add_mine(Counter({"성공": 8, "보류": 2}), sent=True)
        kind, title, sub, buttons = self.notices.shown[MINE]
        self.assertEqual(kind, "warn")
        self.assertEqual(title, "내가 한 작업 · 2건 완료, 2개를 못 했습니다")
        self.assertEqual(sub, "가져옴 22 · 보냄 8 · 보류 2")
        self.assertEqual(buttons, ["받은 폴더 열기", "결과 보기", "남은 항목 다시 가져오기"])

    def test_a_refused_send_is_a_red_line_with_the_reason(self):
        self.notices.add_mine(Counter(), sent=True, refused="사무실 B가 사용 중입니다.")
        self.assertEqual(self.notices.shown[MINE][:3], ("err", "보내지 못했습니다", "사무실 B가 사용 중입니다."))

    def test_the_received_line_goes_orange_for_a_file_it_could_not_take(self):
        self.notices.add_received("사무실 B", Counter({"성공": 3, "실패": 1}))
        kind, title, sub, buttons = self.notices.shown[RECEIVED]
        self.assertEqual((kind, title), ("warn", "사무실 B에서 받음 · 1건 3개"))
        self.assertIn("실패 1", sub)
        self.assertIn("결과 보기", buttons)

    def test_closing_a_line_removes_it_and_the_count_starts_again(self):
        self.notices.add_mine(Counter({"성공": 1}), sent=False)
        self.notices.add_mine(Counter({"성공": 1}), sent=False)
        self.notices.close(MINE)
        self.assertNotIn(MINE, self.notices.shown)
        self.assertEqual(self.notices.frame.winfo_children(), [])
        self.notices.add_mine(Counter({"성공": 4}), sent=False)
        self.assertEqual(self.notices.shown[MINE][1], "가져오기 완료 · 4개")

    def test_the_buttons_call_what_they_are_given(self):
        self.notices.add_mine(Counter({"성공": 1, "실패": 1}), sent=False, folder=Path("here"))

        def buttons(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TButton":
                    yield child
                yield from buttons(child)

        for button in buttons(self.notices.frame):
            if button.cget("text") in ("받은 폴더 열기", "결과 보기", "남은 항목 다시 가져오기"):
                button.invoke()
        self.assertEqual((self.opened, self.results, self.retried), ([Path("here")], [1], [1]))


class WaitingScenarios(Window):
    def setUp(self):
        super().setUp()
        put(self.gwangju, "far/x.txt", b"x")

    def slow_peer(self, app):
        """A peer that answers only after the request is cancelled, as one busy with a big file would."""
        def silent(path, old=False):
            while not app.remote.cancel.is_set():
                time.sleep(0.01)
            raise FileNotFoundError("cancelled")
        app.remote.list_files = silent

    def test_giving_up_a_slow_query_leaves_the_window_free_and_opens_no_window(self):
        app = self.open()
        self.slow_peer(app)
        self.asked.clear()
        self.root.after(300, lambda: (self.assertTrue(app.waiting),
                                      self.assertEqual(str(app.cancel_wait_button.winfo_manager()), "pack"),
                                      app.cancel_wait()))
        self.assertFalse(app.set_view(Path("far"), app.source_site, app.local_site))
        self.assertFalse(app.waiting)
        self.assertFalse(app.remote.cancel.is_set(), "다음 조회를 위해 신호를 되돌린다")
        self.assertEqual(app.cancel_wait_button.winfo_manager(), "")
        self.assertEqual(app.relative, Path(), "취소하면 보던 폴더에 그대로 있다")
        self.assertEqual([title for title, _ in self.asked if title != "안내"], [], "오류 창이 뜨지 않는다")
        self.assertEqual(str(app.status.cget("text")), "조회를 취소했습니다")
        self.assertFalse(app.busy)

    def test_a_click_on_a_locked_control_while_waiting_says_why_without_a_window(self):
        app = self.open()
        self.slow_peer(app)
        self.asked.clear()
        self.root.after(300, lambda: (app.refuse("다른 폴더로 이동"), app.cancel_wait()))
        app.set_view(Path("far"), app.source_site, app.local_site)
        self.assertEqual([title for title, _ in self.asked], ["안내"])
        self.assertIn("조회 취소", self.asked[0][1])
