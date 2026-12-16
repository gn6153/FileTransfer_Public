"""The queue: approve now, run in order, keep browsing meanwhile. The first transfer is held at a gate."""
from pathlib import Path
from threading import Event
import time
from unittest.mock import Mock, patch

from filetransfer.ui import local
from test_scenarios import MID, NEW, OLD, Window, put, snapshot


class QueueScenarios(Window):
    def setUp(self):
        super().setUp()
        self.gate = Event()
        self.addCleanup(self.gate.set)
        for name in ("a", "b", "c"):
            put(self.gwangju, f"{name}/{name}1.txt", name.encode() * 3, MID)
            put(self.gwangju, f"{name}/{name}2.txt", name.encode() * 4, MID)
        put(self.gwangju, "single.txt", b"single", NEW)

    def open_held(self):
        app = self.open()
        original = app.runner_remote.execute

        def held(*args, **kwargs):
            self.assertTrue(self.gate.wait(30))
            return original(*args, **kwargs)

        app.runner_remote.execute = held
        return app

    def pump(self, until, timeout=30):
        end = time.monotonic() + timeout
        while not until():
            self.root.update()
            time.sleep(0.01)
            self.assertLess(time.monotonic(), end, (self.asked, self.app.status.cget("text")))
        self.root.update()

    def add(self, *names):
        """Choose in the list and press the button, up to the moment the window is free again."""
        self.source_tree().selection_set(*names)
        self.root.update()
        self.app.start()
        self.pump(lambda: self.app.job is None and not self.app.waiting)

    def release(self):
        self.gate.set()
        self.settle()

    def queued(self):
        return [task.where for task in self.app.queue]

    def titles(self):
        return [title for title, _ in self.asked]

    def test_more_can_be_browsed_and_added_while_one_runs_and_they_run_in_order(self):
        app = self.open_held()
        self.add("a")
        self.assertIsNotNone(app.running)
        self.assertFalse(app.busy)
        self.assertFalse(app.dock_open)
        self.source_tree().selection_set("b")
        self.root.update()
        self.assertEqual(app.transfer_button.cget("text"), "대기열에 1개 추가")
        self.assertTrue(app.set_view(Path("c"), app.source_site, app.local_site), "다른 폴더로 갈 수 있다")
        self.assertTrue(app.set_view(Path(), app.source_site, app.local_site))
        self.add("b")
        self.assertTrue(app.dock_open, "추가하면 대기열이 펼쳐진다")
        self.assertEqual(app.feedback.status, "대기열")
        rows = [app.feedback.tree.item(row, "values") for row in app.feedback.tree.get_children()]
        self.assertEqual([(row[0], row[2]) for row in rows], [("지금", "가져오는 중"), ("1", "대기")])
        self.assertEqual(app.feedback.queue_button.cget("text"), "대기열 1")
        self.add("single.txt")
        self.assertEqual([task.number for task in app.queue], [1, 1])
        self.assertEqual(snapshot(self.seoul), {}, "아직 아무것도 받지 않았다")
        self.release()
        self.assertEqual(set(snapshot(self.seoul)), {"a/a1.txt", "a/a2.txt", "b/b1.txt", "b/b2.txt", "single.txt"})
        kind, title, sub, buttons = self.strip()
        self.assertEqual((kind, title), ("ok", "내가 한 작업 · 3건 완료"))   # 한 줄에 합쳐진다
        self.assertEqual(list(app.notices.shown), ["mine"])
        self.assertIn("결과 보기", buttons)
        self.assertEqual([title for title in self.titles() if title.endswith("완료")], [], "창은 뜨지 않는다")
        self.assertIsNone(app.running)
        self.assertEqual(app.queue, [])
        self.assertEqual(app.feedback.queue_button.winfo_manager(), "")

    def test_a_cancelled_task_is_not_run(self):
        app = self.open_held()
        self.add("a")
        self.add("b")
        self.add("c")
        row = next(row for row, key in app.feedback.queue_shown.items() if key == app.queue[0].key)
        app.feedback.tree.selection_set(row)
        app.feedback.cancel_queued()
        self.assertEqual(self.queued(), ["작업 폴더"])
        self.release()
        self.assertEqual(set(snapshot(self.seoul)), {"a/a1.txt", "a/a2.txt", "c/c1.txt", "c/c2.txt"})

    def test_a_file_that_changed_while_waiting_is_held(self):
        put(self.seoul, "b/b1.txt", b"mine, older", OLD)
        self.open_held()
        self.add("a")
        self.add("b")
        put(self.seoul, "b/b1.txt", b"edited while it waited", NEW + 5)
        self.release()
        self.assertEqual((self.seoul / "b/b1.txt").read_bytes(), b"edited while it waited")
        self.assertEqual((self.seoul / "b/b2.txt").read_bytes(), b"bbbb")

    def test_a_single_file_that_changed_while_waiting_is_held(self):
        app = self.open_held()
        self.add("a")
        self.add("single.txt")
        put(self.gwangju, "single.txt", b"changed after the approval", NEW + 5)
        self.release()
        self.assertNotIn("single.txt", snapshot(self.seoul))
        self.assertEqual([item.path for item in app.pending_items], ["single.txt"])

    def test_the_same_files_are_not_queued_twice(self):
        app = self.open_held()
        self.add("a")
        self.add("a")
        self.assertEqual(app.queue, [])
        self.assertTrue([text for text in self.hints() if "이미 대기열에" in text])
        self.release()

    def test_cancelling_the_close_leaves_the_queue_working(self):
        app = self.open_held()
        self.add("a")
        self.add("b")
        app.close_requested = True   # 조회 중에 닫기를 눌렀던 상태
        app.remote_cancel.set()
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=False)):
            app.close()
        self.assertFalse(app.close_requested)
        self.assertFalse(app.remote_cancel.is_set())
        self.release()
        self.assertEqual(set(snapshot(self.seoul)), {"a/a1.txt", "a/a2.txt", "b/b1.txt", "b/b2.txt"})

    def test_the_screen_is_not_read_again_while_the_next_one_runs(self):
        app = self.open_held()
        self.gate.set()
        second = Event()
        original = app.runner_remote.execute
        started = []

        def one_at_a_time(*args, **kwargs):
            started.append(True)
            if len(started) == 2:
                self.assertTrue(second.wait(30))
            return original(*args, **kwargs)

        app.runner_remote.execute = one_at_a_time
        self.addCleanup(second.set)
        self.gate.clear()
        self.add("a")
        self.add("b")
        with patch.object(app, "refresh", wraps=app.refresh) as refresh:
            self.gate.set()
            self.pump(lambda: len(started) == 2)
            refresh.assert_not_called()
            second.set()
            self.settle()
            refresh.assert_called()

    def test_stop_ends_the_current_one_and_the_next_still_runs(self):
        app = self.open_held()
        self.add("a")
        self.add("b")
        app.stop_work()
        self.release()
        self.assertEqual(set(snapshot(self.seoul)), {"b/b1.txt", "b/b2.txt"})
        self.assertEqual(sorted(item.path for item in app.pending_items), ["a/a1.txt", "a/a2.txt"])

    def test_closing_with_tasks_waiting_keeps_them_in_the_saved_list(self):
        app = self.open_held()
        self.add("a")
        self.add("b")
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=False)):
            app.close()
        self.assertEqual(self.queued(), ["작업 폴더"], "취소하면 그대로")
        with patch.object(local.messagebox, "Popup", return_value=Mock(result=True)), \
                patch.object(app, "root", wraps=app.root) as root:
            root.destroy = Mock()
            app.close()
            self.assertEqual(app.queue, [])
            self.assertTrue(app.running.control.stopped.is_set())
            self.gate.set()
            self.pump(lambda: app.running is None)
        self.assertEqual(sorted(item.path for item in app.pending_items),
                         ["a/a1.txt", "a/a2.txt", "b/b1.txt", "b/b2.txt"])
        self.assertEqual(snapshot(self.seoul), {})
