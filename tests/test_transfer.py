import os
from collections import deque
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, main
from unittest.mock import Mock, patch

from filetransfer import transfer
from filetransfer.ui import local as app
from filetransfer.ui.feedback import result_rows


class TransferTests(TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(sandbox.cleanup)
        base = Path(sandbox.name)
        source_dir, target_dir = base / "gwangju", base / "seoul"
        source_dir.mkdir()
        target_dir.mkdir()
        self.source = source_dir / "씬 파일.txt"
        self.target = target_dir / self.source.name
        self.source.write_bytes(b"gwangju source")
        # 새 파일 1개도 확인 창을 거친다. 따로 보지 않는 시험에서는 '가져오기'로 답한다.
        confirming = patch.object(app, "BatchConfirmDialog", return_value=Mock(result=True))
        self.confirmation = confirming.start()
        self.addCleanup(confirming.stop)

    def copy(self):
        return transfer.copy_file(self.source, self.target, transfer.inspect_file(self.source),
                                  transfer.inspect_file(self.target))

    def make_app(self):
        ui = app.TransferApp.__new__(app.TransferApp)
        ui.source, ui.target = self.source.parent, self.target.parent
        ui.roots = {"광주": ui.source, "서울": ui.target}
        ui.relative = Path()
        ui.open_paths = set()
        ui.local_site = "서울"
        ui.source_site, ui.target_site = "광주", "서울"
        ui.remote, ui.waiting, ui.peer_waiting, ui.close_requested, ui.busy = None, False, False, False, False
        ui.seq_job, ui.seq, ui.mode, ui.mode_buttons, ui.drive_site = None, None, "normal", (), None
        ui.activity_start = None
        ui.warning_open = False
        ui.stop_button = Mock()
        ui.deep, ui.deep_key, ui.deep_stop, ui.scanning = None, None, Event(), False
        ui.sort = None
        ui.control, ui.pausable, ui.phase, ui.asking = transfer.TransferControl(), False, "", False
        ui.close_after_job, ui.seq_retry, ui.pause_button = False, None, Mock()
        for widget in ("root", "gwangju", "seoul", "status", "executor",
                       "path", "picker_label", "work_path", "direction", "site_choice",
                       "progress_bar", "progress_label", "hide_same", "only_missing", "log", "results",
                       "failed_button", "only_missing_button", "source_label", "target_label", "filters", "feedback",
                       "transfer_button", "hide_same_button", "select_visible_button", "title_label", "notices"):
            setattr(ui, widget, Mock())
        ui.hide_same.get.return_value = False
        ui.only_missing.get.return_value = False
        ui.panes = {"광주": ui.gwangju, "서울": ui.seoul}
        for pane in ui.panes.values():
            pane.tree.selection.return_value = ()
            pane.chosen.side_effect = lambda pane=pane: app.FilePane.chosen(pane)  # the real filter on the fake tree
        ui.path.get.return_value = str(ui.target)
        ui.path.set.side_effect = lambda value: setattr(ui.path.get, "return_value", value)
        ui.job = None
        ui.failed_items = ()
        ui.failed_policy = None
        ui.progress_updates = deque(maxlen=1)
        ui.file_updates = deque(maxlen=1)
        ui.log_updates = SimpleQueue()
        ui.batch_entries = []
        ui.busy_warned = set()
        ui.record = Mock()
        ui.set_busy = Mock()
        ui.render_breadcrumbs = Mock()
        self.assertTrue(ui.refresh(self.source.name))
        return ui

    def test_apply_new_folder_and_reset_retry(self):
        ui = self.make_app()
        relative = Path("S") / "assets"
        other = self.target.parent / relative
        other.mkdir(parents=True)
        source = self.source.parent / relative
        source.mkdir(parents=True)
        (source / "model.txt").write_text("dummy")
        with patch.object(app.filedialog, "askdirectory", return_value=other.as_posix()):
            ui.browse()
        self.assertEqual(ui.target, other)
        self.assertEqual(ui.source, source)
        self.assertEqual(ui.source_files.keys(), {"model.txt"})
        self.assertEqual(ui.gwangju.update.call_args.kwargs["comparisons"], {"model.txt": "서울 없음"})

    def test_unapplied_path_blocks_transfer(self):
        ui = self.make_app()
        ui.path.get.return_value = str(self.target.parent / "new destination")
        with patch.object(ui, "hint") as hint:
            ui.start(self.source.name)
        hint.assert_called_once()
        self.assertIn("Enter", hint.call_args.args[0])
        ui.executor.submit.assert_not_called()

    def test_paths_outside_selected_site_are_rejected(self):
        ui = self.make_app()
        ui.path.get.return_value = str(self.source.parent)
        with patch.object(app.messagebox, "showerror") as error:
            ui.apply_path()
        error.assert_called_once()
        self.assertEqual(ui.target, self.target.parent)

    def test_refresh_applies_entered_path_and_shows_missing_counterpart(self):
        ui = self.make_app()
        selected = self.target.parent / "S" / "work"
        selected.mkdir(parents=True)
        (selected / "seoul.txt").write_text("dummy")
        ui.path.get.return_value = str(selected)
        self.assertTrue(ui.apply_path())
        self.assertEqual(ui.source, self.source.parent / "S" / "work")
        self.assertEqual(ui.seoul.update.call_args.kwargs["comparisons"], {"seoul.txt": "광주 없음"})
        self.assertFalse(ui.gwangju.update.call_args.kwargs["exists"])

    def test_work_drive_path_resolves_inside_site_root(self):
        work = self.target.parent / "S" / "assets"
        work.mkdir(parents=True)
        self.assertEqual(app.mapped_relative(r"S:\assets", self.target.parent), Path("S", "assets"))

    def test_switch_site_reverses_default_direction_and_keeps_relative_path(self):
        ui = self.make_app()
        relative = Path("S", "assets")
        (self.target.parent / relative).mkdir(parents=True)
        (self.source.parent / relative).mkdir(parents=True)
        ui.apply_path(str(self.target.parent / relative))
        ui.site_choice.get.return_value = "광주"
        ui.change_site()
        self.assertEqual(ui.local_site, "광주")
        self.assertEqual(ui.relative, relative)
        self.assertEqual(ui.source, self.target.parent / relative)
        self.assertEqual(ui.target, self.source.parent / relative)
        self.assertEqual(ui.path.get(), str(ui.target))
        ui.only_missing_button.configure.assert_called_with(text="광주에 없는 파일·폴더만 보기")

    def test_reverse_transfer_copies_only_to_the_same_work_path(self):
        ui = self.make_app()
        relative = Path("S", "assets")
        for root in ui.roots.values():
            (root / relative).mkdir(parents=True)
        seoul_file = ui.roots["서울"] / relative / "layout.txt"
        seoul_file.write_bytes(b"from seoul")
        ui.apply_path(str(seoul_file.parent))
        ui.direction.get.return_value = "서울 → 광주"
        ui.change_direction()
        ui.start(seoul_file.name)
        copy, *args = ui.executor.submit.call_args.args
        self.assertEqual(copy(*args).status, "성공")
        self.assertEqual((ui.roots["광주"] / relative / seoul_file.name).read_bytes(), b"from seoul")
        self.assertFalse((ui.roots["광주"] / seoul_file.name).exists())

    def test_expansion_loads_both_sides_and_refresh_restores_selection(self):
        for root in (self.source.parent, self.target.parent):
            (root / "assets" / "child").mkdir(parents=True)
        (self.source.parent / "assets" / "scene.txt").write_text("dummy")
        ui = self.make_app()
        self.assertNotIn("assets/scene.txt", ui.source_files)
        ui.gwangju.tree.focus.return_value = "assets"
        ui.change_expansion("광주", True)
        self.assertEqual(ui.open_paths, {"assets"})
        self.assertIn("assets/scene.txt", ui.source_files)
        self.assertEqual(ui.seoul.update.call_args.kwargs["opened"], {"assets"})
        self.assertEqual(ui.gwangju.update.call_args.kwargs["folder_counts"], {"assets": 2})
        self.assertEqual(ui.gwangju.update.call_args.kwargs["comparisons"]["assets"], "하위에 바뀐 파일 1개")
        self.assertTrue(ui.refresh(("assets/scene.txt",)))
        self.assertEqual(ui.gwangju.update.call_args.args[2], ("assets/scene.txt",))
        self.assertEqual(ui.seoul.update.call_args.kwargs["opened"], {"assets"})

    def test_single_nested_file_uses_its_matching_parent(self):
        for root in (self.source.parent, self.target.parent):
            (root / "assets").mkdir()
        (self.source.parent / "assets" / "scene.txt").write_bytes(b"nested")
        ui = self.make_app()
        ui.open_paths = {"assets"}
        ui.refresh()
        ui.start("assets/scene.txt")
        copy, *args = ui.executor.submit.call_args.args
        self.assertEqual(copy(*args).status, "성공")
        self.assertEqual((self.target.parent / "assets" / "scene.txt").read_bytes(), b"nested")

    def test_comparison_shows_newer_site_and_size_difference(self):
        self.target.write_bytes(b"small")
        older = 1_760_000_000_000_000_000
        os.utime(self.target, ns=(older, older))
        os.utime(self.source, ns=(older + 1_000_000_000, older + 1_000_000_000))
        ui = self.make_app()
        status = ui.gwangju.update.call_args.kwargs["comparisons"][self.source.name]
        self.assertEqual(status, "광주 최신 · 크기 다름")
        self.assertEqual(ui.seoul.update.call_args.kwargs["comparisons"][self.target.name], status)

    def test_source_filters_keep_changed_and_missing_files_without_refreshing_snapshot(self):
        self.target.write_bytes(self.source.read_bytes())
        same_time = self.source.stat().st_mtime_ns
        os.utime(self.target, ns=(same_time, same_time))
        (self.source.parent / "changed.txt").write_bytes(b"new")
        (self.target.parent / "changed.txt").write_bytes(b"old content")
        (self.source.parent / "missing.txt").write_bytes(b"missing")
        (self.source.parent / "folder").mkdir()
        (self.target.parent / "folder").mkdir()
        ui = self.make_app()
        snapshot = ui.source_files

        ui.hide_same.get.return_value = True
        ui.apply_filters()
        shown = ui.gwangju.update.call_args.args[0]
        self.assertEqual(set(shown), {"changed.txt", "missing.txt"})
        self.assertEqual(set(ui.seoul.update.call_args.args[0]), {"changed.txt"})  # 받는 쪽도 숨긴다
        self.assertIs(ui.source_files, snapshot)

        ui.only_missing.get.return_value = True
        ui.apply_filters()
        self.assertEqual(set(ui.gwangju.update.call_args.args[0]), {"missing.txt"})

    def test_filters_hide_folders_with_nothing_to_show_below_them(self):
        def put(root, relative, data, when=None):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if when:
                os.utime(path, ns=(when, when))

        when = 1_700_000_000_000_000_000
        src, dst = self.source.parent, self.target.parent
        put(src, "same_only/a.txt", b"x", when); put(dst, "same_only/a.txt", b"x", when)
        put(src, "has_missing/deep/new.txt", b"n"); (dst / "has_missing" / "deep").mkdir(parents=True)
        put(src, "has_changed/c.txt", b"new!", when); put(dst, "has_changed/c.txt", b"old", when)
        put(src, "whole_folder_missing/m.txt", b"m")
        (src / "empty_on_both").mkdir(); (dst / "empty_on_both").mkdir()
        ui = self.make_app()

        ui.hide_same.get.return_value = True
        ui.apply_filters()
        shown = set(ui.gwangju.update.call_args.args[0])
        self.assertEqual({name for name in shown if "/" not in name} - {self.source.name},
                         {"has_missing", "has_changed", "whole_folder_missing"})

        ui.hide_same.get.return_value = False
        ui.only_missing.get.return_value = True
        ui.apply_filters()
        shown = set(ui.gwangju.update.call_args.args[0])
        self.assertEqual({name for name in shown if "/" not in name} - {self.source.name},
                         {"has_missing", "whole_folder_missing"})

    def test_folders_stay_visible_when_their_content_cannot_be_checked(self):
        (self.source.parent / "folder").mkdir()
        (self.target.parent / "folder").mkdir()
        ui = self.make_app()
        ui.only_missing.get.return_value = True
        with patch.object(app, "list_files", side_effect=OSError("권한 없음")):
            ui.apply_filters()
        self.assertIn("folder", ui.gwangju.update.call_args.args[0])

    def test_items_left_unprocessed_are_recorded_as_pending_not_dropped(self):
        ui = self.make_app()
        plan = [Mock(relative=Path(name)) for name in ("a.txt", "b.txt", "c.txt")]
        task = app.Task("get", "광주", "서울", where="작업 폴더", unit="항목", number=3, size=0, rule_label="신규 파일만",
                        fn=None, plan=plan, policy="new", target_root=ui.target)
        task.future = Mock()
        task.future.result.side_effect = OSError("연결이 끊겼습니다")
        ui.running, ui.queue, ui.finished = task, [], []
        ui.batch_entries = [(Path("a.txt"), app.TransferResult("성공", "복사"))]
        with patch.object(app.messagebox, "showwarning") as warning:
            ui.finish_task(task)
        warning.assert_not_called()   # 창 대신 알림 띠가 "완료"가 아니라 받지 못한 항목을 알린다
        ui.notices.add_mine.assert_called_once()
        counts = ui.notices.add_mine.call_args.args[0]
        self.assertEqual((counts["성공"], counts["보류"]), (1, 2))
        results = ui.feedback.set_results.call_args.args[0]
        pending = [(path, result.status) for path, result in results if result.status == "보류"]
        self.assertEqual({str(path) for path, _ in pending}, {"b.txt", "c.txt"})
        self.assertEqual(set(map(str, ui.failed_items)), {"b.txt", "c.txt"})

    def test_chosen_overwrite_rule_is_applied_to_every_same_name_file(self):
        from dataclasses import dataclass
        from filetransfer.transfer import BatchItem, FileState, apply_policy

        def state(modified, size=10):
            return FileState(size, modified, modified, 0, 0, 0o100644, False)

        newer, older, same, new = state(200), state(100), state(100), None
        plan = [BatchItem(Path("newer.png"), newer, older), BatchItem(Path("older.png"), older, newer),
                BatchItem(Path("same.png"), same, same), BatchItem(Path("new.png"), newer, new)]
        status = lambda policy: {str(i.relative): (i.result.status if i.result else "복사")
                                 for i in apply_policy(plan, policy)}
        self.assertEqual(set(status("all").values()), {"복사"})
        self.assertEqual(status("new"), {"newer.png": "건너뜀", "older.png": "건너뜀", "same.png": "건너뜀", "new.png": "복사"})
        self.assertEqual(status("newer"), {"newer.png": "복사", "older.png": "건너뜀", "same.png": "건너뜀", "new.png": "복사"})

    def test_select_visible_uses_only_displayed_source_rows(self):
        ui = self.make_app()
        ui.gwangju.tree.get_children.return_value = ("missing-1.txt", "missing-2.txt")
        ui.gwangju.tree.item.return_value = False
        self.assertEqual(ui.select_visible_shortcut("광주"), "break")
        self.assertIsNone(ui.select_visible_shortcut("서울"))
        ui.gwangju.tree.selection_set.assert_called_once_with("missing-1.txt", "missing-2.txt")
        ui.seoul.tree.selection_set.assert_not_called()

    def test_transfer_requires_existing_matching_parent(self):
        ui = self.make_app()
        relative = Path("S", "assets")
        (self.source.parent / relative).mkdir(parents=True)
        (self.source.parent / relative / self.source.name).write_text("dummy")
        ui.site_choice.get.return_value = "광주"
        ui.change_site()
        ui.direction.get.return_value = "광주 → 서울"
        ui.change_direction()
        ui.apply_path(str(self.source.parent / relative))
        with patch.object(app.messagebox, "showwarning") as warning:
            ui.start(self.source.name)
        warning.assert_called_once()
        ui.executor.submit.assert_not_called()
        self.assertFalse((self.target.parent / relative).exists())

    def test_new_file(self):
        self.assertEqual(self.copy().status, "성공")
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.target.stat().st_mtime_ns, self.source.stat().st_mtime_ns)

    def test_batch_reports_intermediate_progress_by_bytes(self):
        self.source.write_bytes(b"a" * (2 * 1024 * 1024))
        empty = self.source.parent / "empty.txt"
        empty.touch()
        plan = transfer.plan_batch(self.source.parent, self.target.parent,
                                   (self.source.name, empty.name), "new")
        updates = []
        results = transfer.execute_batch(self.source.parent, self.target.parent, plan,
                                         progress=lambda copied, total: updates.append((copied, total)))
        self.assertEqual([result.status for _, result in results], ["성공", "성공"])
        total = self.source.stat().st_size + 1
        self.assertIn((1024 * 1024, total), updates)
        self.assertEqual(updates[-1], (total, total))

    def test_result_panel_lists_all_items_and_puts_attention_first(self):
        ui = self.make_app()
        ui.record_results([
            ("copied.txt", transfer.TransferResult("성공", "copied")),
            ("skipped.txt", transfer.TransferResult("건너뜀", "skipped")),
            ("failed.txt", transfer.TransferResult("실패", "locked")),
            ("held.txt", transfer.TransferResult("보류", "changed")),
        ])
        entries = ui.feedback.set_results.call_args.args[0]
        self.assertEqual([name for name, _ in result_rows(entries)],
                         ["failed.txt", "held.txt", "skipped.txt", "copied.txt"])
        self.assertEqual([name for name, _ in result_rows(entries, "실패")], ["failed.txt"])
        self.assertIn("총 4개 · 1개 성공 · 1개 건너뜀 · 1개 보류 · 1개 실패",
                      ui.feedback.add_logs.call_args.args[0][0][1])

    def test_batch_reports_each_finished_file_to_separate_log(self):
        self.target.write_bytes(b"leave this in place")
        (self.source.parent / "new.txt").write_bytes(b"new")
        plan = transfer.plan_batch(self.source.parent, self.target.parent,
                                   (self.source.name, "new.txt"), "new")
        ui = self.make_app()
        results = transfer.execute_batch(self.source.parent, self.target.parent, plan,
                                         on_result=ui.log_updates.put)
        ui.drain_log()
        lines = ui.feedback.add_logs.call_args.args[0]
        log_text = "\n".join(line for _, line, _ in lines)
        self.assertIn(f"[건너뜀] {self.source.name}", log_text)
        self.assertIn("[성공 · 신규 복사] new.txt", log_text)
        self.assertEqual(ui.batch_entries, results)
        ui.record_results(results)
        self.assertIn("총 2개 · 1개 성공 (신규 복사 1개) · 1개 건너뜀",
                      ui.feedback.add_logs.call_args.args[0][0][1])

    def test_summary_and_log_distinguish_created_files_from_overwrites(self):
        self.target.write_bytes(b"old")
        (self.source.parent / "new.txt").write_bytes(b"new")
        plan = transfer.plan_batch(self.source.parent, self.target.parent,
                                   (self.source.name, "new.txt"), "all")
        results = transfer.execute_batch(self.source.parent, self.target.parent, plan)
        ui = self.make_app()
        ui.write_log(results)
        ui.record_results(results)
        log_entries = ui.feedback.add_logs.call_args_list
        self.assertIn("[성공 · 덮어쓰기]", log_entries[-2].args[0][0][1])
        self.assertIn("[성공 · 신규 복사]", log_entries[-2].args[0][1][1])
        summary = "총 2개 · 2개 성공 (신규 복사 1개, 덮어쓰기 1개)"
        self.assertIn(summary, log_entries[-1].args[0][0][1])
        self.assertEqual(ui.feedback.set_results.call_args.args[-1], {"신규 복사": 1, "덮어쓰기": 1})

    def test_failed_entries_keep_their_status_in_both_views(self):
        ui = self.make_app()
        failure = ("bad.txt", transfer.TransferResult("실패", "locked"))
        ui.write_log([failure])
        ui.record_results([failure])
        _, message, status = ui.feedback.add_logs.call_args_list[-2].args[0][0]
        self.assertEqual((message, status), ("[실패] bad.txt  locked", "실패"))
        self.assertEqual(ui.feedback.set_results.call_args.args[0], [failure])

    def test_batch_continues_after_failure_and_retries_only_failed_nested_path(self):
        folder = self.source.parent / "project"
        folder.mkdir()
        (folder / "a.txt").write_bytes(b"first")
        (folder / "b.txt").write_bytes(b"second")
        plan = transfer.plan_batch(self.source.parent, self.target.parent, ("project",), "new")
        copy_file = transfer.copy_file

        def copy_with_failure(source, *args, **kwargs):
            if source.name == "a.txt":
                raise PermissionError("locked")
            return copy_file(source, *args, **kwargs)

        with patch.object(transfer, "copy_file", side_effect=copy_with_failure):
            results = transfer.execute_batch(self.source.parent, self.target.parent, plan)

        self.assertEqual([result.status for _, result in results], ["실패", "성공"])
        failed = tuple(path for path, result in results if result.status == "실패")
        ui = self.make_app()
        ui.start_batch = Mock()
        ui.set_failed_items(failed, "new")
        ui.retry_failed()
        ui.start_batch.assert_called_once_with((Path("project", "a.txt"),), policy="new")

        retry_plan = transfer.plan_batch(self.source.parent, self.target.parent, failed, "new")
        _, result = transfer.execute_batch(self.source.parent, self.target.parent, retry_plan)[0]
        self.assertEqual(result.status, "성공")
        self.assertEqual((self.target.parent / "project" / "a.txt").read_bytes(), b"first")
        self.assertEqual((self.target.parent / "project" / "b.txt").read_bytes(), b"second")

    def test_batch_copies_folder_and_selected_file_without_deleting_target_only_files(self):
        folder = self.source.parent / "project"
        (folder / "scenes").mkdir(parents=True)
        (folder / "empty").mkdir()
        (folder / "scenes" / "scene.txt").write_bytes(b"scene")
        target_only = self.target.parent / "seoul-only.txt"
        target_only.write_bytes(b"keep")
        plan = transfer.plan_batch(self.source.parent, self.target.parent,
                                   ("project", self.source.name), "new")
        self.assertFalse((self.target.parent / "project").exists())
        results = transfer.execute_batch(self.source.parent, self.target.parent, plan)
        self.assertEqual([result.status for _, result in results], ["성공"] * 3)
        self.assertEqual((self.target.parent / "project" / "scenes" / "scene.txt").read_bytes(), b"scene")
        self.assertTrue((self.target.parent / "project" / "empty").is_dir())
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertEqual(target_only.read_bytes(), b"keep")

    def test_batch_newer_rule_follows_the_modification_time_only(self):
        base = 1_760_000_000_000_000_000
        for index, (difference, source_bytes, target_bytes) in enumerate((
            (1, b"a", b"bb"),
            (0, b"a", b"bb"),
            (0, b"aa", b"b"),
            (-1, b"aa", b"b"),
            (0, b"a", b"b"),
        )):
            source = self.source.parent / str(index)
            target = self.target.parent / str(index)
            source.write_bytes(source_bytes)
            target.write_bytes(target_bytes)
            modified = base + difference * 1_000_000_000
            os.utime(source, ns=(modified, modified))
            os.utime(target, ns=(base, base))
        expected = {"new": [], "all": ["0", "1", "2", "3", "4"],
                    "newer": ["0"]}
        for policy, eligible in expected.items():
            with self.subTest(policy=policy):
                plan = transfer.plan_batch(self.source.parent, self.target.parent,
                                           ("0", "1", "2", "3", "4"), policy)
                self.assertEqual([str(item.relative) for item in plan if item.result is None], eligible)

    def test_batch_holds_target_changed_after_confirmation_snapshot(self):
        self.target.write_bytes(b"seoul original")
        plan = transfer.plan_batch(self.source.parent, self.target.parent, (self.source.name,), "all")
        self.target.write_bytes(b"seoul edited")
        [(_, result)] = transfer.execute_batch(self.source.parent, self.target.parent, plan)
        self.assertEqual(result.status, "보류")
        self.assertEqual(self.target.read_bytes(), b"seoul edited")

    def test_multiple_selection_dispatches_to_batch(self):
        ui = self.make_app()
        names = (self.source.name, "another.txt")
        ui.gwangju.tree.selection.return_value = names
        ui.start_batch = Mock()
        ui.start()
        ui.start_batch.assert_called_once_with(names)

    def test_overwrite_choices(self):
        self.target.write_bytes(b"seoul original")
        for choice, status in (("skip", "건너뜀"), ("cancel", "보류"), ("overwrite", "성공")):
            with self.subTest(choice=choice):
                ui = self.make_app()
                with patch.object(app, "OverwriteDialog", return_value=Mock(result=choice)) as dialog:
                    ui.start(self.source.name)
                dialog.assert_called_once_with(ui.root, self.source.name,
                                               transfer.inspect_file(self.source),
                                               transfer.inspect_file(self.target), "광주", "서울")
                if choice == "overwrite":
                    fn, *args = ui.executor.submit.call_args.args
                    self.assertEqual(fn(*args).status, status)
                    self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
                else:
                    self.assertEqual(ui.record.call_args.args[1].status, status)
                    ui.executor.submit.assert_not_called()
                    self.assertEqual(self.target.read_bytes(), b"seoul original")

    def test_same_metadata_batch_can_override_rule_or_leave_target_unchanged(self):
        for choice, policy, status in ((True, "new", "성공"), (False, "all", "건너뜀"), (None, "new", "보류")):
            with self.subTest(choice=choice, policy=policy):
                answer = None if choice is None else (policy, False, choice)
                self.source.write_bytes(b"AAA")
                self.target.write_bytes(b"BBB")
                same_time = self.source.stat().st_mtime_ns
                os.utime(self.target, ns=(same_time, same_time))
                ui = self.make_app()
                plan = transfer.plan_batch(ui.source, ui.target, (self.source.name,), "all")
                ui.job = Mock()
                ui.job.done.return_value = True
                ui.job.result.return_value = plan
                with (patch.object(app, "OverwriteChoiceDialog", return_value=Mock(result=answer)) as dialog,
                      patch.object(app, "BatchConfirmDialog") as second):
                    ui.confirm_batch((self.source.name,), policy, [])
                self.assertEqual(dialog.call_args.args[2], 1)   # 같아 보이는 파일 수가 창에 전달된다
                second.assert_not_called()
                if choice is None:
                    ui.executor.submit.assert_not_called()
                    self.assertEqual(ui.record.call_args.args[1].status, status)
                else:
                    fn, *args = ui.executor.submit.call_args.args
                    self.assertEqual(fn(*args)[0][1].status, status)
                self.assertEqual(self.target.read_bytes(), b"AAA" if choice else b"BBB")

    def test_same_name_files_always_ask_for_a_rule_and_cancel_means_nothing_is_copied(self):
        self.source.write_bytes(b"AAA")
        self.target.write_bytes(b"BBBB")
        for chosen, expected in (("all", "성공"), ("new", "건너뜀"), (None, None)):
            with self.subTest(chosen=chosen):
                self.source.write_bytes(b"AAA")
                self.target.write_bytes(b"BBBB")
                os.utime(self.source, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
                os.utime(self.target, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
                ui = self.make_app()
                plan = transfer.plan_batch(ui.source, ui.target, (self.source.name,), "all")
                ui.job = Mock()
                ui.job.done.return_value = True
                ui.job.result.return_value = plan
                ui.executor.reset_mock()
                answer = None if chosen is None else (chosen, False, False)
                with (patch.object(app, "OverwriteChoiceDialog", return_value=Mock(result=answer)) as dialog,
                      patch.object(app, "BatchConfirmDialog", return_value=Mock(result=True))):
                    ui.confirm_batch((self.source.name,), "new", [])
                dialog.assert_called_once()
                if chosen is None:
                    ui.executor.submit.assert_not_called()
                    self.assertEqual(ui.record.call_args.args[1].status, "보류")
                    self.assertEqual(self.target.read_bytes(), b"BBBB")
                else:
                    fn, *args = ui.executor.submit.call_args.args
                    self.assertEqual(fn(*args)[0][1].status, expected)

    def test_only_a_chosen_overwrite_rule_approves_files_without_history(self):
        self.source.write_bytes(b"AAA")
        self.target.write_bytes(b"BBBB")
        os.utime(self.source, ns=(2_000_000_000_000_000_000,) * 2)
        os.utime(self.target, ns=(1_000_000_000_000_000_000,) * 2)
        for chosen, approved in (("all", True), ("newer", True), ("new", False)):
            with self.subTest(chosen=chosen):
                ui = self.make_app()
                ui.job = Mock()
                ui.job.done.return_value = True
                ui.job.result.return_value = transfer.plan_batch(ui.source, ui.target, (self.source.name,), "all")
                ui.executor.reset_mock()
                with (patch.object(app, "OverwriteChoiceDialog", return_value=Mock(result=(chosen, False, False))),
                      patch.object(app, "BatchConfirmDialog", return_value=Mock(result=True))):
                    ui.confirm_batch((self.source.name,), "new", [])
                self.assertIs(ui.executor.submit.call_args.args[2], approved)

    def test_each_rule_shows_how_many_files_it_would_receive_and_replace(self):
        def state(modified):
            return transfer.FileState(1, modified, modified, 0, 0, 0o100644, False)

        plan = [transfer.BatchItem(Path("new"), state(2)), transfer.BatchItem(Path("older_here"), state(5), state(1)),
                transfer.BatchItem(Path("newer_here"), state(1), state(5)),
                transfer.BatchItem(Path("error"), result=transfer.TransferResult("실패", ""))]
        previews = app.rule_previews(plan, plan[1:3])
        self.assertTrue(previews["all"].startswith("총 3개 중 2개 받기  ·  덮어쓰기 1개, 신규 1개, 그대로 두기 1개"))
        self.assertIn("1개는 아래에서 고를 때만", previews["all"])
        self.assertTrue(app.rule_previews(plan, plan[1:3], older=True)["all"].startswith(
            "총 3개 중 3개 받기  ·  덮어쓰기 2개"))
        self.assertTrue(previews["newer"].startswith("총 3개 중 2개 받기  ·  덮어쓰기 1개, 신규 1개, 그대로 두기 1개"))
        self.assertTrue(previews["new"].startswith("총 3개 중 1개 받기  ·  덮어쓰기 0개, 신규 1개, 그대로 두기 2개"))

    def test_no_rule_question_when_no_same_name_file_exists(self):
        self.target.unlink(missing_ok=True)
        ui = self.make_app()
        plan = transfer.plan_batch(ui.source, ui.target, (self.source.name,), "all")
        ui.job = Mock()
        ui.job.done.return_value = True
        ui.job.result.return_value = plan
        with (patch.object(app, "OverwriteChoiceDialog") as dialog,
              patch.object(app, "BatchConfirmDialog", return_value=Mock(result=True))):
            ui.confirm_batch((self.source.name,), "new", [])
        dialog.assert_not_called()

    def test_source_change_and_new_target_require_confirmation(self):
        ui = self.make_app()
        self.source.write_bytes(b"updated source and size")
        self.target.write_bytes(b"new seoul file")
        with patch.object(app.messagebox, "askyesno", return_value=False) as confirm:
            ui.start(self.source.name)
        details = confirm.call_args.args[1]
        self.assertIn("광주 원본 변경됨", details)
        self.assertIn("서울 대상 변경됨", details)
        ui.executor.submit.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"new seoul file")

    def test_deleted_source_and_retry(self):
        ui = self.make_app()
        self.source.unlink()
        with patch.object(app.messagebox, "showwarning") as warning:
            ui.start(self.source.name)
        warning.assert_called_once()
        ui.executor.submit.assert_not_called()
        self.source.write_bytes(b"restored")
        with patch.object(app.messagebox, "askyesno") as separate:
            ui.start(self.source.name)
        separate.assert_not_called()                      # 바뀐 내용은 확인 창 안에서 알린다
        self.confirmation.assert_called_once()
        self.assertIn("광주 원본 변경됨", self.confirmation.call_args.args[1])
        ui.executor.submit.assert_called_once()

    def test_changes_during_copy_preserve_existing_target(self):
        copy_bytes = transfer.shutil.copyfileobj
        for changed_path in (self.source, self.target):
            with self.subTest(path=changed_path):
                self.source.write_bytes(b"gwangju source")
                self.target.write_bytes(b"seoul original")
                expected_content = b"seoul original" if changed_path == self.source else b"edited"

                def copy_and_edit(reader, writer, length):
                    copy_bytes(reader, writer, length)
                    changed_path.write_bytes(b"edited")

                with patch.object(transfer.shutil, "copyfileobj", side_effect=copy_and_edit):
                    result = self.copy()
                self.assertEqual(result.status, "보류", result.reason)
                self.assertEqual(self.target.read_bytes(), expected_content, result.reason)
                self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_target_replacement_error_preserves_existing_file(self):
        self.target.write_bytes(b"seoul original")
        with patch.object(Path, "replace", side_effect=PermissionError("sharing violation")):
            result = self.copy()
        self.assertEqual(result.status, "실패")
        self.assertIn("sharing violation", result.reason)
        self.assertEqual(self.target.read_bytes(), b"seoul original")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])


if __name__ == "__main__":
    main()
