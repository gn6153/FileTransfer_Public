"""Notice strips: what a window used to say when something finished, kept on screen as one line instead.

There are at most two lines (UI_SPEC 14.9): what I did (pulls, sends, the queue) and what the other office sent me.
A new result for a line is merged into it, so the count goes up and the screen never grows; a problem turns the
line orange. The strip stays until it is closed, and closing it starts the count again. The details are always
in the results table and the log."""
import time
import tkinter as tk
from collections import Counter
from tkinter import ttk

from . import theme

MINE, RECEIVED = "mine", "received"
COLORS = {"ok": (theme.ok, theme.ok_bg, "✓"), "warn": (theme.warn, theme.warn_bg, "!"),
          "err": (theme.red_text, theme.err_bg, "×")}


def counts_text(parts):
    return " · ".join(f"{label} {number:,}" for label, number in parts if number)


class Notices:
    def __init__(self, parent, *, show_results, open_folder, retry_failed):
        self.frame = tk.Frame(parent, background=theme.bg)   # 비어 있으면 높이가 없다
        self.show_results, self.open_folder, self.retry_failed = show_results, open_folder, retry_failed
        self.state = {}
        self.shown = {}     # 줄 → (종류, 제목, 보조 글, 단추 이름들). 시험과 접근성 확인용
        self.rows = {}

    # -- 결과를 합친다 -------------------------------------------------------
    def add_mine(self, counts, *, sent, folder=None, refused=None):
        """One finished task of mine. `counts` is a Counter of result statuses."""
        line = self.state.setdefault(MINE, Counter())
        line["tasks"] += 1
        line["sent_tasks" if sent else "got_tasks"] += 1
        line["sent" if sent else "got"] += counts["성공"]
        for status, key in (("건너뜀", "skipped"), ("보류", "held"), ("실패", "failed")):
            line[key] += counts[status]
        if refused is not None:
            line["refused"] += 1
            self.state["reason"] = refused
        if folder is not None and not sent and counts["성공"]:
            self.state["folder"] = folder
        self.draw(MINE)

    def add_received(self, sender, counts, *, overwritten=0, folder=None):
        line = self.state.setdefault(RECEIVED, Counter())
        line["batches"] += 1
        line["files"] += counts["성공"]
        line["overwritten"] += overwritten
        for status, key in (("건너뜀", "skipped"), ("보류", "held"), ("실패", "failed")):
            line[key] += counts[status]
        self.state["sender"] = sender
        self.state["stamp"] = time.strftime("%H:%M")
        if folder is not None:
            self.state["received_folder"] = folder
        self.draw(RECEIVED)

    def close(self, key):
        self.state.pop(key, None)
        if key == MINE:
            self.state.pop("reason", None)
            self.state.pop("folder", None)
        else:
            self.state.pop("received_folder", None)
        self.draw(key)

    def clear(self):
        for key in (MINE, RECEIVED):
            self.close(key)

    # -- 말 ------------------------------------------------------------------
    def describe(self, key):
        line = self.state[key]
        problems = line["held"] + line["failed"]
        if key == RECEIVED:
            sender = self.state.get("sender", "")
            title = f"{sender}에서 받음 · {line['batches']:,}건" + (f" {line['files']:,}개" if line["files"] else "")
            sub = f"방금 {self.state.get('stamp', '')}"
            if line["overwritten"]:
                sub += f" · 덮어쓴 파일 {line['overwritten']:,}개"
            if problems:
                sub += f" · {counts_text((('보류', line['held']), ('실패', line['failed'])))}"
            buttons = []
            if self.state.get("received_folder") is not None:
                buttons.append(("받은 폴더 열기", lambda: self.open_folder(self.state["received_folder"])))
            if problems:
                buttons.append(("결과 보기", self.show_results))
            return ("warn" if problems else "ok"), title, sub, buttons
        tasks, refused = line["tasks"], line["refused"]
        sub = counts_text((("가져옴", line["got"]), ("보냄", line["sent"]), ("건너뜀", line["skipped"]),
                           ("보류", line["held"]), ("실패", line["failed"])))
        only_sent = line["sent_tasks"] == tasks
        word = "보내기" if only_sent else "가져오기"
        if tasks == 1:
            if refused:
                kind, title, sub = "err", "보내지 못했습니다", self.state.get("reason", "")
            elif problems:
                kind = "warn"
                title = f"{word} 끝 · {problems:,}개를 {'보내지' if only_sent else '가져오지'} 못했습니다"
            else:
                kind = "ok"
                done = line["sent"] + line["got"]
                title = f"{word} 완료" + (f" · {done:,}개" if done else "")
        else:
            kind = "err" if refused == tasks else "warn" if (problems or refused) else "ok"
            title = f"내가 한 작업 · {tasks:,}건 완료"
            if problems:
                title += f", {problems:,}개를 못 했습니다"
            if refused:
                title += f", 보내지 못한 것 {refused:,}건"
                sub = f"{sub} · {self.state.get('reason', '')}".strip(" ·") if sub else self.state.get("reason", "")
        buttons = []
        if self.state.get("folder") is not None and kind != "err":
            buttons.append(("받은 폴더 열기", lambda: self.open_folder(self.state["folder"])))
        if problems or refused or tasks > 1:
            buttons.append(("결과 보기", self.show_results))
        if problems and line["got_tasks"]:
            buttons.append(("남은 항목 다시 가져오기", self.retry_failed))
        return kind, title, sub, buttons

    # -- 그린다 --------------------------------------------------------------
    def draw(self, key):
        old = self.rows.pop(key, None)
        if old is not None:
            old.destroy()
        self.shown.pop(key, None)
        if key not in self.state:
            return
        kind, title, sub, buttons = self.describe(key)
        color, tint, letter = COLORS[kind]
        row = tk.Frame(self.frame, background=tint, highlightthickness=1, highlightbackground=color)
        tk.Frame(row, width=6, background=color).pack(side="left", fill="y")
        inner = tk.Frame(row, background=tint)
        inner.pack(side="left", fill="x", expand=True, padx=(theme.space_3, theme.space_2), pady=theme.space_2)
        ttk.Button(inner, text="×", style="Ghost.TButton", width=3, takefocus=False,
                   command=lambda: self.close(key)).pack(side="right", padx=(theme.space_2, 0))
        for label, command in reversed(buttons):
            ttk.Button(inner, text=label, style="Secondary.TButton", command=command, takefocus=False).pack(
                side="right", padx=(theme.space_2, 0))
        tk.Label(inner, text=letter, font="font_bold", foreground=theme.bg, background=color, width=2).pack(side="left")
        text = tk.Frame(inner, background=tint)
        text.pack(side="left", fill="x", expand=True, padx=theme.space_3)
        tk.Label(text, text=title, font="font_bold", foreground=theme.text, background=tint, anchor="w").pack(side="left")
        if sub:
            tk.Label(text, text=sub, font="font_small", foreground=theme.text_sub, background=tint, anchor="w").pack(
                side="left", padx=(theme.space_2, 0))
        # 위: 내가 한 작업, 아래: 받은 것. 항상 이 순서다.
        row.pack(fill="x", pady=(0, theme.space_2))
        self.rows[key] = row
        self.shown[key] = (kind, title, sub, [label for label, _ in buttons])
        if key == MINE and RECEIVED in self.rows:
            self.rows[RECEIVED].pack_forget()
            self.rows[RECEIVED].pack(fill="x", pady=(0, theme.space_2))
