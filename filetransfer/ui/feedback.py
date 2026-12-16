from collections import Counter
from datetime import datetime
import os
from pathlib import Path
import re
import tkinter as tk
from tkinter import ttk

from . import popup as messagebox
from . import theme
from .keyboard import CellTip, cell_text, hover_rows, popup_menu, truncated


STATUSES = ("전체", "성공", "건너뜀", "보류", "실패")
PENDING = "남은 항목"          # 필터 단추 하나가 더 있다: 받지 못해 저장해 둔 항목(껐다 켜도 남는다, CTL-06)
CHIPS = (*STATUSES, PENDING)
QUEUE = "대기열"             # 지금 도는 작업과 차례를 기다리는 작업
QUEUE_HEADING = "위에서부터 차례로 합니다 · 대기 중인 줄은 골라서 취소할 수 있습니다 · 지금 작업은 '중단'으로 멈춥니다"
PENDING_HEADING = "껐다 켜도 유지됩니다 · 다시 해서 성공하면 자동으로 사라집니다 · 줄을 오른쪽 버튼으로 누르면 복사 / 목록에서 삭제"
RESULT_ORDER = {status: index for index, status in enumerate(reversed(STATUSES[1:]))}
ALL_JOBS = "전체 기록"
JOB_START = "▶ 전송 시작 · "
JOB_END = ("일괄 전송 종료 · ", "전송 결과 · ")
DETAIL_HINT = "줄을 누르면 전체 경로와 사유가 여기에 나옵니다."
FILE_LOG = re.compile(r"^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})(?:[,.]\d+)?\s+(.*)$")
LOG_STATUS = re.compile(r"^\[(성공|건너뜀|보류|실패)(?: · [^\]]+)?\]")
# 화면에서는 "복사했습니다." 뒤에 붙은 대상 전체 경로를 줄여 한 줄에 담는다. 로그 파일에는 그대로 남는다.
COPIED_PATH = re.compile(r"(복사했습니다\.)\s+\S.*$")


def result_rows(entries, status="전체"):
    return sorted((entry for entry in entries if status == "전체" or entry[1].status == status),
                  key=lambda entry: RESULT_ORDER.get(entry[1].status, len(RESULT_ORDER)))


def recent_log_lines(path, count=200):
    try:
        with path.open("rb") as stream:
            position = stream.seek(0, os.SEEK_END)
            chunks = []
            lines = 0
            while position and lines <= count:
                size = min(8192, position)
                position -= size
                stream.seek(position)
                chunk = stream.read(size)
                chunks.append(chunk)
                lines += chunk.count(b"\n")
    except OSError:
        return []
    return b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()[-count:]


class Feedback:
    def __init__(self, result_panel, log_panel, log_path):
        self.log_path = log_path
        self.entries = []
        self.shown = {}
        self.status = "전체"
        self.target = None
        self.filter_buttons = {}
        self.jobs = {}          # 번호 -> 목록에 보일 이름
        self.job = 0            # 지금 기록 중인 전송(0: 없음)
        self.view_job = 0       # 보고 있는 전송(0: 전체)
        self.log_tags = {}      # 태그 -> (전송 번호, 상태)
        self.follow = True      # 새 줄이 오면 맨 아래로
        self.pending_items = []     # 저장해 둔 남은 항목(PendingItem)
        self.pending_shown = {}     # 표의 줄 -> PendingItem
        self.on_delete = None       # 남은 항목을 목록에서 지울 때 부르는 함수(확인은 부른 쪽이 받는다)
        self.queue_rows = []        # (번호, 순서, 내용, 상태, 보내기인지)
        self.queue_shown = {}       # 표의 줄 -> 작업 번호(대기 중인 것)
        self.on_cancel = None       # 대기 작업을 취소할 때 부르는 함수([번호])
        self.on_view = None         # 대기열을 보기 시작하거나 벗어날 때 부르는 함수(대기열인지)
        self.result_text = "마지막 전송 없음"

        result_header = ttk.Frame(result_panel, style="Card.TFrame")
        result_header.pack(fill="x")
        self.card_title = ttk.Label(result_header, text="전송 결과", style="CardTitle.TLabel")
        self.card_title.pack(side="left")
        self.cancel_all = ttk.Button(result_header, text="대기 모두 취소", style="Ghost.TButton",
                                     command=lambda: self.cancel_queued(everything=True))
        self.cancel_one = ttk.Button(result_header, text="선택 작업 취소", style="Ghost.TButton",
                                     command=self.cancel_queued)
        self.leave_queue = ttk.Button(result_header, text="전송 결과 보기", style="Ghost.TButton",
                                      command=lambda: self.select_status(QUEUE))
        self.actions = ttk.Label(result_header, style="Meta.TLabel")
        self.actions.pack(side="right")
        self.result_heading = ttk.Label(result_panel, text="마지막 전송 없음", style="Meta.TLabel")
        self.result_heading.pack(anchor="w", pady=(0, theme.space_1))
        filters = self.filters = ttk.Frame(result_panel, style="Card.TFrame")
        filters.pack(fill="x", pady=(0, theme.space_1))
        for column, status in enumerate(CHIPS):
            filters.columnconfigure(column, weight=1, uniform="results")
            button = ttk.Button(filters, width=6, style="Filter.TButton",
                                command=lambda value=status: self.select_status(value))
            # 남은 항목은 이번 전송의 결과가 아니라 저장된 목록이라 조금 떼어 놓는다.
            button.grid(row=0, column=column, sticky="ew", padx=(theme.space_4 if status == PENDING else 0, theme.space_1))
            number = tk.Label(button, font="font_number", borderwidth=0, takefocus=False)
            label = tk.Label(button, font="font_small", borderwidth=0, takefocus=False)
            number.place(relx=.5, y=3, anchor="n")
            label.place(relx=.5, rely=1, y=-3, anchor="s")
            for overlay in (number, label):
                overlay.bind("<ButtonRelease-1>", lambda event, widget=button: self.click_filter(widget))
            self.filter_buttons[status] = (button, number, label)

        table = self.table = ttk.Frame(result_panel, style="Card.TFrame")
        table.pack(fill="both", expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=("status", "name", "reason"), show="headings",
                                 selectmode="extended", height=1, style="Results.Treeview")
        self.tree.grid(row=0, column=0, sticky="nsew")
        for column, title, width, minimum, stretch in (
            ("status", "결과", 72, 56, False), ("name", "항목", 200, 120, True),
            ("reason", "사유", 200, 160, True),
        ):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=width, minwidth=minimum, stretch=stretch, anchor="w")
        vertical = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")

        def scroll_state(first, last):
            horizontal.set(first, last)
            if float(first) == 0 and float(last) == 1:
                horizontal.grid_remove()
            else:
                horizontal.grid()

        self.tree.configure(yscrollcommand=theme.autohide(vertical), xscrollcommand=scroll_state)
        self.tree.bind("<<TreeviewSelect>>", self.show_details)
        hover_rows(self.tree, theme.surface_hover)
        CellTip(self.tree, lambda row, column: cell_text(self.tree, row, column)
                if column in ("#2", "#3") and truncated(self.tree, row, column) else None)
        self.tree.bind("<Button-3>", self.popup_menu)
        self.tree.bind("<Control-c>", lambda event: self.copy_selected() or "break")

        def initial_widths(event):
            if event.width >= 360:
                width = event.width - 4
                name = round(width * .42)
                self.tree.column("name", width=name)
                self.tree.column("reason", width=max(160, width - 72 - name))
                self.tree.unbind("<Configure>", width_binding)

        width_binding = self.tree.bind("<Configure>", initial_widths)
        details_frame, self.details = theme.scrolled_text(result_panel, height=2)
        details_frame.pack(fill="x", pady=(theme.space_1, 0))
        self.details_frame = details_frame

        log_head = ttk.Frame(log_panel, style="Card.TFrame")
        log_head.pack(fill="x")
        ttk.Label(log_head, text="전송 로그", style="CardTitle.TLabel").pack(side="left")
        self.open_button = ttk.Button(log_head, text="로그 파일 열기", style="Ghost.TButton", command=self.open_log)
        self.open_button.pack(side="right")
        self.job_choice = ttk.Combobox(log_head, state="readonly", width=34, values=(ALL_JOBS,))
        self.job_choice.current(0)
        self.job_choice.pack(side="left", padx=theme.space_2)
        self.job_choice.bind("<<ComboboxSelected>>", self.choose_job)
        self.filter_label = ttk.Label(log_head, style="Meta.TLabel")
        self.reset_button = ttk.Button(log_head, text="전체 보기", style="Ghost.TButton",
                                       command=lambda: self.select_status("전체"))
        ttk.Label(log_panel, text=str(log_path), width=1, style="Meta.TLabel").pack(anchor="w", fill="x")
        log_frame, self.log = theme.scrolled_text(log_panel, height=3, wrap="none", horizontal=True)
        log_frame.pack(fill="both", expand=True, pady=(theme.space_1, 0))
        self.log.tag_configure("clock", foreground=theme.text_mute)
        self.log.tag_configure("job_head", font="font_bold")
        # 사용자가 위로 올려 읽는 동안에는 따라 내려가지 않고, 맨 아래로 돌아오면 다시 따라간다.
        moved = lambda event: self.log.after_idle(self.note_position)
        for widget in (self.log, *log_frame.winfo_children()):
            for sequence in ("<MouseWheel>", "<ButtonRelease-1>", "<KeyRelease>"):
                widget.bind(sequence, moved, add="+")
        # 창 크기가 바뀌면 다시 맨 아래를 보인다. 글상자가 아니라 바깥 칸의 크기에 묶는다. 글상자에 묶으면
        # 스크롤바가 나타났다 사라질 때마다 크기가 바뀌어 서로를 끝없이 부른다.
        log_panel.bind("<Configure>", lambda event: self.follow and self.log.after_idle(self.log.yview_moveto, 1.0),
                       add="+")
        self.tree.tag_configure("get", foreground=theme.red_text)
        self.tree.tag_configure("send", foreground=theme.warn)
        for status, color in theme.status_colors.items():
            self.tree.tag_configure(status, foreground=color)
            self.log.tag_configure(f"label_{status}", foreground=color)
        for line in recent_log_lines(log_path):
            match = FILE_LOG.match(line)
            clock, message = match.groups() if match else ("", line)
            status = LOG_STATUS.match(message)
            status = status[1] if status else ""
            if message.startswith(JOB_START):
                self.start_job(message[len(JOB_START):], clock)
            ends = message.startswith(JOB_END)
            grouped = bool(status) or ends or message.startswith((JOB_START, "일시 정지", "이어서 진행"))
            self.add_logs([(clock, message, status)], grouped=grouped)
            if ends:
                self.end_job()
        self.end_job()
        self.render()

    @staticmethod
    def click_filter(button):
        if not button.instate(("disabled",)):
            button.focus_set()
            button.invoke()

    def open_log(self):
        try:
            os.startfile(self.log_path)
        except (AttributeError, OSError) as error:
            messagebox.showerror("로그 파일을 열 수 없습니다", str(error), parent=self.log.winfo_toplevel())

    def set_queue(self, rows):
        """rows: [(key, order, text, state, sends)] of what runs and waits."""
        self.queue_rows = list(rows)
        self.render()

    def show_queue(self):
        if self.queue_rows:
            self.status = QUEUE
            self.render()

    def cancel_queued(self, everything=False):
        rows = self.queue_shown if everything else [row for row in self.tree.selection() if row in self.queue_shown]
        keys = [self.queue_shown[row] for row in rows]
        if keys and self.on_cancel is not None:
            self.on_cancel(keys)

    def select_status(self, status):
        self.status = "전체" if self.status == status else status
        self.render()

    def set_results(self, results, target, direction, policy, actions):
        self.entries = list(results)
        self.target = target
        if self.status != QUEUE:  # 대기열을 보는 중이면 그대로 둔다
            self.status = "전체"
        title = f"마지막 전송 {datetime.now():%H:%M:%S} · {direction}"
        self.result_text = f"{title} · {policy}" if policy else title
        self.result_heading.configure(text=self.result_text)
        self.actions.configure(text=" · ".join(f"{name} {actions[name]}개"
                                               for name in ("신규 복사", "덮어쓰기", "폴더 생성") if actions[name]))
        self.render()

    # -- 한 줄 막대: 결과·로그를 접어 두었을 때도 건수와 마지막 줄이 보인다 ----------------------------------------
    def build_bar(self, bar, on_toggle):
        """The one-line bar under the lists: the button that opens the area, the counts of the last transfer and of the
        remaining items, and the last log line. Failed, held and remaining counts stay visible when it is closed."""
        self.bar_toggle = ttk.Button(bar, text="▲ 결과·로그 펼치기", style="Secondary.TButton", command=on_toggle)
        self.bar_toggle.pack(side="left")
        self.bar_text = ttk.Label(bar, text="마지막 전송 없음", style="Meta.TLabel")
        self.bar_text.pack(side="left", padx=(theme.space_3, theme.space_2))
        self.bar_counts = {}
        for name in CHIPS:
            box = ttk.Frame(bar, style="Card.TFrame")
            box.pack(side="left", padx=(0 if name != PENDING else theme.space_3, theme.space_3))
            number = tk.Label(box, text="0", font="font_bold", background=theme.surface, borderwidth=0)
            number.pack(side="left")
            tk.Label(box, text=name, font="font_small", foreground=theme.text_mute, background=theme.surface,
                     borderwidth=0).pack(side="left", padx=(theme.space_1, 0))
            self.bar_counts[name] = number
        self.queue_button = ttk.Button(bar, style="Queue.TButton", command=lambda: self.on_show_queue())
        self.bar_last = ttk.Label(bar, text="", style="Meta.TLabel", width=1)
        self.bar_last.pack(side="left", fill="x", expand=True, padx=(theme.space_2, 0))
        self.bar_open = ttk.Button(bar, text="로그 파일 열기", style="Ghost.TButton", command=self.open_log)
        self.bar_open.pack(side="right")
        self.refresh_bar()

    def set_dock_open(self, opened):
        self.bar_toggle.configure(text="▼ 결과·로그 접기" if opened else "▲ 결과·로그 펼치기")

    def on_show_queue(self):
        """Replaced by the window: open the area and show the queue."""
        self.show_queue()

    def refresh_bar(self):
        if not hasattr(self, "bar_counts"):
            return
        waiting = sum(row[1] != "지금" for row in self.queue_rows)
        if self.queue_rows and waiting:
            self.queue_button.configure(text=f"{QUEUE} {waiting}")
            self.queue_button.pack(side="left", padx=(0, theme.space_3), before=self.bar_last)
        else:
            self.queue_button.pack_forget()
        counts = Counter(result.status for _, result in self.entries)
        counts["전체"] = len(self.entries)
        counts[PENDING] = len(self.pending_items)
        colors = {**theme.status_colors, PENDING: theme.warn}
        for name, label in self.bar_counts.items():
            label.configure(text=f"{counts[name]:,}", foreground=colors.get(name, theme.text) if counts[name] else theme.text_mute)
        self.bar_text.configure(text=self.result_text if self.entries else "마지막 전송 없음")

    def set_pending(self, items):
        """The saved list of items that could not be received. Shown under the `남은 항목` button."""
        self.pending_items = list(items)
        self.render()

    def picked_pending(self):
        """The saved items selected in the table now (empty when the table shows something else)."""
        if self.status != PENDING:
            return []
        return [self.pending_shown[row] for row in self.tree.selection() if row in self.pending_shown]

    def render(self):
        counts = Counter(result.status for _, result in self.entries)
        counts["전체"] = len(self.entries)
        counts[PENDING] = len(self.pending_items)
        if self.status == PENDING and not self.pending_items:
            self.status = "전체"  # 다 받았거나 지워서 비었다
        if self.status == QUEUE and not self.queue_rows:
            self.status = "전체"
        for status, (button, number, label) in self.filter_buttons.items():
            selected = status == self.status and counts[status] > 0
            button.configure(text="", state="normal" if counts[status] else "disabled",
                             style="Selected.Filter.TButton" if selected else "Filter.TButton")
            background = theme.surface_pick if selected else theme.surface
            colors = {**theme.status_colors, PENDING: theme.warn}
            number.configure(text=counts[status], background=background,
                             foreground=colors.get(status, theme.text) if counts[status] else theme.text_mute)
            label.configure(text=f"{status} ✓" if selected else status, background=background,
                            foreground=theme.text if selected else theme.text_mute)
        chosen = {self.queue_shown[row] for row in self.tree.selection() if row in self.queue_shown}
        self.tree.delete(*self.tree.get_children())
        self.shown.clear()
        self.pending_shown.clear()
        self.queue_shown.clear()
        queued = self.status == QUEUE
        self.card_title.configure(text=QUEUE if queued else "전송 결과")
        if self.on_view is not None:
            self.on_view(queued)
        for column, title in zip(("status", "name", "reason"),
                                 ("순서", "작업", "상태") if queued else ("결과", "항목", "사유")):
            self.tree.heading(column, text=title)
        # 대기열을 볼 때는 건수 칸과 설명 칸을 치워 줄이 더 보이게 한다.
        if queued:
            self.actions.pack_forget()
            self.filters.pack_forget()
            self.details_frame.pack_forget()
            self.cancel_all.pack(side="right")
            self.cancel_one.pack(side="right", padx=theme.space_2)
            self.leave_queue.pack(side="right")
        else:
            self.cancel_all.pack_forget()
            self.cancel_one.pack_forget()
            self.leave_queue.pack_forget()
            self.actions.pack(side="right")
            self.filters.pack(fill="x", pady=(0, theme.space_1), before=self.table)
            self.details_frame.pack(fill="x", pady=(theme.space_1, 0))
        if queued:
            self.result_heading.configure(text=QUEUE_HEADING)
            for key, order, text, state, sends in self.queue_rows:
                row = self.tree.insert("", "end", values=(order, text, state), tags=("send" if sends else "get",))
                if order != "지금":
                    self.queue_shown[row] = key
                    if key in chosen:
                        self.tree.selection_add(row)
        elif self.status == PENDING:
            self.result_heading.configure(text=f"남은 항목 {len(self.pending_items):,}개 · {PENDING_HEADING}")
            # 받지 못한 것 가운데 실패를 먼저, 같은 상태끼리는 최근에 시도한 것을 먼저 보인다.
            for item in sorted(self.pending_items, key=lambda item: RESULT_ORDER.get(item.status, len(RESULT_ORDER))):
                reason = f"{' '.join(item.reason.splitlines())} · {item.last_at[:16]} 시도"
                row = self.tree.insert("", "end", values=(item.status, item.full_path, reason), tags=(item.status,))
                self.pending_shown[row] = item
        else:
            self.result_heading.configure(text=self.result_text)
            for name, result in result_rows(self.entries, self.status):
                reason = " ".join(result.reason.splitlines())
                row = self.tree.insert("", "end", values=(result.status, str(name), reason), tags=(result.status,))
                self.shown[row] = name, result
        if not self.shown and not self.pending_shown and not queued:
            self.tree.insert("", "end", values=("", "해당하는 항목이 없습니다.", ""))
        self.show_details()
        self.filter_log()
        self.refresh_bar()
        if self.status in ("전체", PENDING, QUEUE):
            self.filter_label.pack_forget()
            self.reset_button.pack_forget()
        else:
            self.filter_label.configure(text=f"{self.status}만 보는 중")
            self.reset_button.pack(side="right", padx=theme.space_1)
            self.filter_label.pack(side="right", padx=theme.space_1)

    def show_details(self, event=None):
        rows = [row for row in self.tree.selection() if row in self.shown or row in self.pending_shown]
        if len(rows) > 1:
            message = f"{len(rows):,}개 줄을 골랐습니다. 오른쪽 버튼 또는 Ctrl+C로 복사할 수 있습니다."
        elif not rows:
            message = DETAIL_HINT
        elif rows[0] in self.pending_shown:
            item = self.pending_shown[rows[0]]
            message = (f"{item.status} · {item.source_site} → {item.target_site} · {item.full_path}\n{item.reason}\n"
                       f"처음 {item.first_at} · 마지막 {item.last_at} · {item.tries:,}번 시도")
        else:
            name, result = self.shown[rows[0]]
            path = str(name) if name == "일괄 전송" else str(self.target / Path(name))
            action = f" · {result.action}" if result.action else ""
            message = f"{result.status}{action} · {path}\n{result.reason}"
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", message)
        self.details.configure(state="disabled")

    def start_job(self, title, clock=None):
        number = len(self.jobs) + 1
        self.job = number
        # 목록에는 시각과 고른 항목만 보인다. 방향과 받는 폴더는 그 묶음의 첫 줄에 있다.
        self.jobs[number] = f"{(clock or datetime.now().strftime('%H:%M:%S'))[:5]}  {title.split(' · ')[0]}"
        self.job_choice.configure(values=(ALL_JOBS, *(self.jobs[key] for key in sorted(self.jobs, reverse=True))))
        self.view_job = 0
        self.job_choice.current(0)
        self.follow = True
        self.filter_log()

    def end_job(self):
        self.job = 0

    def choose_job(self, event=None):
        index = self.job_choice.current()
        self.view_job = 0 if index <= 0 else sorted(self.jobs, reverse=True)[index - 1]
        self.job_choice.selection_clear()
        self.follow = True
        self.filter_log()

    def hidden(self, number, status):
        return (self.view_job not in (0, number)) or self.status not in ("전체", PENDING, QUEUE, status)

    # -- 오른쪽 버튼 메뉴: 복사 / 목록에서 삭제 ---------------------------------------------------------
    def selected_rows(self):
        return [row for row in self.tree.selection() if row in self.shown or row in self.pending_shown]

    def copy_selected(self):
        """Put the chosen rows on the clipboard as text: path, state and reason, tab-separated, one line per row."""
        lines = []
        for row in self.selected_rows():
            if row in self.pending_shown:
                item = self.pending_shown[row]
                lines.append("\t".join((item.full_path, item.status, " ".join(item.reason.splitlines()))))
            else:
                name, result = self.shown[row]
                lines.append("\t".join((str(name), result.status, " ".join(result.reason.splitlines()))))
        if not lines:
            return False
        self.tree.clipboard_clear()
        self.tree.clipboard_append("\n".join(lines))
        return True

    def delete_selected(self):
        items = [self.pending_shown[row] for row in self.selected_rows() if row in self.pending_shown]
        if items and self.on_delete is not None:
            self.on_delete(items)

    def popup_menu(self, event):
        row = self.tree.identify_row(event.y)
        if row in self.queue_shown:
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            popup_menu(self.tree, event, (("선택 작업 취소", self.cancel_queued),
                                          ("대기 모두 취소", lambda: self.cancel_queued(everything=True))))
            return "break"
        if row not in self.shown and row not in self.pending_shown:
            return None
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = tk.Menu(self.tree, tearoff=False, font="font_body")
        menu.add_command(label="복사", accelerator="Ctrl+C", command=self.copy_selected)
        if self.status == PENDING:
            menu.add_command(label="목록에서 삭제", command=self.delete_selected)
            menu.add_separator()
            menu.add_command(label="파일은 지우지 않습니다. 이 목록에서만 뺍니다.", state="disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def filter_log(self):
        for tag, (number, status) in self.log_tags.items():
            self.log.tag_configure(tag, elide=self.hidden(number, status))
        if self.follow:
            self.log.see("end")

    def note_position(self):
        self.follow = self.log.yview()[1] >= .999

    def add_logs(self, entries, grouped=True):
        number = self.job if grouped else 0
        self.log.configure(state="normal")
        for clock, message, status in entries:
            tag = f"log_{number}_{status or 'info'}"
            if tag not in self.log_tags:
                self.log_tags[tag] = number, status or "info"
                self.log.tag_configure(tag, elide=self.hidden(number, status or "info"))
            single_line = COPIED_PATH.sub(r"\1", message.replace("\n", " | "))
            self.log.insert("end", f"{clock}  " if clock else "", (tag, "clock"))
            prefix = LOG_STATUS.match(single_line) if status else None
            if prefix:
                self.log.insert("end", prefix[0], (tag, f"label_{status}"))
                single_line = single_line[prefix.end():]
            self.log.insert("end", single_line + "\n", (tag, "job_head") if message.startswith(JOB_START) else (tag,))
        if self.follow:
            self.log.see("end")
        self.log.configure(state="disabled")
        if entries and hasattr(self, "bar_last"):
            clock, message, _ = entries[-1]
            self.bar_last.configure(text=f"{clock}  {COPIED_PATH.sub(r'\1', message.replace(chr(10), ' | '))}")
