from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
import logging
import traceback
import os
import sqlite3
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from queue import Empty, SimpleQueue
from threading import Event
import tkinter as tk
from tkinter import filedialog, simpledialog, ttk
from . import popup as messagebox  # 마우스로만 답하는 창
from . import theme
from .. import push
from .feedback import QUEUE, Feedback
from .notices import Notices
from .tasks import Task
from .keyboard import CellTip, Tooltip, hover_rows, list_menu, next_focus, reveal, truncated
from .tree_paths import file_key, parent_key, relative_file_path, restore_open_paths, unique_selection

from ..history import configure_transfer_log, remove_old_logs, remove_old_results
from ..path_help import HINT
from ..paths import data_directory
from ..pending import PENDING_FILE, SAME_FILE_REASONS, PendingStore, scope_id
from ..receiving import BUSY_REASON
from ..remote_copy import baseline_path
from ..remote_site import PeerWaiting, RemotePath, WaitCancelled
from ..transfer import (
    POLICIES, SKIP_REASONS, STOPPED_REASON, Stopped, TransferControl, TransferResult, allows_copy, apply_policy, copy_file, execute_batch, inspect_file, list_files,
    nothing_to_receive, plan_batch, require_local_folder, same_file_metadata,
)


MAX_DEEP_ITEMS = 4096  # 필터가 폴더 하위를 확인할 때 읽는 항목 한도


def file_details(state):
    if state is None:
        return "없음", "—"
    if not (state.regular or state.directory):
        return "일반 파일과 이름이 겹치는 항목", "—"
    seconds, nanoseconds = divmod(state.modified_ns, 1_000_000_000)
    modified = datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S")
    return f"{modified}.{nanoseconds:09d}", "폴더" if state.directory else f"{state.size:,} B"


def describe(state):
    return " / ".join(file_details(state))


def display_size(size):
    """The size shown in every list: B, KB, MB, GB or TB with one decimal (UI_SPEC 14.3)."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.0f} {unit}" if unit == "B" else f"{size:,.1f} {unit}"
        size /= 1024


def compare_label(text, source_office):
    """(text shown in the comparison column, row tag) for the other office's side.

    The wording is the same on the main lists and on the sequence and video screens (UI_SPEC 14.2). Only a row
    whose item is missing on this PC (red) or whose source copy is the newer one (amber) gets a row color; every other
    state is told by its symbol and its words.
    """
    base = text.split(" · ", 1)[0]
    if base.endswith("없음"):
        return f"● {base[:-3]}에 없음", "cmp_missing"
    mine = "서울" if source_office == "광주" else "광주"
    if text == f"{mine} 최신 · 크기 같음":
        return f"같음 · {mine} 날짜만 최신", ""
    if text.startswith(("광주 최신", "서울 최신")):
        if text.startswith(source_office):
            return f"▲ {text}", "cmp_newer"
        return f"▼ {text}", ""
    if "다름" in text:
        return f"△ {text}", ""
    if text == "수정 시각 같음 · 크기 같음":
        return "같음", ""
    return text, ""


def comparison(gwangju, seoul):
    if gwangju is None:
        return "광주 없음"
    if seoul is None:
        return "서울 없음"
    if gwangju.directory != seoul.directory:
        return "파일·폴더 유형 다름"
    if gwangju.directory:
        return "양쪽에 폴더 있음"
    if not (gwangju.regular and seoul.regular):
        return "파일 유형 다름"
    if gwangju.modified_ns == seoul.modified_ns:
        time_status = "수정 시각 같음"
    else:
        time_status = "광주 최신" if gwangju.modified_ns > seoul.modified_ns else "서울 최신"
    size_status = "크기 같음" if gwangju.size == seoul.size else "크기 다름"
    return f"{time_status} · {size_status}"


def paired_paths(roots, relative):
    if relative.is_absolute() or ".." in relative.parts or relative.drive:
        raise ValueError("같은 작업 경로만 선택할 수 있습니다.")
    return {office: root / relative for office, root in roots.items()}


def mapped_relative(value, root):
    path = Path(value.strip().strip('"')).expanduser()
    if not path.is_absolute():
        raise ValueError("작업 폴더의 전체 경로 또는 S:\\로 시작하는 작업 경로를 입력하세요.")
    path = Path(os.path.abspath(path))
    if path.is_relative_to(root):
        relative = path.relative_to(root)
    elif path.drive and not path.drive.startswith("\\") and (root / path.drive[0].upper()).is_dir():
        relative = Path(path.drive[0].upper(), *path.parts[1:])
    else:
        raise ValueError(f"현재 사무실의 작업 폴더 안에서 경로를 선택하세요.\n{root}")
    require_local_folder(root / relative)
    return relative


def display_work_path(relative):
    if not relative.parts:
        return "작업 폴더"
    drive, *parts = relative.parts
    if len(drive) == 1 and drive.isascii() and drive.isalpha():
        return str(PureWindowsPath(f"{drive.upper()}:\\", *parts))
    return str(relative)


def screen_scale(widget):
    """How much bigger than 100% the screen is drawn (1.0, 1.25, 1.5, 2.0 ...)."""
    try:
        return max(1.0, widget.winfo_fpixels("1i") / 96)
    except tk.TclError:
        return 1.0


def load_icon(parent, name, wanted, sizes):
    """assets/<name>_<px>.png in the smallest prepared size that is at least `wanted` pixels (the largest if none is)."""
    folder = Path(__file__).resolve().parents[2] / "assets"
    size = next((size for size in sizes if size >= wanted - 1), sizes[-1])
    try:
        return tk.PhotoImage(master=parent, file=str(folder / f"{name}_{size}.png"))
    except tk.TclError:
        return None


def load_logo(parent):
    """The app icon for the header: 34 px at 100% screen scale."""
    return load_icon(parent, "app", round(34 * screen_scale(parent)), (32, 40, 48, 64))


def office_style(office):
    """Label style that writes an office name in its own color (Seoul sky blue, Gwangju purple)."""
    return f"{theme.offices[office][0]}.Office.App.TLabel" if office in theme.offices else "App.TLabel"


def amount(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:,.0f} {unit}" if unit in ("B", "KB") else f"{size:,.1f} {unit}"
        size /= 1024


def clock_text(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes}:{seconds:02d}"


def transfer_status(info, now, office, pausing=False, stopping=False):
    """One line saying what is happening right now. It changes every moment, so a long file never looks stuck."""
    if info["stage"] == "paused":
        return "중단하는 중" if stopping else "일시 정지됨 · '이어서 진행'을 누르면 계속합니다"
    elapsed = clock_text(now - info["started"])
    size, received = info["size"], info["received"]
    if info["stage"] == "send":
        text = f"{office}에서 NAS에 올리는 중 · {amount(size)} · 경과 {elapsed}"
    elif info["stage"] == "check":
        text = f"받은 내용 검사 중 · {amount(size)} · 경과 {elapsed}"
    else:
        text = f"받는 중 · {amount(received)} / {amount(size)}"
        spent = now - info["since"]
        if spent >= 2 and received:
            rate = received / spent
            text += f" · 초당 {amount(rate)} · 약 {clock_text((size - received) / rate)} 남음"
        else:
            text += f" · 경과 {elapsed}"
    waiting = "중단 대기(지금 것까지 마침) · " if stopping else "일시 정지 대기(지금 것까지 마침) · " if pausing else ""
    name = info["name"] if info["files"] == 1 else f"파일 {info['files']:,}개 묶음"
    return f"{waiting}{text} · {name} ({info['number']:,}/{info['total']:,})"


def visible_tree_keys(tree):
    pending = list(reversed(tree.get_children()))
    visible = []
    while pending:
        key = pending.pop()
        if key.endswith("/:placeholder"):
            continue
        visible.append(key)
        if tree.item(key, "open"):
            pending.extend(reversed(tree.get_children(key)))
    return tuple(visible)


COUNT_COLORS = {"받기": theme.text, "덮어쓰기": theme.warn, "신규": theme.ok, "그대로 두기": theme.text_mute,
                "건너뜀": theme.text_mute, "보류": theme.warn, "실패": theme.red_text}
COUNT_LABELS = {"건너뜀": "그대로 두기"}   # 계획 숫자는 모든 창에서 같은 이름과 같은 색을 쓴다(UI_SPEC 14.5)


def display_modified(state):
    """The modification time shown in dialogs: 2026-12-08 17:42:11, like the lists (no nanoseconds)."""
    return datetime.fromtimestamp(state.modified_ns // 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")


def count_label(parent, text, color, bold=False, background=theme.surface):
    return tk.Label(parent, text=text, foreground=color, background=background,
                    font="font_bold" if bold else "font_body", borderwidth=0)


class OverwriteDialog(simpledialog.Dialog):
    def __init__(self, parent, name, source, target, source_site="광주", target_site="서울"):
        self.name = name
        self.source = source
        self.target = target
        self.source_site = source_site
        self.target_site = target_site
        super().__init__(parent, "덮어쓰기 확인")

    def body(self, master):
        prompt = ("수정 시각과 크기가 같은 파일입니다. 덮어쓸까요?"
                  if same_file_metadata(self.source, self.target)
                  else "대상에 같은 이름의 파일이 있습니다. 덮어쓸까요?")
        card = theme.dialog_card(self, master)
        messagebox.kind_label(card, "question").pack(anchor="w", pady=(0, theme.space_2))
        ttk.Label(card, text=prompt, style="CardTitle.TLabel", wraplength=messagebox.NORMAL).pack(anchor="w")
        ttk.Label(card, text=self.name, style="Sub.TLabel", wraplength=messagebox.NORMAL).pack(
            anchor="w", pady=(theme.space_1, theme.space_2))
        grid = ttk.Frame(card, style="Card.TFrame")
        grid.pack(fill="x")
        for column, site, role in ((1, self.source_site, "원본"), (2, self.target_site, "대상")):
            count_label(grid, f"{site} {role}", theme.offices[site][1], bold=True).grid(
                row=0, column=column, sticky="w", padx=theme.space_2)
        latest = 0
        if self.source.modified_ns != self.target.modified_ns:
            latest = 1 if self.source.modified_ns > self.target.modified_ns else 2
        rows = (("수정일", [display_modified(self.source), display_modified(self.target)]),
                ("크기", [display_size(self.source.size), display_size(self.target.size)]))
        if latest:
            rows[0][1][latest - 1] += "   ▲ 최신"  # 더 최신인 쪽은 색이 아니라 글자로도 알린다
        for row, (label, values) in enumerate(rows, start=1):
            ttk.Label(grid, text=label, style="Meta.TLabel").grid(row=row, column=0, sticky="w", pady=2)
            for column, value in enumerate(values, start=1):
                ttk.Label(grid, text=value).grid(row=row, column=column, sticky="w", padx=theme.space_2, pady=2)
        ttk.Label(card, text=f"정확한 크기  {self.source.size:,} B / {self.target.size:,} B",
                  style="Meta.TLabel").pack(anchor="w", pady=(theme.space_1, 0))

    def buttonbox(self):
        style = {"overwrite": "Primary.TButton", "skip": "Secondary.TButton", "cancel": "Ghost.TButton"}
        theme.place_buttons(theme.dialog_footer(self), [
            (label, style[choice], lambda value=choice: self.choose(value))
            for label, choice in (("덮어쓰기", "overwrite"), ("건너뛰기", "skip"), ("취소", "cancel"))])
        self.bind("<Escape>", self.cancel)

    def choose(self, value):
        self.result = value
        self.cancel()


class BatchConfirmDialog(simpledialog.Dialog):
    def __init__(self, parent, message, counts, queued=0):
        self.message = message
        self.counts = counts
        self.queued = queued   # 앞에 있는 작업 수
        self.result = False
        super().__init__(parent, "가져오기 확인")

    def body(self, master):
        card = theme.dialog_card(self, master)
        messagebox.kind_label(card, "question").pack(anchor="w", pady=(0, theme.space_2))
        ttk.Label(card, text=self.message, wraplength=messagebox.NORMAL, justify="left").pack(anchor="w")
        new, over = self.counts.get("신규", 0), self.counts.get("덮어쓰기", 0)
        total = ttk.Frame(card, style="Card.TFrame")
        total.pack(anchor="w", pady=(theme.space_2, 0))
        count_label(total, f"받기 {new + over:,}개", theme.text, bold=True).pack(side="left")
        for text, color in ((" = ", theme.text_mute), (f"신규 {new:,}", theme.ok), (" + ", theme.text_mute),
                            (f"덮어쓰기 {over:,}", theme.warn)):
            count_label(total, text, color).pack(side="left")
        for label, count in self.counts.items():
            if label not in ("신규", "덮어쓰기"):
                shown = COUNT_LABELS.get(label, label)
                count_label(card, f"{shown} {count:,}개", COUNT_COLORS.get(label, theme.text)).pack(
                    anchor="w", pady=(theme.space_1, 0))
        if self.queued:
            ttk.Label(card, text=f"지금 하는 작업이 끝나면 시작합니다. (앞에 {self.queued}개)", style="Sub.TLabel").pack(
                anchor="w", pady=(theme.space_2, 0))

    def buttonbox(self):
        total = self.counts.get("신규", 0) + self.counts.get("덮어쓰기", 0)
        text = "대기열에 추가" if self.queued else f"{total:,}개 가져오기"
        # 어느 단추에도 키보드 초점을 두지 않는다. Enter·Space로는 승인되지 않는다(CTL-05).
        theme.place_buttons(theme.dialog_footer(self), [
            (text, "Primary.TButton", self.accept), ("취소", "Ghost.TButton", self.cancel)])
        self.bind("<Escape>", self.cancel)

    def accept(self):
        self.result = True
        self.cancel()


class SendConfirmDialog(simpledialog.Dialog):
    """Approval of a send. It says plainly which files of the other office are replaced; Cancel has the focus."""

    SHOWN = 6

    def __init__(self, parent, mine, other, folder, overwritten, new, kept, queued=0):
        self.queued = queued
        self.mine, self.other, self.folder = mine, other, folder
        self.overwritten, self.new, self.kept = overwritten, new, kept
        self.result = False
        super().__init__(parent, "보내기 확인")

    def body(self, master):
        card = theme.dialog_card(self, master)
        title = ttk.Frame(card, style="Card.TFrame")
        title.pack(anchor="w")
        picture = messagebox.kind_icon(title, "send")
        if picture is not None:
            icon = tk.Label(title, image=picture, background=theme.surface, borderwidth=0)
            icon.image = picture
            icon.pack(side="left", padx=(0, theme.space_2))
        ttk.Label(title, text=f"{self.mine} → {self.other} 보내기", style="Warn.CardTitle.TLabel").pack(side="left")
        ttk.Label(card, text=f"받는 폴더  {self.other}  {self.folder}", wraplength=messagebox.NORMAL,
                  justify="left").pack(anchor="w", pady=(theme.space_2, 0))
        count = len(self.overwritten)
        if count:
            box = tk.Frame(card, background=theme.warn_bg, highlightthickness=2, highlightbackground=theme.warn,
                           padx=theme.space_3, pady=theme.space_2)
            box.pack(fill="x", pady=(theme.space_3, 0))
            for text, font, color in ((f"{self.other}의 파일 {count:,}개를 덮어씁니다.", "font_heading", theme.warn),
                                      (f"{self.other}에 있던 이전 파일은 남지 않습니다.", "font_bold", theme.text)):
                tk.Label(box, text=text, font=font, foreground=color, background=theme.warn_bg).pack(anchor="w")
            if any(item.source.size == item.target.size for item in self.overwritten):
                tk.Label(box, text="크기가 같은 파일은 수정 시각만 달라도 내용이 같으면 덮어쓰지 않고 건너뜁니다.",
                         font="font_small", foreground=theme.text, background=theme.warn_bg, justify="left",
                         wraplength=messagebox.NORMAL).pack(anchor="w", pady=(theme.space_1, 0))
            for item in self.overwritten[:self.SHOWN]:
                text = (f"{item.relative}\n    {self.other}(지워짐) {when(item.target)}  →  "
                        f"{self.mine}(새로 들어감) {when(item.source)}")
                tk.Label(box, text=text, font="font_small", foreground=theme.text, background=theme.warn_bg,
                         justify="left", wraplength=messagebox.NORMAL).pack(anchor="w", pady=(theme.space_1, 0))
            if count > self.SHOWN:
                tk.Label(box, text=f"외 {count - self.SHOWN:,}개", font="font_small", foreground=theme.text,
                         background=theme.warn_bg).pack(anchor="w", pady=(theme.space_1, 0))
        ttk.Label(card, text=f"새로 보냄 {self.new:,}개 · 덮어씀 {count:,}개 · 그대로 둠 {self.kept:,}개").pack(
            anchor="w", pady=(theme.space_3, 0))
        if self.queued:
            ttk.Label(card, text=f"지금 하는 작업이 끝나면 시작합니다. (앞에 {self.queued}개)", style="Sub.TLabel").pack(
                anchor="w", pady=(theme.space_2, 0))

    def buttonbox(self):
        text = f"{self.other}에 덮어쓰고 보내기" if self.overwritten else f"{self.other}로 보내기"
        if self.queued:
            text = f"{self.other}에 덮어쓰고 대기열에 추가" if self.overwritten else "대기열에 추가"
        theme.place_buttons(theme.dialog_footer(self), [
            (text, "Send.Primary.TButton", self.accept), ("취소", "Ghost.TButton", self.cancel)])
        self.bind("<Escape>", self.cancel)   # 키보드 초점은 어느 단추에도 없다. Enter만으로는 보내지지 않는다

    def accept(self):
        self.result = True
        self.cancel()


def when(state):
    stamp = datetime.fromtimestamp(state.modified_ns // 1_000_000_000).strftime("%Y-%m-%d %H:%M")
    return f"{stamp} · {display_size(state.size)}"


class Preview(str):
    """The text of one rule's preview together with its numbers, so the dialog can color each count."""

    def __new__(cls, text, parts, total, note=""):
        value = super().__new__(cls, text)
        value.parts, value.total, value.note = parts, total, note
        return value


def newer_than_source(item):
    return item.target.modified_ns > item.source.modified_ns


def replaces(policy, item, older=False, same=False):
    """Does the answer in the rule window overwrite this same-name file? A newer target and an identical-looking one
    are kept unless their own box is ticked."""
    if same_file_metadata(item.source, item.target):
        return same
    if newer_than_source(item):
        return policy == "all" and older
    return allows_copy(policy, item.source, item.target)


def rule_previews(plan, existing, older=False, same=False):
    """What each overwrite rule would do with this plan: "총 N개 중 M개 받기 (...)"."""
    new = sum(item.result is None and item.target is None for item in plan)
    total = new + len(existing)
    texts = {}
    for policy in POLICIES:
        replaced = sum(replaces(policy, item, older, same) for item in existing)
        text = (f"총 {total:,}개 중 {new + replaced:,}개 받기  ·  덮어쓰기 {replaced:,}개, 신규 {new:,}개, "
                f"그대로 두기 {len(existing) - replaced:,}개")
        note = ""
        if policy == "all":
            newer = sum(map(newer_than_source, existing))
            if newer:
                note = f"내 쪽이 더 최신인 {newer:,}개는 아래에서 고를 때만 덮어씁니다"
                text += f"  ({note})"
        parts = (("받기", new + replaced), ("덮어쓰기", replaced), ("신규", new), ("그대로 두기", len(existing) - replaced))
        texts[policy] = Preview(text, parts, total, note)
    return texts


class OverwriteChoiceDialog(simpledialog.Dialog):
    """The one approval window of a pull that meets same-name files. No rule is preselected: the user must choose.
    The two risky cases (a newer file here, an identical-looking one) are boxes that start unticked.
    result is (rule, overwrite_newer_here, overwrite_identical) or None.

    Each rule is a card the whole of which can be clicked: a bright border when the mouse is over it, a red border
    and a filled mark when it is chosen (the words say the same, so the colors are not the only sign)."""

    OPTIONS = (
        ("all", "전체 덮어쓰기", "같은 이름의 파일을 모두 원본으로 바꿉니다."),
        ("newer", "원본이 더 최신일 때만 덮어쓰기", "원본 수정 시각이 더 최신인 파일만 바꿉니다."),
        ("new", "덮어쓰지 않기 (신규 파일만 받기)", "같은 이름의 파일은 그대로 두고 없는 파일만 받습니다."),
    )

    EXAMPLES = 2

    def __init__(self, parent, count, same_count, examples, source_site, target_site, previews=None,
                 newer_count=0, summary="", others=(), queued=0):
        self.count, self.same_count, self.examples = count, same_count, examples
        self.previews_for = previews if callable(previews) else lambda older, same: previews or {}
        self.source_site, self.target_site = source_site, target_site
        self.newer_count, self.summary, self.others, self.queued = newer_count, summary, others, queued
        self.result = None
        self.choice = tk.StringVar(master=parent, value="")
        self.older = tk.BooleanVar(master=parent, value=False)
        self.same = tk.BooleanVar(master=parent, value=False)
        self.cards, self.numbers = {}, {}
        self.previews = self.previews_for(False, False)
        super().__init__(parent, "같은 이름의 파일이 있습니다")

    def body(self, master):
        card = theme.dialog_card(self, master)
        messagebox.kind_label(card, "question").pack(anchor="w", pady=(0, theme.space_2))
        ttk.Label(card, text=f"{self.target_site}에 같은 이름의 파일이 {self.count:,}개 있습니다.",
                  style="CardTitle.TLabel").pack(anchor="w")
        detail = ", ".join(self.examples[:self.EXAMPLES])
        if self.count > self.EXAMPLES:
            detail += f" 외 {self.count - self.EXAMPLES:,}개"
        ttk.Label(card, text=detail, style="Meta.TLabel", wraplength=messagebox.WIDE, justify="left").pack(
            anchor="w", pady=(theme.space_1, 0))
        if self.summary:
            ttk.Label(card, text=self.summary, wraplength=messagebox.WIDE, justify="left").pack(
                anchor="w", pady=(theme.space_3, 0))
        ttk.Label(card, text=f"{self.source_site} 원본으로 어떻게 할지 직접 선택해 주세요.",
                  wraplength=messagebox.WIDE, justify="left").pack(anchor="w", pady=(theme.space_2, 0))
        ttk.Label(card, text="덮어쓰기를 고르면 이 앱으로 전송한 기록이 없는 파일도 고른 규칙대로 바꿉니다." + "\n"
                  "마지막으로 받은 뒤 내용이 바뀐 파일은 계속 보류합니다.",
                  style="Meta.TLabel", justify="left").pack(anchor="w")
        for value, title, hint in self.OPTIONS:
            self.add_card(card, value, title, hint)
        self.older_box = self.same_box = None
        if self.newer_count:
            self.older_box = ttk.Checkbutton(
                card, variable=self.older, command=self.refresh, state="disabled", takefocus=False,
                text=f"{self.target_site} 쪽이 더 최신인 {self.newer_count:,}개도 {self.source_site}의 오래된 파일로 "
                     "덮어쓰기 (전체 덮어쓰기에서)")
            self.older_box.pack(anchor="w", pady=(theme.space_2, 0))
        if self.same_count:
            self.same_box = ttk.Checkbutton(card, variable=self.same, command=self.refresh, takefocus=False,
                                            text=f"수정 시각과 크기가 같은 {self.same_count:,}개도 덮어쓰기")
            self.same_box.pack(anchor="w", pady=(theme.space_1, 0))
        for label, number in self.others:
            count_label(card, f"{COUNT_LABELS.get(label, label)} {number:,}개",
                        COUNT_COLORS.get(label, theme.text)).pack(anchor="w", pady=(theme.space_1, 0))
        if self.queued:
            ttk.Label(card, text=f"지금 하는 작업이 끝나면 시작합니다. (앞에 {self.queued}개)", style="Sub.TLabel").pack(
                anchor="w", pady=(theme.space_2, 0))
        self.choice.trace_add("write", lambda *_: self.refresh())

    def add_card(self, parent, value, title, hint):
        box = tk.Frame(parent, background=theme.surface_inset, highlightthickness=2, cursor="hand2")
        box.pack(fill="x", pady=(theme.space_2, 0))
        inner = tk.Frame(box, background=theme.surface_inset)
        inner.pack(fill="x", padx=theme.space_3, pady=theme.space_2)
        mark = tk.Label(inner, text="○", font="font_heading", foreground=theme.checkbox_border, background=theme.surface_inset)
        mark.pack(side="left", anchor="n", padx=(0, theme.space_3))
        text = tk.Frame(inner, background=theme.surface_inset)
        text.pack(side="left", fill="x", expand=True)
        widgets = [box, inner, mark, text]
        for label in (count_label(text, title, theme.text, bold=True, background=theme.surface_inset),
                      count_label(text, hint, theme.text_sub, background=theme.surface_inset)):
            label.pack(anchor="w")
            widgets.append(label)
        preview = self.previews.get(value)
        if preview is not None and hasattr(preview, "parts"):
            row = tk.Frame(text, background=theme.surface_inset)
            row.pack(anchor="w", pady=(theme.space_1, 0))
            widgets.append(row)
            for name, number in preview.parts:
                widgets.append(count_label(row, f"{name} {number:,}", COUNT_COLORS[name], bold=name == "받기",
                                           background=theme.surface_inset))
                widgets[-1].pack(side="left", padx=(0, theme.space_3))
                self.numbers[value, name] = widgets[-1]
            if preview.note:
                widgets.append(count_label(text, preview.note, theme.warn, background=theme.surface_inset))
                widgets[-1].pack(anchor="w")
        elif preview is not None:
            widgets.append(count_label(text, preview, theme.text_sub, background=theme.surface_inset))
            widgets[-1].pack(anchor="w")
        self.cards[value] = box, mark, widgets
        for widget in widgets:
            widget.bind("<Enter>", lambda event, key=value: self.paint(key, hover=True), add="+")
            widget.bind("<Leave>", lambda event, key=value: self.paint(key), add="+")
            widget.bind("<ButtonRelease-1>", lambda event, key=value: self.choice.set(key), add="+")
        self.paint(value)

    def paint(self, value, hover=False):
        box, mark, widgets = self.cards[value]
        chosen = self.choice.get() == value
        background = theme.row_selected if chosen else theme.surface_pick if hover else theme.surface_inset
        border = theme.brand_red if chosen else theme.focus if hover else theme.ctl_border
        box.configure(highlightbackground=border, highlightcolor=border, background=background)
        for widget in widgets:
            widget.configure(background=background)
        mark.configure(text="●" if chosen else "○", foreground=theme.brand_red if chosen else theme.checkbox_border)

    def refresh(self):
        chosen = self.choice.get()
        if self.older_box is not None:
            if chosen != "all":
                self.older.set(False)   # 다른 규칙은 더 최신 파일을 덮지 않는다
            self.older_box.configure(state="normal" if chosen == "all" else "disabled")
        self.previews = self.previews_for(self.older.get(), self.same.get())
        for (value, name), label in self.numbers.items():
            label.configure(text=f"{name} {dict(self.previews[value].parts)[name]:,}")
        for value in self.cards:
            self.paint(value)
        self.confirm.configure(state="normal" if chosen else "disabled", text=self.confirm_text())
        self.reason.configure(text="" if chosen else "규칙을 하나 골라야 진행할 수 있습니다")

    def confirm_text(self):
        preview = self.previews.get(self.choice.get())
        total = dict(preview.parts)["받기"] if hasattr(preview, "parts") else 0
        if not total:
            return "선택한 대로 진행"
        return "대기열에 추가" if self.queued else f"{total:,}개 가져오기"

    def buttonbox(self):
        buttons = theme.dialog_footer(self)
        self.reason = ttk.Label(buttons, text="규칙을 하나 골라야 진행할 수 있습니다", style="Meta.TLabel")
        self.reason.pack(side="left")
        self.confirm, _ = theme.place_buttons(buttons, [
            ("선택한 대로 진행", "Primary.TButton", self.accept), ("취소", "Ghost.TButton", self.cancel)])
        self.confirm.configure(state="disabled")
        self.bind("<Escape>", self.cancel)

    def accept(self):
        if self.choice.get():
            self.result = self.choice.get(), self.older.get(), self.same.get()
        self.cancel()


class WorkDialog(simpledialog.Dialog):
    """Asked when something is clicked, or the window closed, while a plan or a copy is running."""

    def __init__(self, parent, title, message, choices):
        self.message, self.choices = message, choices
        self.result = None
        super().__init__(parent, title)

    def body(self, master):
        card = theme.dialog_card(self, master)
        messagebox.kind_label(card, "question").pack(anchor="w", pady=(0, theme.space_2))
        ttk.Label(card, text=self.message, wraplength=messagebox.NARROW, justify="left").pack(anchor="w")

    def buttonbox(self):
        theme.place_buttons(theme.dialog_footer(self), [
            (label, "Primary.TButton" if index == 0 else "Ghost.TButton", lambda chosen=value: self.choose(chosen))
            for index, (value, label) in enumerate(self.choices)])
        self.bind("<Escape>", self.cancel)

    def choose(self, value):
        self.result = value
        self.cancel()


def defer_sash_drag(split):
    """While the bar between lists and results is dragged, move only a line; lay out once on release.

    Redrawing the whole window on every mouse move takes long enough to leave ghost images behind.
    """
    line = tk.Frame(split, height=3, background=theme.focus)
    drag = {}

    def press(event):
        if split.identify(event.x, event.y) != "":
            drag["offset"] = event.y - split.sashpos(0)

    def move(event):
        if "offset" not in drag:
            return None
        drag["position"] = max(0, min(split.winfo_height() - 8, event.y - drag["offset"]))
        line.place(x=0, y=drag["position"], relwidth=1)
        line.lift()
        return "break"

    def release(event):
        position = drag.get("position")
        drag.clear()
        line.place_forget()
        if position is not None:
            split.sashpos(0, position)

    split.bind("<ButtonPress-1>", press, add="+")
    split.bind("<B1-Motion>", move, add="+")
    split.bind("<ButtonRelease-1>", release, add="+")
    return line


def sorted_keys(files, comparisons, sort):
    """Insertion order for a file list: parents before children, folders first, then by the chosen column."""
    if sort is None:
        return list(files)
    column, descending = sort
    name = lambda key: key.rsplit("/", 1)[-1].casefold()
    value = {"#0": name,
             "modified": lambda key: files[key].modified_ns,
             "size": lambda key: 0 if files[key].directory else files[key].size,
             "comparison": lambda key: comparisons[key]}[column]
    keys = sorted(files, key=name)
    keys.sort(key=value, reverse=descending)  # 값이 같으면 이름순이 유지된다
    keys.sort(key=lambda key: (key.count("/"), not files[key].directory))
    return keys


class FilePane:
    HEADINGS = {"#0": "파일명", "modified": "마지막 수정일", "size": "크기", "comparison": "비교"}

    def __init__(self, parent, title, on_sort=None):
        self.sort = None
        self.office = title.split()[0]
        self.is_source = False
        icons = Path(__file__).resolve().parents[2] / "assets"
        self.icons = {}
        for kind in ("folder", "file"):
            try:
                self.icons[kind] = tk.PhotoImage(master=parent, file=str(icons / f"{kind}.png"))
            except tk.TclError:
                self.icons[kind] = ""
        self.key = theme.offices[self.office][0]
        line, head = theme.pane_colors[self.key]
        tint = theme.offices[self.office][2]
        # 2px 색 테두리가 있는 카드. 위에 머리줄(제목·건수·조회 시각), 아래에 표.
        self.frame = tk.Frame(parent, background=tint, highlightthickness=2, highlightbackground=line,
                              highlightcolor=line)
        header = ttk.Frame(self.frame, style=f"{self.key}.Head.TFrame", padding=(theme.card_pad[0], theme.space_2))
        header.pack(fill="x")
        # 사무실 색 막대: 서울은 하늘색, 광주는 보라색(보내기·가져오기와 상관없이 사무실마다 같은 색)
        tk.Frame(header, width=4, background=theme.offices[self.office][1]).pack(side="left", fill="y", padx=(0, theme.space_2))
        self.title = ttk.Label(header, text=title, style=f"{self.key}.Head.Pane.TLabel")  # set_role에서 원본/대상에 맞게 바뀜
        self.title.pack(side="left")
        self.timestamp = ttk.Label(header, style=f"{self.key}.Head.Meta.TLabel")
        self.timestamp.pack(side="right")
        # 카드 안의 경로 입력칸은 없앴다(위의 경로 줄과 겹친다). 이 사무실 쪽 전체 경로는 제목에 마우스를 올리면 나온다.
        self.count = ttk.Label(header, style=f"{self.key}.Head.Meta.TLabel")
        self.count.pack(side="left", padx=(theme.space_3, 0))
        self.hint = ttk.Label(header, text="▶ 펼치기 · 더블클릭 들어가기", style=f"{self.key}.Head.Meta.TLabel")
        self.path = tk.StringVar(master=self.frame)
        Tooltip(self.title, lambda: self.path.get())
        table = ttk.Frame(self.frame, style=f"{self.key}.Card.TFrame")
        table.pack(fill="both", expand=True, padx=theme.card_pad[0], pady=(theme.space_2, theme.card_pad[1]))
        self.tree = ttk.Treeview(table, columns=("modified", "size", "comparison"), style=f"{self.key}.Files.Treeview",
                                 show="tree headings", selectmode="extended",
                                 height=2)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=theme.autohide(scrollbar))
        # 모든 열은 왼쪽 정렬이다. 남는 폭은 맨 오른쪽 비교 열만 받는다. 그래서 열 경계를 끌어 폭을 바꿔도
        # 왼쪽 열들(파일명·수정일·크기)은 서로 밀리지 않고, 창 크기를 바꿀 때도 비교 열만 늘고 줄어든다.
        for column, label, width, minimum, stretch in (
            ("#0", "파일명", 160, 100, False), ("modified", "마지막 수정일", 160, 160, False),
            ("size", "크기", 96, 96, False), ("comparison", "비교", 190, 120, True),  # 최소 창에서도 네 열이 다 들어가게 최소 폭을 줄였다
        ):
            self.tree.heading(column, text=label, anchor="w",
                              command=(lambda value=column: on_sort(value)) if on_sort else "")
            self.tree.column(column, width=width, minwidth=minimum, anchor="w", stretch=stretch)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("cmp_missing", foreground=theme.red_text)
        self.tree.tag_configure("cmp_newer", foreground=theme.warn)
        self.tree.tag_configure("target_only", foreground=theme.red_soft)
        self.tree.tag_configure("branch_error", foreground=theme.red_text)
        # 표는 줄 하나에 색을 하나만 쓸 수 있다. 줄 색은 내 쪽에 없는 항목(빨강), 원본이 더 최신인 항목(호박색), 내 쪽에만 있는 항목(연한 빨강)뿐이고
        # 나머지 비교 상태는 기호(▲ ▼ △)와 글자로 구분한다(UI_SPEC 14.2).
        self.table = table
        self.states = {}
        hover_rows(self.tree, theme.surface_pick)  # 마우스를 올린 줄만 배경을 한 단계 밝게(UI_SPEC 14.6)
        CellTip(self.tree, self.cell_tip)

    def chosen(self):
        """The selected rows that are real files or folders. A Shift+click range also takes in the hidden
        placeholder row inside a collapsed folder; it is not an item and must never be counted or sent."""
        return tuple(row for row in self.tree.selection() if not row.endswith("/:placeholder"))

    def cell_tip(self, row, column):
        """The size cell tells the exact byte count (the list shows MB); a name or comparison that is cut off is shown whole."""
        state = self.states.get(row)
        if column == "#2" and state is not None and state.regular:
            return f"{state.size:,} B"
        if column == "#0" and truncated(self.tree, row, column):
            return row
        if column == "#3" and truncated(self.tree, row, column, self.tree.set(row, "comparison")):
            return self.tree.set(row, "comparison")
        return None

    def set_role(self, name, source, sending=False):
        self.office = name
        self.is_source = source
        title = (f"보내는 곳 · {name}" if source else f"받는 곳 · {name} (파일이 바뀜)") if sending \
            else f"{name} {'원본' if source else '대상'}"
        self.title.configure(text=title,
                             style=f"{self.key}.Head.Warn.Pane.TLabel" if sending else f"{self.key}.Head.Pane.TLabel")
        self.tree.configure(displaycolumns="#all")
        self.show_headings()
        if source:
            self.hint.pack(side="left", padx=(theme.space_3, 0))
        else:
            self.hint.pack_forget()

    def show_headings(self):
        for column, label in self.HEADINGS.items():
            if column == "comparison" and not self.is_source:
                label = "비고"
            if self.sort is not None and self.sort[0] == column:
                label += " ▼" if self.sort[1] else " ▲"
            self.tree.heading(column, text=label)

    def update(self, files, queried_at, selected=None, *, comparisons, exists,
               opened, folder_counts, branch_errors, source, waiting=False, sort=None):
        if sort != self.sort:
            self.sort = sort
            self.show_headings()
        timestamp = f"목록 조회  {queried_at:%Y-%m-%d %H:%M:%S}"
        suffix = "" if exists else " · 연결 대기" if waiting else " · 폴더 없음"
        self.timestamp.configure(text=f"{timestamp}{suffix}")
        old_scroll = self.tree.yview()[0]
        focus = self.tree.focus()
        self.tree.delete(*self.tree.get_children())
        self.states = files
        self.count.configure(text=f"항목 {len(files):,}개")
        for key in sorted_keys(files, comparisons, sort):
            state = files[key]
            parent, name = parent_key(key), key.rsplit("/", 1)[-1]
            modified, size = file_details(state)
            if state.regular:
                size = display_size(state.size)
            if state.directory and key in folder_counts:
                size = f"{folder_counts[key]}개 항목"
            comparison_text = comparisons[key]
            tags = ["folder"] if state.directory else []
            base_status = comparison_text.split(" · ", 1)[0]
            if not source:
                # 대상 목록: 원본 쪽에 없는 항목만 연한 붉은색과 글자로 표시한다. 나중에 반대편 사무실에서 확인하기 위해서다.
                other = "광주" if self.office == "서울" else "서울"
                if base_status == f"{other} 없음" and not waiting:
                    comparison_text = f"● {other}에 없음"
                    tags.append("target_only")
                else:
                    comparison_text = ""
            else:
                comparison_text, row_tag = compare_label(comparison_text, self.office)
                if row_tag:
                    tags.append(row_tag)
            self.tree.insert(parent, "end", iid=key, text=name, image=self.icons["folder" if state.directory else "file"],
                             values=(modified.split(".")[0], size, comparison_text),
                             tags=tags, open=key in opened)
            if state.directory and (key not in folder_counts or key in branch_errors):
                failed = key in branch_errors
                self.tree.insert(key, "end", iid=f"{key}/:placeholder",
                                 text="불러오기 실패" if failed else "",
                                 tags=("branch_error",) if failed else ())
        selected = (selected,) if isinstance(selected, str) else selected or ()
        available = set(visible_tree_keys(self.tree))
        visible = [file_key(name) for name in selected if file_key(name) in available]
        if visible:
            self.tree.selection_set(*visible)
        if focus in available:
            self.tree.focus(focus)
        elif visible:
            self.tree.focus(visible[0])
        self.tree.yview_moveto(old_scroll)


QUEUE_HEIGHT = 250   # 대기열을 펼칠 때 아래 영역 높이(네 줄쯤 보인다)


class TransferApp:
    """Main comparison window. Each office folder is either a local Path or, when connected over FTPS,
    the other office's RemotePath read through `remote` (a RemoteSite). The window itself is the same."""

    pending_store = None   # items that could not be received, kept on this PC (CTL-06); None when it cannot be kept
    pending_items = ()
    plan_held = False      # the finished plan is waiting for another window or a pause
    # 보내기·받기 상태. 연결 실행에서만 바뀐다.
    hub = None
    sending = False
    pushing = False
    push_site = None
    send_area = None
    noticing = False
    wait_cancelled = False
    refresh_cancelled = False
    hint_text = ""
    way_buttons = ()
    # 대기열: 확인을 마친 작업이 차례로 실행된다. `job`은 화면에서 확인 중인 것, `running`은 실행 중인 작업이다.
    running = None
    run_text = ""       # 실행 중인 작업이 알려 주는 상태 줄. 화면 조회의 안내와 섞이지 않는다
    queue = ()
    finished = ()
    runner = None
    runner_remote = None
    runner_drive = None

    def __init__(self, root, source, target, log_path=None, remote=None, drive=None, hub=None):
        self.root = root
        self.hub = hub if remote is not None else None   # 보내기·받기. 연결 실행에서만 있다
        self.sending = False       # 화면의 방향: False 가져오기, True 보내기
        self.send_area = None      # 보내는 중인 곳("drive" 또는 None)
        self.pushing = False       # 승인한 보내기가 진행 중
        self.push_site = None      # 상대가 보낸 것을 받는 중이면 그 연결
        self.noticing = False      # 알림 창만 떠 있다(이때는 상대의 보내기를 받을 수 있다)
        self.way_buttons = []
        self.remote = remote
        self.drive_site = drive
        self.mode = "normal"
        self.seq_job = None
        self.seq = None            # 지금 보는 시퀀스·영상 화면
        self.views = {}
        self.sort = None            # (열, 내림차순). None이면 읽은 순서(이름순)
        self.roots = {"광주": source, "서울": target}
        self.relative = Path()
        if remote is None:
            self.local_site = "서울"
            self.source_site, self.target_site = "광주", "서울"
        else:
            self.local_site = remote.my_office
            self.source_site = remote.office
            self.target_site = remote.my_office
        self.source = self.roots[self.source_site]
        self.target = self.roots[self.target_site]
        self.waiting = False
        self.activity_start = None
        self.control = TransferControl()
        self.pausable = False       # 분석(계획)·여러 파일 전송 중에는 파일·묶음 사이에서 일시 정지할 수 있다
        self.phase = ""
        self.asking = False
        self.close_after_job = False
        self.seq_retry = None
        self.wait_text = ""
        self.batch_plan = ()
        self.busy_warned = set()
        self.deep = None            # 필터가 읽어 둔 하위 내용. 새로고침할 때 버린다
        self.deep_key = None
        self.deep_stop = Event()
        self.scanning = False
        self.warning_open = False
        self.busy = False
        self.peer_waiting = False
        self.close_requested = False
        self.remote_cancel = remote.cancel if remote is not None else Event()
        if remote is not None:
            remote.note = self.note_progress
        if drive is not None:
            drive.note = self.note_progress
        self.source_files = {}
        self.target_states = {}
        self.panel_files = {}
        self.open_paths = set()
        self.loaded_paths = set()
        self.branch_errors = set()
        self.failed_items = ()
        self.failed_policy = None
        self.job = None
        self.progress_updates = deque(maxlen=1)
        self.file_updates = deque(maxlen=1)
        self.log_updates = SimpleQueue()
        self.batch_entries = []
        self.last_results = []
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.runner = ThreadPoolExecutor(max_workers=1)   # 실행 전용. 화면의 조회와 따로 돈다
        self.queue, self.finished = [], []
        if remote is not None:
            self.runner_remote = remote.copy()
            if drive is not None:
                self.runner_drive = drive.copy(self.runner_remote.link)
        root.title("서울·광주 파일 전송")
        theme.install(root)
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        width, height = min(theme.window[0], screen_w - 60), min(theme.window[1], screen_h - 120)
        root.geometry(f"{width}x{height}+{(screen_w - width) // 2}+{max(0, (screen_h - height) // 2 - 20)}")
        root.minsize(min(theme.minimum_window[0], width), min(theme.minimum_window[1], height))
        root.protocol("WM_DELETE_WINDOW", self.close)

        shell = ttk.Frame(root, style="App.TFrame")
        shell.pack(fill="both", expand=True)
        header = ttk.Frame(shell, style="App.TFrame", padding=(theme.space_4, theme.space_3))
        header.pack(fill="x")
        ttk.Separator(shell).pack(fill="x")
        body = ttk.Frame(shell, style="App.TFrame")
        body.pack(fill="both", expand=True)
        self.logo = load_logo(header)
        if self.logo is not None:
            ttk.Label(header, image=self.logo, style="App.TLabel").pack(side="left", padx=(0, theme.space_3))
        self.title_label = ttk.Label(header, text="File Transfer", style="Title.App.TLabel")
        self.title_label.pack(side="left")
        self.mode_buttons = []
        self.mode_var = tk.StringVar(value="normal")
        self.build_sidebar(body, drive is not None)
        content = ttk.Frame(body, style="App.TFrame", padding=theme.space_4)
        content.pack(side="left", fill="both", expand=True)
        setup = ttk.Frame(header, style="App.TFrame")
        setup.pack(side="right")
        ttk.Label(setup, text="내 사무실", style="App.TLabel").pack(side="left", padx=(0, theme.space_2))
        self.site_choice = tk.StringVar(value=self.local_site)
        self.site_buttons = []
        for office in ("서울", "광주"):
            button = ttk.Radiobutton(setup, text=office, value=office, variable=self.site_choice,
                                     style="Segment.TRadiobutton", command=self.change_site)
            if remote is None:
                button.pack(side="left")
                self.site_buttons.append(button)
            elif office == self.local_site:
                # 연결 설정에서 정한 내 사무실은 바꿀 수 없다. 고정된 값으로만 보여 준다.
                ttk.Label(setup, text=office, style="Bold.App.TLabel").pack(side="left")
        ttk.Label(setup, text="전송 방향", style="App.TLabel").pack(side="left", padx=(theme.space_4, theme.space_2))
        self.direction = tk.StringVar(value=f"{self.source_site} → {self.target_site}")
        self.source_label = ttk.Label(setup, style="App.TLabel")
        self.source_label.pack(side="left")
        self.arrow_label = ttk.Label(setup, text="→", style="Red.App.TLabel")
        self.arrow_label.pack(side="left", padx=theme.space_1)
        self.target_label = ttk.Label(setup, style="App.TLabel")
        self.target_label.pack(side="left")
        self.flip_button = ttk.Button(setup, text="⇄", width=3, style="Ghost.TButton", command=self.reverse_direction)
        self.way = tk.StringVar(value="recv")
        self.way_frame = ttk.Frame(setup, style="App.TFrame")
        if self.hub is not None:
            self.way_frame.pack(side="left", padx=(theme.space_3, 0))
            other = remote.office
            for value, text, style, tip in (
                    ("recv", f"{other}에서 가져오기", "Recv.Segment.TRadiobutton", f"{other}의 파일을 이 PC로 가져옵니다"),
                    ("send", f"{other}로 보내기", "Send.Segment.TRadiobutton",
                     f"이 PC의 파일을 {other}로 보냅니다. {other}의 파일이 바뀝니다")):
                button = ttk.Radiobutton(self.way_frame, text=text, value=value, variable=self.way, style=style,
                                         command=self.change_way)
                button.pack(side="left")
                Tooltip(button, tip)
                self.way_buttons.append(button)
        # 전송 방향은 "다른 사무실 → 내 사무실"로 고정한다. 반대 방향 전환은 개발 테스트용이라 화면에는 두지 않는다.
        # (단추와 reverse_direction은 필요할 때 pack만 하면 되살릴 수 있게 남겨 둔다.)
        picker = ttk.Frame(content, style="App.TFrame")
        self.picker_frame = picker
        picker.pack(fill="x", pady=(0, theme.space_2))
        self.picker_label = ttk.Label(picker, text=f"{self.local_site}에서 폴더 선택", style="App.TLabel")
        self.picker_label.pack(side="left")
        self.path = tk.StringVar(value=str(self.roots[self.local_site]))
        self.path_entry = ttk.Entry(picker, textvariable=self.path, style="Path.TEntry", font="font_body")
        self.path_entry.pack(side="left", fill="x", expand=True, padx=theme.space_2)
        self.path_entry.bind("<Return>", self.apply_path_key)
        self.path_entry.bind("<Control-Return>", self.transfer_shortcut)
        self.browse_button = ttk.Button(picker, text="🗀 찾아보기", style="Secondary.TButton", command=self.browse)
        self.browse_button.pack(side="left")
        self.up_button = ttk.Button(picker, text="↑ 상위 폴더", style="Ghost.TButton", command=self.up)
        self.up_button.pack(side="left", padx=theme.space_2)
        self.refresh_button = ttk.Button(picker, text="⟳ 새로고침", style="Ghost.TButton", command=self.apply_path)
        self.refresh_button.pack(side="left")
        # 작업 경로, 필터 두 개, 보이는 항목 전체 선택을 한 줄에 둔다(UI_SPEC 14.1). 필터는 목록 카드 밖의 공통 한 줄이다.
        self.toolbar = ttk.Frame(content, style="App.TFrame")
        self.toolbar.pack(fill="x", pady=(0, theme.space_2))
        self.work_path = ttk.Frame(self.toolbar, style="App.TFrame")
        self.work_path.pack(side="left")
        self.filters = ttk.Frame(self.toolbar, style="App.TFrame")
        self.filters.pack(side="left", padx=(theme.space_4, 0))
        self.upper_frame = None

        # 목록 영역이 남는 높이를 모두 쓴다. 결과·로그는 평소 접어 두고 아래 한 줄 막대의 단추로 펼친다.
        split = ttk.Panedwindow(content, orient="vertical", style="Vertical.TPanedwindow", takefocus=False)
        split.pack(fill="both", expand=True)
        self.split_pane = split
        upper = ttk.Frame(split, style="App.TFrame", padding=(0, 0, 0, theme.space_1))
        lower = ttk.Frame(split, style="App.TFrame", padding=(0, theme.space_1, 0, 0))
        split.add(upper, weight=3)
        self.lower, self.dock_open = lower, False
        self.dock_bar = ttk.Frame(content, style="Card.TFrame", padding=(theme.space_4, theme.space_1))
        self.dock_bar.pack(fill="x", side="bottom", before=split, pady=(theme.space_2, 0))  # 창이 작아도 가려지지 않게 먼저 자리를 잡는다
        panes = ttk.Frame(upper, style="App.TFrame")
        panes.pack(fill="both", expand=True, pady=(0, theme.space_2))
        self.panes_frame, self.upper_frame = panes, upper
        panes.columnconfigure((0, 2), weight=1, uniform="offices")
        panes.columnconfigure(1, minsize=44)
        panes.rowconfigure(0, weight=1)
        arrow = self.pane_arrow = tk.Canvas(panes, width=44, height=44, background=theme.bg, highlightthickness=0, takefocus=False)
        self.pane_arrow_shape = arrow.create_polygon(
            4, 17, 24, 17, 24, 7, 40, 22, 24, 37, 24, 27, 4, 27, fill=theme.brand_red, outline="")  # 상자 없는 굵은 화살표
        arrow.grid(row=0, column=1, padx=4)
        self.gwangju = FilePane(panes, "광주 원본", self.sort_by)
        self.seoul = FilePane(panes, "서울 대상", self.sort_by)
        self.panes = {"광주": self.gwangju, "서울": self.seoul}
        for office, pane in self.panes.items():
            pane.tree.bind("<Double-1>", lambda event, site=office: self.open_folder(site, event))
            pane.tree.bind("<Button-1>", lambda event, site=office: self.guard_expander(site, event))
            pane.tree.bind("<<TreeviewOpen>>", lambda event, site=office: self.change_expansion(site, True))
            pane.tree.bind("<<TreeviewClose>>", lambda event, site=office: self.change_expansion(site, False))
            pane.tree.bind("<Right>", lambda event, site=office: self.change_expansion(site, True))
            pane.tree.bind("<Left>", lambda event, site=office: self.change_expansion(site, False))
            pane.tree.bind("<Return>", lambda event, site=office: self.open_folder(site))
            pane.tree.bind("<Control-Return>", self.transfer_shortcut)
            pane.tree.bind("<Button-3>", lambda event, site=office: self.show_list_menu(site, event))
            pane.tree.bind("<<TreeviewSelect>>", self.update_selection_label)
            pane.tree.bind("<Control-a>", lambda event, site=office: self.select_visible_shortcut(site))
            pane.tree.bind("<Control-A>", lambda event, site=office: self.select_visible_shortcut(site))

        self.hide_same = tk.BooleanVar()
        self.only_missing = tk.BooleanVar()
        self.hide_same_button = ttk.Checkbutton(
            self.filters, text="양쪽에서 같은 파일 숨기기", variable=self.hide_same,
            command=self.toggle_filter, style="App.TCheckbutton",
        )
        self.hide_same_button.pack(side="left")
        Tooltip(self.hide_same_button, "크기가 같고 수정 시각도 같거나 내 쪽이 더 최신인 파일을 숨기기")
        self.only_missing_button = ttk.Checkbutton(
            self.filters, text="서울에 없는 파일·폴더만 보기", variable=self.only_missing, command=self.toggle_filter,
            style="App.TCheckbutton",
        )
        self.only_missing_button.pack(side="left", padx=(theme.space_4, 0))
        self.select_visible_button = ttk.Button(
            self.toolbar, text="⛶ 보이는 항목 전체 선택", style="Ghost.TButton", command=self.select_visible,
        )
        self.select_visible_button.pack(side="right")

        controls = ttk.Frame(upper, style="Card.TFrame", padding=(theme.space_4, theme.space_2))
        controls.pack(fill="x", side="bottom", before=panes)  # 영역이 줄어도 전송 줄은 가려지지 않게 먼저 자리를 잡는다.
        controls.columnconfigure(1, weight=1)
        policy_box = ttk.Frame(controls, style="Card.TFrame")
        policy_box.grid(row=0, column=0, sticky="w")
        self.policy_label = ttk.Label(policy_box, text="가져오기 규칙", style="Meta.TLabel")
        self.policy_label.pack(anchor="w")
        self.policy_choices = {False: 0, True: 1}   # 방향별로 고른 규칙
        self.policy = ttk.Combobox(policy_box, state="readonly", values=tuple(POLICIES.values()), width=28)
        self.policy.current(0)
        self.policy.pack(anchor="w")
        progress_box = ttk.Frame(controls, style="Card.TFrame")
        progress_box.grid(row=0, column=1, sticky="ew", padx=theme.space_3)
        status_row = ttk.Frame(progress_box, style="Card.TFrame")
        status_row.pack(fill="x")
        self.status = ttk.Label(status_row, text="", style="Meta.TLabel", width=18)
        self.status.pack(side="left", fill="x", expand=True)
        # 상대의 답을 기다리는 동안에만 보인다
        self.cancel_wait_button = ttk.Button(status_row, text="조회 취소", style="Ghost.TButton", takefocus=False,
                                             command=self.cancel_wait)
        progress_row = ttk.Frame(progress_box, style="Card.TFrame")
        progress_row.pack(fill="x")
        self.progress_bar = ttk.Progressbar(progress_row, mode="determinate", maximum=100,
                                           style="Red.Horizontal.TProgressbar")
        self.progress_bar.pack(side="left", fill="x", expand=True)
        self.progress_label = ttk.Label(progress_row, text="0%", width=5, anchor="e")
        self.progress_label.pack(side="right")
        actions = ttk.Frame(controls, style="Card.TFrame")
        actions.grid(row=0, column=2, sticky="e")
        self.failed_button = ttk.Button(actions, text="남은 항목 다시 가져오기", style="Ghost.TButton",
                                        command=self.retry_failed, state="disabled")
        self.failed_button.pack(side="left", padx=(0, theme.space_2))
        # 일시 정지·중단은 작업 중에만 보인다(work_started / set_busy).
        self.pause_button = ttk.Button(actions, text="일시 정지", style="Ghost.TButton",
                                       command=self.toggle_pause, state="disabled")
        self.stop_button = ttk.Button(actions, text="중단", style="Ghost.TButton",
                                      command=self.request_stop, state="disabled")
        self.transfer_button = ttk.Button(actions, text="가져오기", style="Primary.TButton",
                                          command=self.start, state="disabled")
        self.transfer_button.pack(side="left")
        self.transfer_button.bind("<ButtonPress-1>", self.trace_press, add="+")
        # 알림 띠: 전송 줄 바로 위. 비어 있으면 높이가 없다.
        self.notices = Notices(upper, show_results=self.show_results_panel, open_folder=self.open_notice_folder,
                               retry_failed=self.retry_failed)
        self.notices.frame.pack(fill="x", side="bottom", after=controls)

        lower.columnconfigure(0, weight=115, uniform="feedback")
        lower.columnconfigure(1, weight=100, uniform="feedback")
        lower.rowconfigure(0, weight=1)
        self.results_panel = ttk.Frame(lower, style="Card.TFrame", padding=theme.card_pad)
        self.results_panel.grid(row=0, column=0, sticky="nsew", padx=(0, theme.space_3))
        self.log_panel = ttk.Frame(lower, style="Card.TFrame", padding=theme.card_pad)
        self.log_panel.grid(row=0, column=1, sticky="nsew")
        self.feedback = Feedback(self.results_panel, self.log_panel, log_path or data_directory() / "transfer.log")
        self.feedback.build_bar(self.dock_bar, self.toggle_dock)
        self.allow = tk.BooleanVar()
        if self.hub is not None:
            self.allow_button = ttk.Checkbutton(
                self.dock_bar, text=f"{push.subject(remote.office)} 보내는 파일 받기", variable=self.allow,
                command=self.change_allow)
            self.allow_button.pack(side="right", padx=theme.space_3, after=self.feedback.bar_open)
            Tooltip(self.allow_button, f"켜 두면 {remote.office}에서 보낸 파일이 묻지 않고 이 PC에 들어옵니다")
            root.after(500, self.watch_offers)
        self.set_view(self.relative, self.source_site, self.local_site)
        self.bind_keyboard()
        self.feedback.on_delete = self.delete_pending
        self.feedback.on_cancel = self.cancel_tasks
        self.feedback.on_show_queue = self.open_queue
        self.feedback.on_view = self.widen_queue
        self.open_pending(log_path or data_directory() / "transfer.log")
        root.bind_all("<ButtonPress-1>", self.on_busy_click, add="+")

        defer_sash_drag(split)

    NAV_ITEMS = (("normal", "일반 전송", "transfer"), ("sequence", "시퀀스 동기화", "sync"), ("video", "영상 동기화", "film"),
                 ("asset", "어셋", "layers"), ("shot", "애니데이터 동기화", "cube"))
    SIDEBAR_WIDE, SIDEBAR_NARROW = 224, 64
    FULL_SIDEBAR_FROM = 1440    # 창이 이보다 좁으면 사이드바는 아이콘만 남긴다(두 목록의 네 열이 모두 보이게)

    def build_sidebar(self, parent, with_modes):
        """The screens (일반 전송 · 시퀀스 · 영상 · 어셋 · 애니데이터) down the left, 전송 이력 at the bottom."""
        scale = screen_scale(parent)
        wanted = round(20 * scale)
        self.nav_icons = {}
        self.side_frame = tk.Frame(parent, background=theme.bg, width=self.SIDEBAR_WIDE)
        self.side_frame.pack(side="left", fill="y")
        self.side_frame.pack_propagate(False)
        tk.Frame(parent, width=1, background=theme.line).pack(side="left", fill="y")
        self.nav_bars, self.nav_labels = {}, {}
        items = self.NAV_ITEMS if with_modes else self.NAV_ITEMS[:1]
        top = tk.Frame(self.side_frame, background=theme.bg)
        top.pack(side="top", fill="x", pady=(theme.space_3, 0))
        for value, label, icon_name in items:
            icon = load_icon(parent, f"nav_{'history' if icon_name == 'history' else icon_name}", wanted, (20, 25, 30, 40))
            self.nav_icons[value] = icon
            row = tk.Frame(top, background=theme.bg)
            row.pack(fill="x", pady=(0, 2))
            bar = tk.Frame(row, width=3, background=theme.bg)
            bar.pack(side="left", fill="y")
            button = ttk.Radiobutton(row, text=label, value=value, variable=self.mode_var, style="Nav.TRadiobutton",
                                     command=self.change_mode, image=icon or "", compound="left")
            button.pack(side="left", fill="x", expand=True)
            self.nav_bars[value], self.nav_labels[value] = bar, label
            self.mode_buttons.append(button)
            Tooltip(button, lambda value=value: self.nav_labels[value] if self.sidebar_narrow else "")
        bottom = tk.Frame(self.side_frame, background=theme.bg)
        bottom.pack(side="bottom", fill="x", pady=(0, theme.space_3))
        tk.Frame(bottom, height=1, background=theme.line).pack(fill="x", padx=theme.space_3, pady=(0, theme.space_2))
        self.history_icon = load_icon(parent, "nav_history", wanted, (20, 25, 30, 40))
        row = tk.Frame(bottom, background=theme.bg)
        row.pack(fill="x")
        tk.Frame(row, width=3, background=theme.bg).pack(side="left", fill="y")
        self.history_button = ttk.Button(row, text="전송 이력", style="Nav.TButton", command=self.toggle_dock,
                                         image=self.history_icon or "", compound="left", takefocus=False)
        self.history_button.pack(side="left", fill="x", expand=True)
        Tooltip(self.history_button, lambda: "전송 이력(결과·로그) 펼치기·접기")
        self.sidebar_narrow = False
        self.mode_var.trace_add("write", lambda *_: self.mark_sidebar())
        self.mark_sidebar()
        self.root.bind("<Configure>", self.fit_sidebar, add="+")

    def mark_sidebar(self):
        """The red bar at the left of the screen that is open now."""
        for value, bar in self.nav_bars.items():
            bar.configure(background=theme.brand_red if self.mode_var.get() == value else theme.bg)

    def fit_sidebar(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        narrow = self.root.winfo_width() < self.FULL_SIDEBAR_FROM
        if narrow == self.sidebar_narrow:
            return
        self.sidebar_narrow = narrow
        self.side_frame.configure(width=self.SIDEBAR_NARROW if narrow else self.SIDEBAR_WIDE)
        for value, button in zip(self.nav_labels, self.mode_buttons):
            button.configure(text="" if narrow else self.nav_labels[value])
        self.history_button.configure(text="" if narrow else "전송 이력")

    def toggle_dock(self):
        """Open or close the results and log area under the lists. Closed, only the one-line bar is left."""
        if self.dock_open:
            self.split_pane.forget(self.lower)
            self.dock_open = False
        else:
            self.split_pane.add(self.lower, weight=2)
            self.dock_open = True
            self.root.update_idletasks()  # 지금 높이로 경계 위치를 잡는다
            self.place_sash()
        self.feedback.set_dock_open(self.dock_open)

    def place_sash(self, height_below=380):
        """The opened area starts about 380 px high; the lists keep at least about 200 px (less in a very small window).
        The user can drag the bar."""
        height = self.split_pane.winfo_height()
        if self.dock_open and height > 100:
            self.split_pane.sashpos(0, max(height - height_below, min(200, height // 2)))

    def show_work_buttons(self, show):
        """Pause and stop are only on screen while a transfer or a plan is running. While a task runs they take the
        place of the retry button."""
        if self.running is None:
            self.failed_button.pack(side="left", padx=(0, theme.space_2), before=self.transfer_button)
        else:
            self.failed_button.pack_forget()
        if show:
            for button in (self.pause_button, self.stop_button):
                button.pack(side="left", padx=(0, theme.space_2), before=self.transfer_button)
        else:
            self.pause_button.pack_forget()
            self.stop_button.pack_forget()

    def bind_keyboard(self):
        self.root.bind("<Tab>", lambda event: self.move_focus())
        self.root.bind("<Shift-Tab>", lambda event: self.move_focus(reverse=True))
        self.root.bind("<ISO_Left_Tab>", lambda event: self.move_focus(reverse=True))
        self.root.bind("<F5>", self.refresh_shortcut)
        self.root.bind("<Alt-Up>", self.up_shortcut)
        self.root.bind("<BackSpace>", self.backspace_shortcut)
        self.root.bind("<Control-Return>", self.transfer_shortcut)
        for widget, help_text in (
            (self.refresh_button, "목록 새로고침 · F5"),
            (self.up_button, "상위 폴더 · Alt+↑ 또는 Backspace"),
            (self.path_entry, "입력한 경로 열기 · Enter"),
            (self.select_visible_button, "보이는 원본 항목 전체 선택 · Ctrl+A"),
            (self.transfer_button, self.transfer_tip),
            (self.failed_button, self.failed_tip),
        ):
            Tooltip(widget, help_text)
        for pane in self.panes.values():
            Tooltip(pane.hint, "펼치기 · →    접기 · ←    폴더로 들어가기 · Enter")  # 키보드 안내
        theme.hand_cursor(self.root)

    # 단추가 막혀 있을 때는 올리면 왜 막혔는지, 쓸 수 있을 때는 무엇을 하는지(단축키)를 알려 준다.
    def disabled(self, button):
        return str(button.cget("state")) == "disabled"

    def transfer_tip(self):
        if not self.disabled(self.transfer_button):
            if self.sending:
                return f"선택한 항목 {self.remote.office}로 보내기 · Ctrl+Enter"
            return "선택한 항목 가져오기 · Ctrl+Enter"
        if self.busy or self.waiting:
            return "확인이 끝난 뒤에 누를 수 있습니다"
        return "원본 목록에서 파일이나 폴더를 먼저 고르세요" if self.mode == "normal" else "컷·영상·어셋을 먼저 고르세요"

    def failed_tip(self):
        if not self.disabled(self.failed_button):
            return "저장된 남은 항목을 한 폴더(또는 에피소드)씩 다시 받습니다"
        return "작업 중에는 쓸 수 없습니다" if self.busy or self.waiting else "다시 받을 남은 항목이 없습니다"

    def move_focus(self, reverse=False):
        widgets = [
            *self.site_buttons, self.flip_button, *self.way_buttons, self.path_entry, self.browse_button,
            self.up_button, self.refresh_button, self.panes[self.source_site].tree,
            self.hide_same_button, self.only_missing_button, self.select_visible_button,
            self.panes[self.target_site].tree, self.policy, self.failed_button,
            self.transfer_button, *(item[0] for item in self.feedback.filter_buttons.values()),
            self.feedback.tree, self.feedback.details, self.feedback.open_button,
            self.feedback.reset_button, self.feedback.log,
        ]
        target = next_focus(widgets, self.root.focus_get(), reverse)
        if target is not None:
            target.focus_set()
        return "break"

    def apply_path_key(self, event=None):
        if self.job is None:
            self.apply_path()
        return "break"

    def show_list_menu(self, office, event):
        """Right click on a list: show in Explorer, copy the path. Reading only, so it works during a transfer.
        It does not change what is selected for transfer."""
        key = self.panes[office].tree.identify_row(event.y)
        if key not in self.panel_files.get(office, {}):
            key = ""   # 빈 곳: 지금 보는 폴더
        inner = relative_file_path(key) if key else Path()
        mine = self.remote is None or office == self.local_site
        here = self.roots[self.local_site if self.remote is not None else office] / self.relative / inner
        folder = paired_paths(self.roots, self.relative)[office]
        shown = str(PureWindowsPath(self.shown(folder), *inner.parts))
        return list_menu(self.panes[office].tree, event, here, mine, shown)

    def refresh_shortcut(self, event=None):
        if not self.refuse("새로고침"):
            if self.mode == "normal":
                self.apply_path()
            else:
                self.seq.reload()
        return "break"

    def up_shortcut(self, event=None):
        if not self.refuse("다른 폴더로 이동"):
            self.up()
        return "break"

    def backspace_shortcut(self, event):
        focused = event.widget
        if isinstance(focused, (tk.Entry, ttk.Entry)) or (
            isinstance(focused, tk.Text) and focused.cget("state") != "disabled"
        ):
            return None
        return self.up_shortcut()

    def trace(self, text):
        """A line in the log file only, not on screen: with these a click that seemed to do nothing can be followed.
        Counts and states only, no file names."""
        logging.info("[전송 진단] %s", text)

    def trace_press(self, event=None):
        """Also records a press on the disabled button, which runs no command."""
        if self.mode == "normal":
            chosen = " · ".join(f"{site} 목록 선택 {len(self.panes[site].chosen())}개"
                                for site in (self.source_site, self.target_site))
        else:
            chosen = f"선택 {len(self.seq.selected()) if self.seq is not None else 0}개"
        self.trace(f"버튼 눌림 · {'꺼짐' if self.disabled(self.transfer_button) else '켜짐'} · 화면 {self.mode} · "
                   f"{chosen} · 작업 {self.job is not None} · 조회 {self.waiting} · 잠김 {self.busy}")

    def ask(self, title, show):
        """Show a question and record that it was shown and what was answered."""
        self.trace(f"{title} 창 표시")
        answer = show()
        self.trace(f"{title} 창 답 · {answer}")
        return answer

    def transfer_shortcut(self, event=None):
        self.trace("전송 단축키 입력")
        if not self.refuse("새 전송을 시작"):
            self.transfer_button.invoke()
        return "break"

    def refuse(self, action):
        """True while a transfer or a query is running; the user is told why the action cannot be done."""
        if self.job is None and not self.waiting:
            return False
        if self.job is not None:
            work = self.phase if self.pausable and self.phase else "전송"
            reason = (f"일시 정지해 둔 {work} 작업이 있어 {action}할 수 없습니다. 이어서 진행해 마치거나 중단한 뒤 다시 하세요."
                      if self.control.paused.is_set() else
                      f"{work} 중이라 {action}할 수 없습니다. 끝난 뒤에 다시 하거나 '중단'을 누르세요.")
        else:
            reason = f"조회 중이라 {action}할 수 없습니다. 끝날 때까지 기다리거나 '조회 취소'를 누르세요."
        self.hint(reason, 10)   # 창을 띄우지 않는다. 진행 줄에 이유를 보여 준다
        return True

    def dialog_open(self):
        """Is one of our windows waiting for an answer? Then no second window and no closing."""
        try:
            grabbed = self.root.grab_current()
        except (KeyError, tk.TclError):
            return True  # 목록 상자처럼 Tk가 만든 창이 입력을 잡고 있다
        return isinstance(grabbed, tk.Misc) and grabbed is not self.root

    def browse(self):
        current = self.roots[self.local_site] / self.relative
        folder = filedialog.askdirectory(parent=self.root, mustexist=True,
                                         initialdir=str(current if current.is_dir() else self.roots[self.local_site]))
        if folder:
            self.apply_path(folder)

    def apply_path(self, value=None):
        self.deep = None  # 사용자가 새로고침했다. 상대 하위 내용도 다시 읽는다
        value = self.path.get() if value is None else value
        if value == str(self.roots[self.local_site] / self.relative):
            return self.refresh()
        try:
            relative = mapped_relative(value, self.roots[self.local_site])
        except (OSError, ValueError) as error:
            messagebox.showerror("폴더를 열 수 없습니다", str(error), parent=self.root)
            return False
        return self.set_view(relative, self.source_site, self.local_site)

    def change_site(self):
        local = self.site_choice.get()
        source = "광주" if local == "서울" else "서울"
        if not self.set_view(self.relative, source, local):
            self.site_choice.set(self.local_site)

    def change_direction(self, event=None):
        source = self.direction.get().split(" → ")[0]
        if not self.set_view(self.relative, source, self.local_site):
            self.direction.set(f"{self.source_site} → {self.target_site}")

    def reverse_direction(self):
        self.direction.set(f"{self.target_site} → {self.source_site}")
        self.change_direction()

    def update_selection_label(self, event=None):
        if self.mode != "normal":
            self.update_sequence_button(len(self.seq.selected()))
            return
        count = len(self.panes[self.source_site].chosen())
        self.transfer_button.configure(text=self.action_text("항목", count),
                                       state="normal" if count and self.job is None and not self.waiting
                                       and not self.busy else "disabled")

    def up(self):
        if self.relative.parts:
            self.set_view(self.relative.parent, self.source_site, self.local_site)

    def open_folder(self, office, event=None):
        tree = self.panes[office].tree
        if event and tree.identify_element(event.x, event.y).endswith("indicator"):
            return "break"
        key = tree.identify_row(event.y) if event else tree.focus()
        state = self.panel_files.get(office, {}).get(key)
        if state is not None and state.directory and not self.refuse("다른 폴더로 이동"):
            self.set_view(self.relative / relative_file_path(key), self.source_site, self.local_site)
        return "break"

    def guard_expander(self, office, event):
        # 상대 사무실 응답을 기다리는 동안(필터 확인 등)에는 폴더를 펼치거나 들어가지 못하게 막는다.
        indicator = self.panes[office].tree.identify_element(event.x, event.y).endswith("indicator")
        if indicator and self.refuse("폴더 펼치기를 사용"):
            return "break"
        return "break" if self.waiting else None

    def folder_key(self, office, key):
        entries = self.panel_files[office]
        if key in entries:
            return key if entries[key].directory else None
        folded = key.casefold()
        return next((path for path, state in entries.items() if state.directory and path.casefold() == folded), None)

    def change_expansion(self, office, opening):
        if self.refuse("폴더 펼치기를 사용"):
            return "break"
        tree = self.panes[office].tree
        key = tree.focus()
        state = self.panel_files.get(office, {}).get(key)
        if state is None or not state.directory:
            return None
        selected = self.panes[self.source_site].chosen()
        target_keys = {path for path in self.open_paths if path.casefold() == key.casefold()}
        if opening and not target_keys:
            self.load_children(key, paired_paths(self.roots, self.relative), self.source_site)
            self.open_paths.add(key)
        elif not opening and target_keys:
            folded = key.casefold()
            self.open_paths = {path for path in self.open_paths
                               if path.casefold() != folded and not path.casefold().startswith(f"{folded}/")}
        else:
            return "break"
        self.source_files = self.panel_files[self.source_site].copy()
        self.render_lists(self.source_site, selected)
        self.update_selection_label()
        return "break"

    def render_breadcrumbs(self):
        for child in self.work_path.winfo_children():
            child.destroy()
        ttk.Label(self.work_path, text="양쪽 작업 경로 ·", style="App.TLabel").pack(
            side="left", padx=(0, theme.space_1))
        parts = self.relative.parts
        if not parts:
            ttk.Label(self.work_path, text="작업 폴더", style="Bold.App.TLabel").pack(side="left")
            return
        crumbs = [("작업 폴더", Path())]
        for index, part in enumerate(parts, start=1):
            label = f"{part.upper()}:" if index == 1 and len(part) == 1 and part.isascii() and part.isalpha() else part
            crumbs.append((label, Path(*parts[:index])))
        for label, location in crumbs[:-1]:
            ttk.Button(self.work_path, text=label, style="Crumb.TButton", takefocus=False,
                       command=lambda path=location: self.go_to(path)).pack(side="left")
            ttk.Label(self.work_path, text="›", style="App.TLabel").pack(side="left", padx=theme.space_1)
        ttk.Label(self.work_path, text=crumbs[-1][0], style="Bold.App.TLabel").pack(side="left")

    def go_to(self, relative):
        if not self.refuse("다른 폴더로 이동"):
            self.set_view(relative, self.source_site, self.local_site)

    def set_view(self, relative, source_site, local_site):
        if self.job is not None:
            return False
        target_site = "서울" if source_site == "광주" else "광주"
        paths = paired_paths(self.roots, relative)
        changed = (relative, source_site, local_site) != (self.relative, self.source_site, self.local_site)
        if not self.refresh(selected=() if changed else None, paths=paths, direction=(source_site, target_site),
                            restore=relative == self.relative):
            return False
        self.relative, self.local_site = relative, local_site
        self.source_site, self.target_site = source_site, target_site
        self.source, self.target = paths[source_site], paths[target_site]
        self.path.set(str(paths[local_site]))
        self.picker_label.configure(text=f"{local_site}에서 폴더 선택")
        self.render_breadcrumbs()
        self.direction.set(f"{source_site} → {target_site}")
        self.source_label.configure(text=source_site)
        self.target_label.configure(text=target_site)
        source_key, local_key = theme.offices[source_site][0], theme.offices[local_site][0]
        self.source_label.configure(style=office_style(source_site))
        self.target_label.configure(style=office_style(target_site))
        self.only_missing_button.configure(text=f"{target_site}에 없는 파일·폴더만 보기")
        self.sending = self.hub is not None and source_site == local_site
        for office, pane in self.panes.items():
            is_source = office == source_site
            pane.set_role(office, is_source, self.sending)
            pane.frame.grid(row=0, column=0 if is_source else 2, sticky="nsew")
        self.show_way()
        self.update_selection_label()
        if changed:
            self.set_failed_items(())
            self.sync_failed_items()
        return True

    # -- 시퀀스 동기화 -------------------------------------------------------
    SEND_TABS = ("normal", "video", "shot")   # 보내기가 되는 탭. 시퀀스와 어셋은 가져오기만

    def change_mode(self):
        mode = self.mode_var.get()
        if mode == self.mode or self.busy or self.waiting:
            self.mode_var.set(self.mode)
            return
        if self.sending:
            self.switch_way(False)  # 탭을 옮기면 항상 가져오기부터. 보내기는 다시 눌러야 한다
            if self.sending:
                self.mode_var.set(self.mode)
                return
        if self.hub is not None:
            if mode in self.SEND_TABS:
                self.way_frame.pack(side="left", padx=(theme.space_3, 0))
            else:
                self.way_frame.pack_forget()
        previous, self.mode = self.mode, mode
        if mode != "normal":
            if previous == "normal":
                self.picker_frame.pack_forget()
                self.toolbar.pack_forget()
                self.panes_frame.pack_forget()
            else:
                self.seq.frame.pack_forget()
            self.transfer_button.configure(command=self.start_sequence)
            self.show_view()
        else:
            self.seq.frame.pack_forget()
            self.picker_frame.pack(fill="x", pady=(0, theme.space_2), before=self.split_pane)
            self.toolbar.pack(fill="x", pady=(0, theme.space_2), before=self.split_pane)
            self.panes_frame.pack(fill="both", expand=True, pady=(0, theme.space_2))
            self.transfer_button.configure(command=self.start)
            # 시퀀스 전송이 바꿔 둔 원본·대상 경로를 일반 전송의 폴더로 되돌린다.
            paths = paired_paths(self.roots, self.relative)
            self.source, self.target = paths[self.source_site], paths[self.target_site]
            self.seq_retry = None
            self.set_failed_items(())
            self.sync_failed_items()
            self.update_selection_label()

    def show_view(self):
        """The sync screen of the current tab and direction; each keeps its own place."""
        from .sequence import SequenceView
        key = (self.mode, self.sending)
        if key not in self.views:
            kind = {"sequence": "render", "video": "edit", "asset": "asset", "shot": "shot"}[self.mode]
            self.views[key] = SequenceView(self, self.upper_frame, self.drive_site, kind, sending=self.sending)
        self.seq = self.views[key]
        self.seq.frame.pack(fill="both", expand=True, pady=(0, theme.space_2))
        self.seq_retry = None
        self.set_failed_items(())
        self.sync_failed_items()
        theme.hand_cursor(self.seq.frame)
        self.seq.open()

    # -- 전송 방향 -----------------------------------------------------------
    def change_way(self):
        wanted = self.way.get() == "send"
        if wanted == self.sending:
            return
        if self.job is not None or self.busy or self.waiting:
            self.way.set("send" if self.sending else "recv")
            return
        self.switch_way(wanted)

    def switch_way(self, sending):
        if self.mode == "normal":
            source = self.local_site if sending else self.remote.office
            if not self.set_view(self.relative, source, self.local_site):
                self.way.set("send" if self.sending else "recv")
            return
        self.seq.frame.pack_forget()
        self.sending = sending
        self.show_way()
        self.show_view()

    def show_way(self):
        """Colors, words and rules that go with the direction on screen."""
        if self.hub is None:
            return
        sending = self.sending
        if self.mode != "normal":
            mine, other = self.local_site, self.remote.office
            self.source_label.configure(text=mine if sending else other)
            self.target_label.configure(text=other if sending else mine)
        else:
            self.source_label.configure(text=self.source_site)
            self.target_label.configure(text=self.target_site)
        self.way.set("send" if sending else "recv")
        for label in (self.source_label, self.target_label):
            label.configure(style=office_style(str(label.cget("text"))))
        self.arrow_label.configure(style="Warn.App.TLabel" if sending else "Red.App.TLabel")
        self.pane_arrow.itemconfigure(self.pane_arrow_shape, fill=theme.warn if sending else theme.brand_red)
        self.transfer_button.configure(style="Send.Primary.TButton" if sending else "Primary.TButton")
        rules = tuple(push.PUSH_RULES.values()) if sending else tuple(POLICIES.values())
        if tuple(self.policy.cget("values")) != rules:
            self.policy_choices[not sending] = max(0, self.policy.current())
            self.policy.configure(values=rules)
            self.policy.current(self.policy_choices[sending])
            self.policy_label.configure(text="보내기 규칙" if sending else "가져오기 규칙")

    def action_text(self, unit, count):
        """The words on the transfer button, the same on every tab."""
        if not count:
            return "보내기" if self.sending else "가져오기"
        if self.running is not None:
            return f"대기열에 {count:,}개 추가"
        if self.sending:
            return f"{self.remote.office}로 {unit} {count:,}개 보내기"
        other = self.remote.office if self.remote is not None else self.source_site
        return f"{other}에서 {unit} {count:,}개 가져오기"

    def update_sequence_button(self, count, files=None):
        if self.mode == "normal":
            return
        kind = self.seq.kind if self.seq is not None else "edit"
        unit = {"render": "컷", "edit": "영상", "asset": "어셋", "shot": "컷"}[kind]
        if files and count:
            unit, count = "파일", files
        self.transfer_button.configure(text=self.action_text(unit, count),
                                       state="normal" if count and self.job is None else "disabled")

    def start_sequence(self):
        """Plan the selected cuts (or videos) of one episode; the rest is the same approved-plan flow."""
        if self.job is not None or self.seq is None:
            self.trace("시작 안 함 · 다른 작업 중이거나 동기화 화면이 없음")
            return
        names, only = self.seq.request()
        if not names:
            self.trace("시작 안 함 · 선택 항목 없음")
            return
        self.trace(f"동기화 분석 시작 · 선택 {len(names)}개")
        base = self.seq.base()
        if self.sending:
            self.start_send("drive", base, names, only)
            return
        self.start_sequence_job(names, base, only)

    def start_sequence_job(self, names, base, only):
        site = self.drive_site
        target_root = site.local_root.joinpath(*base.parts)
        self.seq_job = (site, base.as_posix(), target_root, only)
        self.source = site.root.joinpath(*base.parts)
        self.target = target_root
        self.source_site, self.target_site = site.office, site.my_office
        self.set_busy(True)
        self.begin_progress()
        self.status.configure(text="가져올 대상 확인 중…")
        self.wait_text = ""
        self.begin_activity()
        self.work_started("분석")
        self.job = self.executor.submit(self.make_plan, names, "all")
        self.root.after(100, self.confirm_batch, names, tuple(POLICIES)[self.policy.current()], [])

    def note_progress(self, text):
        """Called from a worker thread to tell the screen how far a long read or plan has come."""
        self.wait_text = text

    def shown(self, path):
        site = self.seq_job[0] if self.seq_job is not None else self.remote
        if self.drive_site is not None and isinstance(path, RemotePath) and path.is_relative_to(self.drive_site.root):
            site = self.drive_site
        return site.display(path) if isinstance(path, RemotePath) else str(path)

    def wait_for_remote(self, task, text):
        """Run a slow request for the other office while the window stays responsive but locked."""
        if self.waiting:
            raise OSError("이미 상대 사무실에 요청 중입니다.")
        was_busy = self.busy
        self.waiting = True
        self.wait_cancelled = False
        if not was_busy:
            self.set_busy(True)
        self.status.configure(text=text)
        self.wait_text = ""
        started_here = self.activity_start is None
        self.begin_activity()
        began = time.monotonic()
        self.show_wait_cancel(True)
        future = self.executor.submit(task)
        finished = tk.BooleanVar(self.root)

        def poll():
            if future.done():
                finished.set(True)
            else:
                if self.wait_cancelled:
                    self.status.configure(text="조회를 취소하는 중…")
                elif self.wait_text:
                    self.status.configure(text=self.wait_text)
                elif self.running is not None and time.monotonic() - began > 3:
                    # 상대가 파일을 받는 동안은 그 파일이 끝난 뒤에 답한다. 이유를 알려 준다.
                    self.status.configure(text=f"{text} 상대가 파일을 받는 중이라 늦어질 수 있습니다.")
                self.root.after(50, poll)

        self.root.after(50, poll)
        self.root.wait_variable(finished)
        self.show_wait_cancel(False)
        if started_here:
            self.end_activity()
        self.waiting = False
        if not was_busy:
            self.set_busy(False)
        if self.close_requested:
            raise OSError("종료를 요청해 상대 사무실 요청을 중단했습니다.")
        if self.wait_cancelled:
            self.wait_cancelled = False
            self.remote_cancel.clear()   # 화면 쪽 요청만 멈추는 신호다. 다음 조회를 위해 되돌린다
            future.exception()
            raise WaitCancelled("조회를 취소했습니다.")
        return future.result()

    def show_wait_cancel(self, show):
        """The button that gives up waiting for the other office. Not while a long scan has its own stop button."""
        if show and self.remote is not None and not self.scanning:
            self.cancel_wait_button.pack(side="right", padx=(theme.space_2, 0))
        else:
            self.cancel_wait_button.pack_forget()

    def cancel_wait(self):
        if self.waiting and not self.wait_cancelled:
            self.wait_cancelled = True
            self.remote_cancel.set()
            self.status.configure(text="조회를 취소하는 중…")

    def hint(self, text, seconds=8):
        """A short remark on the progress line instead of a window. It goes away by itself after a few seconds."""
        self.hint_text = text
        self.status.configure(text=text)
        self.root.after(seconds * 1000, self.clear_hint, text)

    def clear_hint(self, text):
        if self.hint_text == text:
            self.hint_text = ""
            if str(self.status.cget("text")) == text:
                self.status.configure(text="")

    def show_results_panel(self):
        """"결과 보기" on a notice strip: open the results and log area at the results."""
        if not self.dock_open:
            self.toggle_dock()
        if self.feedback.status == QUEUE:
            self.feedback.status = "전체"
            self.feedback.render()

    def open_notice_folder(self, folder):
        if reveal(folder) is None:
            self.hint("폴더를 찾을 수 없습니다.")

    def read_folder(self, folder):
        try:
            if isinstance(folder, RemotePath):
                entries = self.wait_for_remote(lambda: self.remote.list_files(folder),
                                               f"{self.remote.office} 폴더 조회 중…")
                return entries, True
            require_local_folder(folder)
            return list_files(folder), True
        except FileNotFoundError:
            return {}, False

    def read_targets(self, folder, names):
        """This PC's state for each name in a folder. When the other office is remote the lists can be long,
        so one background task checks the folder once and reads each name, with progress on screen."""
        if self.remote is None:
            return {name: self.read_entry(folder / name) for name in names}
        if isinstance(folder, RemotePath):
            # 보내기: 받는 쪽이 상대다. 상대 폴더 목록 한 번으로 이름들을 맞춘다.
            try:
                there = self.wait_for_remote(lambda: self.remote.list_files(folder),
                                             f"{self.remote.office}와 비교 중…")
            except FileNotFoundError:
                there = {}
            except PeerWaiting:
                there, self.peer_waiting = {}, True
            folded = {name.casefold(): state for name, state in there.items()}
            return {name: folded.get(name.casefold()) for name in names}

        def task():
            try:
                require_local_folder(folder)
            except FileNotFoundError:
                return {name: None for name in names}
            states = {}
            for index, name in enumerate(names, 1):
                states[name] = inspect_file(folder / name)
                if index % 500 == 0:
                    self.note_progress(f"내 폴더와 비교 중… {index:,}/{len(names):,}")
            return states

        return self.wait_for_remote(task, "내 폴더와 비교 중…")

    def read_entry(self, path):
        try:
            if isinstance(path, RemotePath):
                return self.wait_for_remote(lambda: self.remote.entry(path), f"{self.remote.office} 확인 중…")
            require_local_folder(path.parent)
            return inspect_file(path)
        except FileNotFoundError:
            return None

    def load_children(self, key, paths, source_site):
        target_site = "서울" if source_site == "광주" else "광주"
        relative = relative_file_path(key)
        for office, root in paths.items():
            parent = self.folder_key(office, key)
            if parent is None or (office, parent) in self.loaded_paths:
                continue
            self.loaded_paths.add((office, parent))
            try:
                children, _ = self.read_folder(root / relative)
            except WaitCancelled:
                self.loaded_paths.discard((office, parent))
                self.hint("조회를 취소했습니다.")
                return
            except OSError:
                self.branch_errors.add((office, parent))
                continue
            batch = None
            if office == source_site and self.remote is not None and children:
                try:
                    batch = self.read_targets(paths[target_site] / relative, list(children))
                except OSError:
                    batch = {name: None for name in children}
                    self.branch_errors.add((office, parent))
            for name, state in children.items():
                child = f"{parent}/{name}"
                self.panel_files[office][child] = state
                if office == source_site:
                    if batch is not None:
                        self.target_states[child] = batch[name]
                        continue
                    try:
                        self.target_states[child] = self.read_entry(paths[target_site] / relative / name)
                    except OSError:
                        self.target_states[child] = None
                        self.branch_errors.add((office, parent))

    def refresh(self, selected=None, check_name=None, *, paths=None, direction=None, restore=True):
        source_site, target_site = direction or (self.source_site, self.target_site)
        paths = paths or paired_paths(self.roots, self.relative)
        if selected is None:
            selected = self.panes[source_site].chosen()
        if self.waiting:
            return False
        if self.remote is not None:
            self.remote.forget()
        if self.deep is not None:
            self.deep["known"] = None  # 내 쪽 파일은 다시 대조한다. 상대 하위는 새로고침 때만 다시 읽는다
        self.peer_waiting = False
        self.refresh_cancelled = False
        try:
            files, exists, times = {}, {}, {}
            for office, folder in paths.items():
                if not isinstance(self.roots[office], RemotePath):
                    require_local_folder(self.roots[office])
                try:
                    files[office], exists[office] = self.read_folder(folder)
                except PeerWaiting:
                    # 상대 프로그램이 아직 실행되지 않았다. 오류가 아니라 연결 대기 상태로 보여 준다.
                    files[office], exists[office] = {}, False
                    self.peer_waiting = True
                times[office] = datetime.now()
            source_files = files[source_site]
            target_states = self.read_targets(paths[target_site], list(source_files))
            if check_name is not None:
                relative = relative_file_path(check_name)
                checked_source = None if self.peer_waiting else self.read_entry(paths[source_site] / relative)
                target_states[check_name] = self.read_entry(paths[target_site] / relative)
            else:
                checked_source = None
        except WaitCancelled:
            self.refresh_cancelled = True
            self.status.configure(text="조회를 취소했습니다")
            return False
        except OSError as error:
            self.status.configure(text="목록 조회 실패")
            if self.close_requested:
                return False
            messagebox.showerror("폴더 목록을 읽을 수 없습니다",
                                 f"폴더가 열리는지와 읽기 권한을 확인해 주세요.\n\n{error}", parent=self.root)
            return False
        self.target_states = target_states
        self.panel_files = files
        self.loaded_paths = set()
        self.branch_errors = set()
        self.folder_exists = exists
        self.query_times = times
        self.open_paths = restore_open_paths(
            self.open_paths if restore else (),
            lambda key: any(self.folder_key(office, key) for office in files),
            lambda key: self.load_children(key, paths, source_site),
        )
        self.source_files = self.panel_files[source_site].copy()
        if check_name is not None and checked_source is not None:
            self.source_files[check_name] = checked_source
        for office, pane in self.panes.items():
            pane.path.set(self.shown(paths[office]))
        self.render_lists(source_site, selected)
        relative = paths[source_site].relative_to(self.roots[source_site])
        self.write_info(f"목록 조회 · {display_work_path(relative)} · 광주 {len(files['광주'])}개 / 서울 {len(files['서울'])}개")
        if self.peer_waiting:
            other = self.remote.office
            self.write_info(f"{other} 프로그램 연결 대기 중 · {other} 앱이 실행되면 새로고침하세요. 전송은 연결된 뒤에 할 수 있습니다.")
            self.write_info(f"{other} 앱이 켜져 있는데도 대기라면 두 PC의 시간(2분 이내), 같은 FTP 임시 전송 폴더, 같은 공유 키를 확인하세요.")
            self.status.configure(text=f"{other} 연결 대기")
        else:
            self.status.configure(text="")
        return True

    def sort_by(self, column):
        """Both lists sort by the clicked column; a second click reverses it. Nothing is read again."""
        descending = self.sort is not None and self.sort[0] == column and not self.sort[1]
        self.sort = (column, descending)
        self.apply_filters()

    def toggle_filter(self):
        if self.deep is not None and self.deep.get("partial"):
            self.deep = None  # 중간에 멈춘 확인은 필터를 다시 누르면 처음부터 한다
        self.apply_filters()

    def apply_filters(self):
        if self.panel_files and not self.waiting:
            pane = self.panes[self.source_site]
            self.render_lists(self.source_site, pane.chosen())

    def render_lists(self, source_site, selected):
        lookup = {office: {os.path.normcase(name): state for name, state in entries.items()}
                  for office, entries in self.panel_files.items()}
        hide_same = self.hide_same.get()
        only_missing = self.only_missing.get()
        open_keys = {key.casefold() for key in self.open_paths}
        shared = set()   # 원본 쪽에서 "같아서" 숨긴 이름. 받는 쪽 목록에서도 숨긴다.
        for office, pane in sorted(self.panes.items(), key=lambda item: item[0] != source_site):  # 원본을 먼저
            entries = self.panel_files[office]
            is_source = office == source_site
            children = defaultdict(list)
            for key in entries:
                children[parent_key(key)].append(key)
            loaded = {key for site, key in self.loaded_paths if site == office}
            folder_counts = {key: len(children[key]) for key in loaded}
            hidden = set()
            if is_source:
                keep = self.folders_with_matches(source_site, hide_same, only_missing)
                for name, state in entries.items():
                    target = self.target_states[name]
                    if state.directory:
                        # 폴더는 하위에 걸리는 항목이 하나도 없을 때만 숨긴다. 폴더 자체가 대상에 없으면 보여 주고,
                        # 하위를 다 읽지 못한 폴더는 그 안의 폴더까지 숨기지 않는다.
                        if (keep is not None and target is not None and name not in keep
                                and name.split("/")[0] not in self.deep.get("unknown", ())):
                            hidden.add(name)
                    elif (only_missing and target is not None) or (hide_same and nothing_to_receive(state, target)):
                        hidden.add(name)
                # 숨긴 폴더의 아래 줄은 함께 숨긴다. 펼쳐 둔 뒤 상대 파일이 바뀌면 하위 확인 결과와 어긋날 수 있다.
                for name in sorted(entries, key=lambda key: key.count("/")):
                    if parent_key(name) in hidden:
                        hidden.add(name)
                if hide_same:
                    # "없는 것만 보기"까지 켜면 폴더가 숨는 이유가 "같음"만이 아니라서 파일만 짝을 맞춘다.
                    shared = {os.path.normcase(name) for name in hidden
                              if nothing_to_receive(entries[name], self.target_states.get(name))
                              or (entries[name].directory and not only_missing)}
            elif hide_same:
                for name in sorted(entries, key=lambda key: key.count("/")):
                    if os.path.normcase(name) in shared or parent_key(name) in hidden:
                        hidden.add(name)
            comparisons = {}
            for name, state in entries.items():
                if name in hidden:
                    continue
                key = os.path.normcase(name)
                gwangju, seoul = lookup["광주"].get(key), lookup["서울"].get(key)
                if is_source:
                    if office == "광주":
                        seoul = self.target_states[name]
                    else:
                        gwangju = self.target_states[name]
                label = comparison(gwangju, seoul)
                if is_source and state.directory and name in loaded:
                    changed = 0
                    for child in children[name]:
                        child_state = entries[child]
                        target = self.target_states[child]
                        if child_state.regular and (target is None or (
                            target.regular and child_state.modified_ns > target.modified_ns
                        )):
                            changed += 1
                    if changed:
                        label = f"하위에 바뀐 파일 {changed}개"
                    hidden_count = sum(child in hidden for child in children[name])
                    if hidden_count:
                        label += f" · {hidden_count}개 숨김"
                comparisons[name] = label
            pane.update({name: state for name, state in entries.items() if name not in hidden},
                        self.query_times[office], selected if is_source else (),
                        comparisons=comparisons, exists=self.folder_exists[office],
                        opened={name for name in loaded if name.casefold() in open_keys},
                        folder_counts=folder_counts,
                        branch_errors={key for site, key in self.branch_errors if site == office},
                        source=is_source, waiting=self.peer_waiting, sort=self.sort)

    def folders_with_matches(self, source_site, hide_same, only_missing):
        """Folder keys that hold at least one item the active filters would show, or None when no filter is on
        or the content could not be checked (then every folder stays visible)."""
        if not (hide_same or only_missing):
            return None
        if self.sending:
            return None  # 보내기에서는 폴더 안까지 대조하지 않고 폴더는 그대로 보여 준다
        key = (self.relative, source_site)
        cached = self.deep if self.deep is not None and self.deep_key == key else None
        if cached is None or cached.get("known") is None:
            # 대상에 없는 폴더는 어차피 보여 주므로 읽지 않는다.
            folders = [name for name, state in self.panel_files[source_site].items()
                       if state.directory and "/" not in name and self.target_states.get(name) is not None]
            if not folders:
                self.deep, self.deep_key = {"found": {}, "folders": set(), "known": {}, "unknown": set()}, key
            else:
                self.deep_stop.clear()
                task = lambda: self.collect_deep(source_site, folders, cached)
                try:
                    if self.remote is None:
                        self.deep = task()
                    else:
                        self.deep = self.scan_with_stop(task)
                except (OSError, ValueError):
                    self.deep = None
                    self.write_info("하위 폴더 내용을 확인하지 못해 폴더는 모두 그대로 보여 줍니다.")
                    return None
                self.deep_key = key
        known, unknown = self.deep.get("known", {}), self.deep.get("unknown", set())
        if unknown and not self.deep.get("told"):
            self.deep["told"] = True
            self.write_info(f"폴더 {len(unknown)}개는 하위 내용을 끝까지 확인하지 못해 그대로 보여 줍니다. 필터를 다시 켜거나 새로고침하면 다시 확인합니다.")
        keep = set(unknown)
        for relative, (source, target) in known.items():
            if source.directory:
                shown = target is None
            else:
                # 파일 줄과 같은 규칙: 대상에 없으면 보이고, 같은 파일 숨기기만 켜졌다면 다른 파일도 보인다.
                shown = target is None or (hide_same and not only_missing and not nothing_to_receive(source, target))
            if shown:
                parts = relative.split("/")
                keep.update("/".join(parts[:count]) for count in range(1, len(parts)))
        return keep

    def scan_with_stop(self, task, text="하위 항목 확인 중… (확인 중단으로 멈출 수 있습니다)"):
        """A long read (folders below the screen, all assets): the pause button stops it meanwhile."""
        self.scanning = True
        self.show_work_buttons(True)
        self.pause_button.configure(state="normal", text="확인 중단")
        try:
            return self.wait_for_remote(task, text)
        finally:
            self.scanning = False
            if self.running is None:
                self.pause_button.configure(state="disabled", text="일시 정지")
                self.show_work_buttons(False)
            else:
                paused = self.running.control.paused.is_set()
                self.pause_button.configure(state="disabled" if self.running.sends else "normal",
                                            text="이어서 진행" if paused else "일시 정지")

    def collect_deep(self, source_site, folders, cached=None):
        """Items below the top-level folders of the viewed folder, paired with this PC's targets.

        With cached results the other office is not asked again; only this PC's side is compared anew."""
        paths = paired_paths(self.roots, self.relative)
        source_path, target_path = paths[source_site], paths[self.target_site]
        if cached is not None:
            found = cached["found"]
            unknown = cached["unknown"] | (set(folders) - cached["folders"])
            read = cached["folders"] | set(folders)
        elif isinstance(source_path, RemotePath):
            found, unknown = self.remote.tree(self.relative.as_posix(), folders, self.deep_stop)
            read = set(folders)
        else:
            found, unknown, budget, read = {}, set(), [MAX_DEEP_ITEMS], set(folders)

            def walk(folder, prefix):
                entries = list_files(folder)
                if not entries and prefix:
                    found[prefix] = inspect_file(folder)
                for name, state in entries.items():
                    budget[0] -= 1
                    if budget[0] < 0:
                        raise OverflowError
                    if state.directory:
                        walk(folder / name, f"{prefix}/{name}" if prefix else name)
                    else:
                        found[f"{prefix}/{name}" if prefix else name] = state

            for name in folders:
                try:
                    walk(source_path / name, name)
                except (OSError, OverflowError):
                    unknown.add(name)
        known, unpaired = {}, set()
        for number, (relative, state) in enumerate(found.items()):
            if number % 500 == 0:
                self.note_progress(f"{self.target_site} 쪽과 대조 중… {number:,}/{len(found):,}")
            if cached is not None and self.deep_stop.is_set():
                unpaired.add(relative.split("/")[0])
                continue
            try:
                known[relative] = (state, inspect_file(target_path / relative))
            except OSError:
                known[relative] = (state, state)  # 대상을 읽지 못하면 있는 것으로 보고 숨긴다
        return {"found": found, "folders": read, "known": known, "unknown": unknown | unpaired,
                "partial": self.deep_stop.is_set()}

    def select_visible(self):
        tree = self.panes[self.source_site].tree
        tree.selection_set(*visible_tree_keys(tree))

    def select_visible_shortcut(self, office):
        if office == self.source_site and self.job is None:
            self.select_visible()
            return "break"
        return None

    def set_failed_items(self, items, policy=None):
        self.failed_items = items
        self.failed_policy = policy
        self.failed_button.configure(state="normal" if self.retryable_count() else "disabled")

    # -- 남은 항목 (CTL-06): 받지 못한 항목을 이 PC에 저장해 두고 나중에 그것들만 다시 받는다 ----------------
    def retryable_count(self):
        return len(self.pending_items) if self.pending_store is not None else len(self.failed_items)

    def open_pending(self, log_path):
        """Open the saved list of items that could not be received. If it cannot be read, say so and go on with
        a list that lives only as long as this window (the old behavior)."""
        try:
            self.pending_store = PendingStore(Path(log_path).parent / PENDING_FILE, self.pending_scope())
            self.pending_items = self.pending_store.items()
        except (OSError, sqlite3.Error) as error:
            self.pending_store, self.pending_items = None, ()
            logging.error("남은 항목 기록 열기 실패 %s", type(error).__name__)
            self.write_info("남은 항목 기록을 읽지 못했습니다. 이번 실행에서는 프로그램을 닫으면 사라지는 목록으로 진행합니다.")
            self.root.after(300, lambda: messagebox.showwarning(
                "남은 항목", "남은 항목 기록을 읽지 못했습니다.\n이번 실행에서는 프로그램을 닫으면 사라지는 목록으로 진행합니다. "
                "업무 파일에는 영향이 없습니다.", parent=self.root))
        self.sync_failed_items()

    def pending_scope(self):
        return "local" if self.remote is None else scope_id(self.remote.settings)

    def pending_mode(self):
        """The tab, with the direction for sends, as the saved list of unfinished items keeps it."""
        return f"{self.mode}:send" if self.sending else self.mode

    def current_group(self):
        """(screen, folder) of what the window shows, or None when no list of items is open (a sequence screen
        that is not showing the items of an episode yet)."""
        if self.mode == "normal":
            return self.pending_mode(), ("" if self.relative == Path() else self.relative.as_posix())
        if self.seq is not None and self.seq.step == "items" and self.seq.episode:
            return self.pending_mode(), self.seq.base().as_posix()
        return None

    def sync_failed_items(self):
        """What a retry can start right now is what the list holds for the folder (or episode) on screen. The count on
        the button and the chip in the results panel are all of the list."""
        if self.pending_store is None:
            return
        group = self.current_group()
        items = [item for item in self.pending_items if item.group == group]
        self.failed_items = tuple(Path(item.path) for item in items)
        self.failed_policy = (items[0].policy or None) if items else None
        count = len(self.pending_items)
        again = "남은 항목 다시 보내기" if self.sending else "남은 항목 다시 가져오기"
        self.failed_button.configure(text=f"{again} ({count})" if count else again,
                                     state="normal" if count and not self.busy and self.job is None else "disabled")
        self.feedback.set_pending(self.pending_items)

    def remember_results(self, results, policy=None, base=None, mode=None, sites=None):
        """Put what a transfer could not receive on the saved list and take off what it did receive.

        `results` are (Path relative to the folder, TransferResult). `base` is the sequence base of a sequence import;
        None for a normal transfer, whose folder is the one on screen."""
        held = tuple((path, result) for path, result in results if isinstance(path, Path) and result.status in ("실패", "보류"))
        if self.pending_store is None:
            self.set_failed_items(tuple(path for path, _ in held), policy)
            return
        if base is None:
            base = "" if self.relative == Path() else self.relative.as_posix()
        resolved = [path.as_posix() for path, result in results if isinstance(path, Path) and (
            result.status == "성공" or (result.status == "건너뜀" and result.reason in SAME_FILE_REASONS))]
        try:
            self.pending_items = self.pending_store.update(
                (mode or self.pending_mode(), base), policy or "", *(sites or (self.source_site, self.target_site)),
                [(path.as_posix(), result.status, result.reason) for path, result in held], resolved)
        except (OSError, sqlite3.Error) as error:
            self.pending_store = None
            logging.error("남은 항목 기록 실패 %s", type(error).__name__)
            self.write_info("남은 항목을 저장하지 못했습니다. 이번 실행에서는 프로그램을 닫으면 사라지는 목록으로 진행합니다.")
            self.set_failed_items(tuple(path for path, _ in held), policy)
            return
        self.sync_failed_items()

    def delete_pending(self, items):
        """Take items off the saved list after the user confirms. Only the list changes: no business file, no file on the
        NAS and no transfer log line is deleted."""
        if self.pending_store is None or not items:
            return
        examples = "\n".join(item.full_path for item in items[:3]) + (f"\n외 {len(items) - 3:,}개" if len(items) > 3 else "")
        confirmed = messagebox.Popup(
            self.root, "남은 항목에서 삭제",
            f"선택한 {len(items):,}개를 남은 항목에서 삭제할까요?\n\n{examples}\n\n"
            "지우는 것은 이 목록뿐입니다. 업무 파일, NAS의 파일, 전송 기록(로그)은 그대로 남습니다. "
            "삭제한 항목은 '남은 항목 다시 받기'에 더는 나오지 않습니다.",
            ((True, "삭제"), (False, "취소")), closed=False).result
        if not confirmed:
            return
        try:
            self.pending_items = self.pending_store.remove([item.key for item in items])
        except (OSError, sqlite3.Error) as error:
            logging.error("남은 항목 삭제 실패 %s", type(error).__name__)
            messagebox.showerror("남은 항목", "남은 항목을 삭제하지 못했습니다. 업무 파일에는 영향이 없습니다.", parent=self.root)
            return
        self.write_info(f"남은 항목 {len(items):,}개를 목록에서 삭제했습니다. 파일과 로그는 그대로입니다.")
        self.sync_failed_items()

    def retry_failed(self):
        """Receive the items on the saved list again, one folder (or episode) at a time: the one picked in the list,
        else the one on screen, else the most recent. The window goes to that folder first."""
        if self.pending_store is None:
            self.retry_current()
            return
        if not self.pending_items or self.job is not None or self.busy or self.waiting:
            return
        picked = self.feedback.picked_pending()
        group = (picked[0].group if picked else self.current_group()
                 if any(item.group == self.current_group() for item in self.pending_items) else self.pending_items[0].group)
        items = [item for item in (picked or self.pending_items) if item.group == group]
        mode, base = group
        mode, _, way = mode.partition(":")
        sending = way == "send"
        if sending and self.hub is None:
            self.hint("보내기 항목은 상대에 연결한 실행에서 다시 보낼 수 있습니다.")
            return
        if mode != self.mode:
            if self.drive_site is None and mode != "normal":
                self.hint("시퀀스·영상·어셋·애니데이터 항목은 작업 드라이브가 설정된 연결에서 다시 받을 수 있습니다.")
                return
            self.mode_var.set(mode)
            self.change_mode()
            if self.mode != mode:
                return
        if sending != self.sending:
            self.switch_way(sending)
            if sending != self.sending:
                return
        first = items[0]
        if mode == "normal":
            relative = Path(base)
            local = self.local_site if self.remote is not None else first.target_site
            if (relative, first.source_site, local) != (self.relative, self.source_site, self.local_site):
                if not self.set_view(relative, first.source_site, local):
                    return
            if not self.path_is_applied():
                return
            paths = tuple(Path(item.path) for item in items)
            policy = first.policy or None
            if sending:
                self.start_send_normal([path.as_posix() for path in paths], rule=policy)
            elif policy is None and len(paths) == 1:
                self.start(file_key(paths[0]))
            else:
                self.start_batch(paths, policy=policy)
            return
        folder = PurePosixPath(base)
        paths = [PurePosixPath(item.path) for item in items]
        names = list(dict.fromkeys(path.parts[0] for path in paths))
        if sending:
            self.start_send("drive", folder, names, {str(folder / path) for path in paths}, rule=first.policy or None)
        else:
            self.start_sequence_job(names, folder, {str(folder / path) for path in paths})

    def retry_current(self):
        """The list that lives only in this window (used when the saved list cannot be kept)."""
        if not self.failed_items or self.job is not None:
            return
        if self.mode != "normal":
            if self.seq_retry is None or self.busy or self.waiting:
                return
            base, target_root = self.seq_retry
            paths = [PurePosixPath(*path.parts) for path in self.failed_items]
            names = list(dict.fromkeys(path.parts[0] for path in paths))
            only = {str(base / path) for path in paths}
            if base.parts[1:3] == ("editorial", "mov"):
                names = list(dict.fromkeys(path.parts[0] for path in paths))
            self.start_sequence_job(names, base, only)
            return
        if not self.path_is_applied():
            return
        if self.failed_policy is None:
            self.start(file_key(self.failed_items[0]))
        else:
            self.start_batch(self.failed_items, policy=self.failed_policy)

    def path_is_applied(self):
        if self.path.get() == str(self.roots[self.local_site] / self.relative):
            return True
        self.hint("입력한 폴더를 열려면 Enter 또는 목록 새로고침을 누르세요.")
        return False

    def start(self, name=None):
        if self.waiting or self.busy:
            self.trace("시작 안 함 · 조회 또는 작업 중")
            self.refuse("새 전송을 시작")
            return
        if not self.path_is_applied():
            self.trace("시작 안 함 · 입력한 경로가 아직 적용되지 않음")
            return
        names = (name,) if isinstance(name, str) else name or self.panes[self.source_site].chosen()
        names = unique_selection(names)
        if not names:
            self.trace("시작 안 함 · 원본 목록에 선택 항목 없음")
            self.hint(f"{self.source_site} 원본 목록에서 파일이나 폴더를 먼저 선택하세요.")
            return
        if self.sending:
            self.start_send_normal(names)
            return
        if len(names) > 1 or isinstance(name, tuple) or (
            (state := self.source_files.get(names[0])) is not None and state.directory
        ):
            self.start_batch(names)
            return
        name = names[0]
        self.trace("파일 1개 확인 시작")
        previous_source = self.source_files.get(name)
        previous_target = self.target_states.get(name)
        if not self.refresh(name, check_name=name):
            if self.refresh_cancelled:
                return
            self.record(name, TransferResult("실패", "양쪽 목록을 다시 조회할 수 없습니다."))
            return
        if self.peer_waiting:
            self.record(name, TransferResult("보류", f"{self.source_site} 프로그램이 아직 연결되지 않았습니다."))
            return
        relative = relative_file_path(name)
        if not self.require_matching_target(name, relative.parent):
            return
        source = self.source_files.get(name)
        target = self.target_states[name]
        changes = []
        for label, before, after in (
            (f"{self.source_site} 원본", previous_source, source),
            (f"{self.target_site} 대상", previous_target, target),
        ):
            if before != after:
                changes.append(f"{label} 변경됨\n이전  {describe(before)}\n현재  {describe(after)}")
        change_details = "\n\n".join(changes)
        if source is None or not source.regular:
            reason = f"{self.source_site} 원본이 사라졌거나 일반 파일이 아니어서 전송할 수 없습니다."
            details = f"{reason}\n\n{change_details}" if changes else reason
            self.record(name, TransferResult("보류", details))
            messagebox.showwarning("가져올 수 없습니다", details, parent=self.root)
            return
        if changes and target is not None and not self.ask("파일 변경 확인", lambda: messagebox.askyesno(
            "파일 변경 확인", f"{name}\n\n{change_details}\n\n현재 확인한 파일로 계속할까요?",
            default="no", parent=self.root,
        )):
            self.record(name, TransferResult("보류", f"변경된 파일을 전송하지 않았습니다.\n{change_details}"))
            return
        if target is not None:
            if not target.regular:
                result = TransferResult("실패", f"{self.target_site}에 같은 이름으로 저장할 수 없는 항목이 있습니다.")
                self.record(name, result)
                messagebox.showerror("가져올 수 없습니다", result.reason, parent=self.root)
                return
            choice = self.ask("덮어쓰기", lambda: OverwriteDialog(
                self.root, name, source, target, self.source_site, self.target_site).result)
            if choice != "overwrite":
                result = (TransferResult("건너뜀", f"같은 이름의 {self.target_site} 파일을 유지했습니다.")
                          if choice == "skip" else TransferResult("보류", "가져오기를 취소했습니다."))
                self.record(name, result)
                return
        else:
            # 새 파일도 여러 개를 고를 때처럼 확인받는다. 바뀐 것이 있으면 같은 창에서 알린다.
            message = self.selection_lines((name,)) + (f"\n\n{change_details}" if changes else "")
            if not self.ask("가져오기 확인", lambda: BatchConfirmDialog(
                    self.root, message, {"신규": 1}, queued=len(self.tasks())).result):
                self.record(name, TransferResult("보류", "가져오기를 취소했습니다."))
                return

        self.trace("파일 1개 복사 시작")
        try:
            context = self.run_context()
        except OSError as error:
            self.record(name, TransferResult("실패", str(error)))
            return
        task = Task(
            "get", self.source_site, self.target_site, where=self.where_text(), unit="파일", number=1, size=source.size,
            rule_label="파일 1개 확인함", fn=self.copy_one, args=(relative, source, target, context), single=name,
            mode=self.pending_mode(), base=self.base_text(), target_root=context[2], site=context[0],
            keys={self.task_key(context[2], relative)}, names=(name,))
        self.enqueue(task)

    def copy_one(self, relative, source, target, context=None):
        """Copy one file the user has just confirmed. Returns its TransferResult."""
        site, source_root, target_root = context or self.context_now()
        control = self.running.control if self.running is not None else self.control
        if site is None:
            return copy_file(source_root / relative, target_root / relative, source, target,
                             progress=self.report_progress)
        # 덮어쓰기는 방금 사용자가 확인했다. 이전 전송 기록이 없는 기존 파일도 이 확인으로 처리한다.
        base = source_root.relative_to(site.root).as_posix()
        plan = site.plan(target_root, [relative.as_posix()], "all", base)
        # 확인한 뒤(대기열에서 기다리는 동안) 어느 쪽이든 바뀌었으면 받지 않는다.
        for item in plan:
            if item.result is None and (item.source != source or item.target != target):
                return TransferResult("보류", "확인한 뒤에 파일이 바뀌어 받지 않았습니다. 다시 확인해 가져오세요.")
        results = site.execute(target_root, plan, progress=self.report_progress,
                               allow_unknown=target is not None, control=control)
        return results[0][1]

    # -- 보내기 --------------------------------------------------------------
    def start_send_normal(self, names, rule=None):
        if self.waiting or self.busy:
            return
        names = [str(PurePosixPath(*relative_file_path(str(name)).parts)) for name in unique_selection(names)]
        if not self.refresh(names):
            if self.refresh_cancelled:
                return
            self.record("보내기", TransferResult("실패", "양쪽 목록을 다시 조회할 수 없습니다."))
            return
        if self.peer_waiting:
            self.record("보내기", TransferResult("보류", f"{self.target_site} 프로그램이 아직 연결되지 않았습니다."))
            return
        self.start_send(None, PurePosixPath(*self.relative.parts), names, None, rule=rule)

    def start_send(self, area, base, names, only, rule=None):
        """Compare both sides for what was chosen; nothing is written anywhere until the user approves."""
        if self.job is not None or self.busy or self.waiting:
            return
        rule = rule or tuple(push.PUSH_RULES)[max(0, self.policy.current())]
        site = self.drive_site if area == "drive" else self.remote
        if area == "drive":
            self.source = site.local_root.joinpath(*base.parts)
            self.target = site.root.joinpath(*base.parts)
            self.source_site, self.target_site = site.my_office, site.office
        self.send_area = area
        self.send_names = tuple(names)
        self.trace(f"보내기 분석 시작 · 선택 {len(names)}개")
        self.set_busy(True)
        self.begin_progress()
        self.status.configure(text="보낼 대상 확인 중…")
        self.wait_text = ""
        self.begin_activity()
        self.work_started("분석")
        control = self.control

        def progress(count):
            self.note_progress(f"보낼 대상 확인 중… {count:,}개")
            if not control.checkpoint():
                raise Stopped(STOPPED_REASON)

        self.job = self.executor.submit(push.plan_send, site.local_root, area, site.exchange, base.as_posix(),
                                        names, rule, only, progress)
        self.root.after(100, self.confirm_send, base.as_posix(), rule)

    def confirm_send(self, base, rule):
        if not self.job.done() or self.asking or self.control.paused.is_set() or self.dialog_open():
            if self.wait_text:
                self.status.configure(text=self.wait_text)
            self.root.after(100, self.confirm_send, base, rule)
            return
        try:
            if self.control.stopped.is_set():
                raise Stopped(STOPPED_REASON)
            plan = self.job.result()
        except Stopped:
            self.record("보내기", TransferResult("보류", "분석을 중단해 보내지 않았습니다."))
            self.end_send()
            return
        except (OSError, ValueError) as error:
            self.record("보내기", TransferResult("실패", str(error)))
            self.end_send()
            messagebox.showerror("보낼 대상 조회 실패", str(error), parent=self.root)
            return
        self.job = None
        self.pausable = False
        pending = [item for item in plan if item.result is None]
        if not pending:
            results = [(item.relative, item.result) for item in plan]
            self.write_log(results)
            self.record_results(results)
            self.end_send()
            self.hint(f"{self.remote.office}에 보낼 새 파일이나 덮어쓸 파일이 없습니다. 아래 전송 결과에서 이유를 확인하세요.", 12)
            return
        overwritten = [item for item in pending if item.target is not None]
        if not self.ask("보내기 확인", lambda: SendConfirmDialog(
                self.root, self.local_site, self.remote.office, self.shown(self.target), overwritten,
                len(pending) - len(overwritten), len(plan) - len(pending), queued=len(self.tasks())).result):
            self.record("보내기", TransferResult("보류", "보내기를 취소했습니다."))
            self.end_send()
            return
        self.trace(f"보내기 실행 · {len(pending)}개 · 덮어쓰기 {len(overwritten)}개")
        area = self.send_area
        runner = self.runner_remote or self.remote
        other = self.remote.office

        def run(task, plan=plan):
            def progress(done, total, current, state):
                if state == "running":
                    self.report_progress(done, total)
                    self.run_text = f"{other}가 받는 중 · {done:,}/{total:,}" + (f" · {current}" if current else "")
                else:
                    self.run_text = f"{other}의 답을 기다리는 중…"

            return push.send(self.hub, runner, area, base, rule, list(task.plan), task.control, self.log_updates.put,
                             progress)

        seq = self.seq if area == "drive" else None
        unit = "항목" if seq is None else seq.word()
        names = self.send_names
        task = Task(
            "send", self.local_site, other, where=base.replace("/", "\\") if base != "." else "작업 폴더", unit=unit,
            number=len(names), size=sum(item.source.size for item in pending if item.source.regular),
            rule_label=push.PUSH_RULES[rule], fn=run, plan=plan, policy=rule, mode=self.pending_mode(),
            base=base if base != "." else "", target_root=self.target, keys=self.task_keys(self.target, plan),
            names=names)
        self.end_send()
        self.enqueue(task)

    def end_send(self):
        """Unlock the window; a send from a sync tab leaves the normal tab's folders as they were."""
        self.job = None
        area, self.send_area = self.send_area, None
        self.set_busy(False)
        if area == "drive":
            self.root.after_idle(self.restore_direction)

    def restore_direction(self):
        if self.mode != "normal" and self.job is None:
            self.source_site, self.target_site = self.remote.office, self.local_site
            paths = paired_paths(self.roots, self.relative)
            self.source, self.target = paths[self.source_site], paths[self.target_site]

    def notice(self, show, title, message):
        """A window that only tells something. While it is up the other office may still send to this PC."""
        self.noticing = True
        try:
            show(title, message, parent=self.root)
        finally:
            self.noticing = False

    # -- 상대가 보낸 것 받기 -------------------------------------------------
    def ask_receive_permission(self):
        """Once at every start: may the other office put files on this PC?"""
        other = self.remote.office
        allowed = messagebox.askyesno(
            "파일 받기 허용",
            f"{other}에서 이 PC로 파일을 보낼 수 있게 할까요?\n\n"
            f"허용하면 {push.subject(other)} 보낸 파일이 묻지 않고 작업 폴더에 들어옵니다. "
            "원본이 더 최신인 파일은 이 PC의 파일을 덮어쓰며, 이전 파일은 남지 않습니다.",
            default="no", parent=self.root)
        self.allow.set(bool(allowed))
        self.change_allow()

    def change_allow(self):
        self.hub.allow = bool(self.allow.get())
        self.write_info(f"{push.subject(self.remote.office)} 보내는 파일 받기 · {'허용' if self.hub.allow else '허용 안 함'}")

    def watch_offers(self):
        try:
            offer = self.hub.pending_offer()
            if offer is not None:
                working = self.job is not None or self.running is not None or bool(self.queue)
                if not working and self.waiting and time.monotonic() - offer.offered < 60:
                    pass  # 목록을 읽는 중이다. 끝나면 받는다
                elif working or self.busy or (self.dialog_open() and not self.noticing):
                    self.hub.refuse(offer, "busy")
                    self.write_info(f"{self.remote.office}의 보내기를 사용 중이라 받지 않았습니다.")
                else:
                    self.begin_receive(offer)
        finally:
            self.root.after(500, self.watch_offers)

    def begin_receive(self, offer):
        sender = self.remote.office
        site = self.runner_site(self.drive_site if offer.area == "drive" else self.remote)
        runner = self.runner_remote or self.remote

        def run(task):
            return push.receive(self.hub, offer, runner, site, task.control, self.report_progress,
                                self.log_updates.put, self.file_updates.append)

        task = Task("receive", sender, self.local_site, where=offer.base if offer.base != "." else "작업 폴더",
                    unit="파일", number=offer.count, size=0, rule_label=f"{push.subject(sender)} 보냄", fn=run,
                    site=site if site is not None else runner,
                    target_root=(site or runner).local_root, offer=offer)
        if not self.hub.start(offer, task.control):
            return
        if offer.stop_wanted.is_set():
            task.control.stopped.set()
        self.start_task(task)

    def require_matching_target(self, name, parent=Path()):
        if self.sending:
            return True  # 상대에 없는 폴더는 받는 쪽이 만든다
        try:
            require_local_folder(self.target / parent)
            return True
        except OSError:
            pass
        reason = (f"{self.target_site}에 같은 상위 폴더가 없습니다. "
                  "양쪽에 있는 상위 폴더에서 필요한 폴더 전체를 선택하세요.")
        self.record(name, TransferResult("보류", reason))
        messagebox.showwarning("같은 경로 없음", reason, parent=self.root)
        return False

    def start_batch(self, names, *, policy=None):
        if self.waiting or self.busy:
            self.trace("시작 안 함 · 조회 또는 작업 중")
            self.refuse("새 전송을 시작")
            return
        names = unique_selection(names)
        if not names:
            self.trace("시작 안 함 · 선택 항목 없음")
            return
        self.trace(f"폴더·여러 항목 확인 시작 · 선택 {len(names)}개")
        previous = [(self.source_files.get(name), self.target_states.get(name)) for name in names]
        if not self.refresh(names):
            if self.refresh_cancelled:
                return
            self.record("일괄 전송", TransferResult("실패", "양쪽 목록을 다시 조회할 수 없습니다."))
            return
        if self.peer_waiting:
            self.record("일괄 전송", TransferResult("보류", f"{self.source_site} 프로그램이 아직 연결되지 않았습니다."))
            return
        if not self.require_matching_target("일괄 전송"):
            return
        changed = [
            name for name, before in zip(names, previous)
            if before != (self.source_files.get(name), self.target_states.get(name))
        ]
        if policy is None:
            policy = tuple(POLICIES)[self.policy.current()]
        self.set_busy(True)
        self.begin_progress()
        self.status.configure(text="가져올 대상 확인 중…")
        self.wait_text = ""
        self.begin_activity()
        self.work_started("분석")
        self.job = self.executor.submit(self.make_plan, names, "all")  # 모두 담은 뒤 사용자가 고른 규칙을 적용한다
        self.root.after(100, self.confirm_batch, names, policy, changed)

    def checked_target(self):
        """The receiving folder of a normal transfer must be the folder the window is showing. Anything else is
        a programming error, and nothing may be planned or written."""
        if self.target != paired_paths(self.roots, self.relative)[self.target_site]:
            raise OSError("받는 경로가 화면의 폴더와 달라 전송을 중단했습니다. 프로그램을 다시 실행해 주세요.")
        return self.target

    def make_plan(self, names, policy):
        if self.seq_job is not None:
            site, base, target_root, only = self.seq_job
            return site.plan(target_root, names, policy, base, only, control=self.control)
        if self.remote is None:
            return plan_batch(self.source, self.checked_target(), names, policy)
        return self.remote.plan(self.checked_target(), names, policy, self.relative.as_posix(), control=self.control)

    def run_plan(self, plan, allow_unknown=False, context=None, **callbacks):
        """Copy an approved plan. `context` is (site or None, source folder, target folder) as they were when the
        user approved it."""
        callbacks.setdefault("control", self.control)
        site, source, target = context or self.context_now()
        if site is None:
            return execute_batch(source, target, plan, **callbacks)
        return site.execute(target, plan, allow_unknown=allow_unknown, **callbacks)

    def context_now(self):
        if self.seq_job is not None:
            return self.seq_job[0], self.source, self.seq_job[2]
        if self.remote is None:
            return None, self.source, self.checked_target()
        return self.remote, self.source, self.checked_target()

    def run_context(self):
        """The context for the queue: the same folders, read through the connection that only runs transfers."""
        site, source, target = self.context_now()
        return self.runner_site(site), source, target

    def runner_site(self, site):
        if site is None:
            return None
        runner = self.runner_drive if site.area == "drive" else self.runner_remote
        if runner is None:
            return site
        runner.scope, runner.root_text = site.scope, site.root_text
        return runner

    def confirm_batch(self, names, policy, changed):
        if not self.job.done():
            if self.wait_text:
                self.status.configure(text=self.wait_text)
            self.root.after(100, self.confirm_batch, names, policy, changed)
            return
        if self.asking or self.control.paused.is_set() or self.dialog_open():
            # 일시 정지 중이거나 정지 여부를 묻는 중이면 다음 확인 창을 띄우지 않고 기다린다.
            if not self.plan_held:
                self.plan_held = True
                self.trace(f"분석 끝, 확인 창 대기 · 정지 질문 {self.asking} · 일시 정지 {self.control.paused.is_set()} · "
                           f"다른 창 {self.dialog_open()}")
            self.root.after(200, self.confirm_batch, names, policy, changed)
            return
        try:
            if self.control.stopped.is_set():
                raise Stopped(STOPPED_REASON)
            plan = self.job.result()
        except Stopped:
            self.job = None
            self.record("일괄 전송", TransferResult("보류", "확인을 중단해 가져오지 않았습니다."))
            self.set_busy(False)
            return
        except (OSError, ValueError) as error:
            self.job = None
            self.set_busy(False)
            self.record("일괄 전송", TransferResult("실패", str(error)))
            messagebox.showerror("가져올 대상 조회 실패", f"{error}\n\n선택한 폴더의 {HINT}", parent=self.root)
            return
        self.job = None
        self.plan_held = False
        self.trace(f"분석 완료 · 항목 {len(plan)}개")
        self.pausable = False  # 확인 창이 떠 있는 동안은 멈출 작업이 없다
        self.busy_warned = {item.relative for item in plan
                            if item.result is not None and item.result.reason == BUSY_REASON}
        if self.busy_warned:
            self.warn_busy(self.busy_warned)
        approved_overwrite = False
        changes = ""
        if changed:
            changes = "\n목록 조회 후 상태가 바뀐 선택 항목  " + ", ".join(changed[:5])
            if len(changed) > 5:
                changes += f" 외 {len(changed) - 5}개"
        # 같은 이름의 파일이 있으면 그 규칙을 고르는 창이 곧 승인이다. 없으면 가져오기 확인 창 하나다.
        existing = [item for item in plan if item.result is None and item.source is not None
                    and item.target is not None and item.source.regular and item.target.regular]
        if existing:
            others = Counter(item.result.status for item in plan if item.result is not None)
            chosen = self.ask("같은 이름 규칙 선택", lambda: OverwriteChoiceDialog(
                self.root, len(existing), sum(same_file_metadata(i.source, i.target) for i in existing),
                [str(item.relative) for item in existing], self.source_site, self.target_site,
                previews=lambda older, same: rule_previews(plan, existing, older, same),
                newer_count=sum(map(newer_than_source, existing)),
                summary=f"{self.selection_lines(names)}{changes}", others=tuple(others.items()),
                queued=len(self.tasks())).result)
            if chosen is None:
                self.set_busy(False)
                self.record("일괄 전송", TransferResult("보류", "같은 이름의 파일 처리 방법을 고르지 않아 전송하지 않았습니다."))
                return
            policy, older, same = chosen
            # 같은 이름 파일을 보고 직접 고른 덮어쓰기 규칙이 승인이다. 전송 기록이 없는 대상도 그 규칙대로 받는다.
            approved_overwrite = policy != "new"
            plan = self.apply_choice(plan, existing, policy, older, same)
        else:
            plan = apply_policy(plan, policy)
            counts = Counter(
                item.result.status if item.result else "신규" if item.target is None else "덮어쓰기"
                for item in plan
            )
            if any(item.result is None for item in plan) and not self.ask("가져오기 확인", lambda: BatchConfirmDialog(
                self.root,
                f"{self.selection_lines(names)}\n\n선택한 규칙  {POLICIES[policy]}\n{changes}",
                counts, queued=len(self.tasks()),
            ).result):
                self.set_busy(False)
                self.record("일괄 전송", TransferResult("보류", "가져오기를 취소했습니다."))
                return
        self.trace(f"전송 실행 · 받을 항목 {sum(item.result is None for item in plan)}개 · "
                   f"제외 {sum(item.result is not None for item in plan)}개")
        try:
            context = self.run_context()
        except OSError as error:
            self.set_busy(False)
            self.record("가져오기", TransferResult("실패", str(error)))
            return
        seq_job = self.seq_job
        where = self.where_text(seq_job)
        unit = self.seq.word() if seq_job is not None and self.seq is not None else "항목"
        if seq_job is not None and self.seq is not None and self.seq.single_files:
            unit = "파일"
        task = Task(
            "get", self.source_site, self.target_site, where=where, unit=unit,
            number=len(self.seq.single_files) if unit == "파일" else len(names),
            size=sum(item.source.size for item in plan if item.result is None and item.source.regular),
            rule_label=POLICIES[policy], fn=self.run_plan, args=(plan, approved_overwrite, context),
            plan=plan, policy=policy, mode=self.pending_mode(),
            base=seq_job[1] if seq_job is not None else self.base_text(), target_root=context[2], site=context[0],
            names=names, warned=self.busy_warned, keys=self.task_keys(context[2], plan),
            seq_retry=(PurePosixPath(seq_job[1]), seq_job[2]) if seq_job is not None else None)
        self.set_busy(False)
        self.enqueue(task)

    def base_text(self):
        return "" if self.relative == Path() else self.relative.as_posix()

    def where_text(self, seq_job=None):
        """Short name of the folder a task works in, for the queue and the log."""
        if seq_job is not None:
            return seq_job[1].replace("/", "\\")
        return self.base_text().replace("/", "\\") or "작업 폴더"

    def selection_lines(self, names):
        """Where from and where to, down to what was chosen: one item is part of both paths, several are listed."""
        source, target = self.shown(self.source), self.shown(self.target)
        listed = ""
        if len(names) == 1:
            source, target = (str(PureWindowsPath(path, str(names[0]))) for path in (source, target))
        else:
            shown = ", ".join(str(name) for name in list(names)[:5])
            listed = f"\n선택 {len(names):,}개  {shown}" + (f" 외 {len(names) - 5:,}개" if len(names) > 5 else "")
        lines = f"{self.source_site} 원본  {source}\n{self.target_site} 대상  {target}{listed}"
        if self.seq_job is not None and self.seq is not None:
            files = self.seq.single_files
            if files:
                shown = ", ".join(PurePosixPath(name).name for name in files[:5])
                lines += f"\n고른 파일 {len(files):,}개만  {shown}" + (f" 외 {len(files) - 5:,}개" if len(files) > 5 else "")
            if self.seq.deep:
                label = "가져올 범위"
                lines += f"\n{label}  {self.seq.chosen_range()}"
        return lines

    def apply_choice(self, plan, existing, policy, older, same):
        """Mark the same-name files the answer in the rule window keeps. Items held for other reasons stay held."""
        names = {item.relative for item in existing}
        marked = []
        for item in plan:
            if item.relative in names and item.result is None and not replaces(policy, item, older, same):
                if same_file_metadata(item.source, item.target):
                    reason = "수정 시각과 크기가 같아 대상 파일을 유지했습니다."
                elif policy == "all" or (policy == "newer" and newer_than_source(item)):
                    reason = f"{self.target_site} 파일이 더 최신이라 그대로 두었습니다."
                else:
                    reason = SKIP_REASONS[policy]
                item = replace(item, result=TransferResult("건너뜀", reason))
            marked.append(item)
        return marked

    # -- 대기열 ---------------------------------------------------------------
    def tasks(self):
        return ([self.running] if self.running is not None else []) + list(self.queue)

    def enqueue(self, task):
        """Start an approved task, or put it behind the one that runs. The same file is not queued twice."""
        waiting = frozenset().union(*(other.keys for other in self.tasks()))
        overlap = task.keys & waiting
        if overlap:
            if overlap == task.keys:
                self.hint("고른 파일이 이미 대기열에 있어 넣지 않았습니다.")
                return False
            self.write_info(f"이미 대기열에 있는 파일 {len(overlap):,}개는 빼고 넣었습니다.")
            self.drop_overlap(task, overlap)
        if self.running is None:
            self.start_task(task)
        else:
            self.queue.append(task)
            self.write_info(f"대기열에 추가 · {task.title}")
            self.show_tasks()
            self.open_queue()   # 어디에 들어갔는지 바로 보이게 펼친다
        return True

    def drop_overlap(self, task, overlap):
        skipped = TransferResult("건너뜀", "대기열에 이미 있는 파일이라 이 작업에서는 뺐습니다.")
        index = [number for number, item in enumerate(task.plan) if item.result is None]
        plan = list(task.plan)
        for number in index:
            if self.task_key(task.target_root, plan[number].relative) in overlap:
                plan[number] = replace(plan[number], result=skipped)
        task.plan = tuple(plan)
        task.args = tuple(plan if isinstance(value, list) else value for value in task.args)
        task.keys = task.keys - overlap

    @staticmethod
    def task_key(root, relative):
        return os.path.normcase(f"{root}/{PurePosixPath(*Path(relative).parts).as_posix()}")

    def task_keys(self, root, plan):
        return {self.task_key(root, item.relative) for item in plan if item.result is None}

    def open_queue(self):
        if not self.dock_open:
            self.toggle_dock()
        self.feedback.show_queue()
        self.root.update_idletasks()
        self.place_sash(QUEUE_HEIGHT)   # 대기열은 몇 줄이면 된다. 목록을 가리지 않게 낮게 편다

    def widen_queue(self, queued):
        """The queue's lines are long: while it is shown it takes the log's half too."""
        if queued:
            self.log_panel.grid_remove()
            self.results_panel.grid_configure(columnspan=2, padx=0)
        else:
            self.results_panel.grid_configure(columnspan=1, padx=(0, theme.space_3))
            self.log_panel.grid()

    def show_tasks(self):
        rows = []
        for number, task in enumerate(self.tasks()):
            now = number == 0 and task is self.running
            state = f"{'보내는' if task.sends else '가져오는'} 중" if now else "대기"
            text = (f"{task.arrow} {task.source_site} → {task.target_site} · {task.label} · {task.what} · "
                    f"{display_size(task.size)} · {task.rule_label}")
            rows.append((task.key, "지금" if now else str(number if self.running is not None else number + 1), text,
                         state, task.sends))
        self.feedback.set_queue(rows)
        self.set_patience(self.running is not None)

    def set_patience(self, running):
        for site in (self.remote, self.drive_site):
            if site is not None:
                site.patient = running

    def cancel_tasks(self, keys):
        """Take waiting tasks out of the queue. Nothing of them has been written."""
        for task in [task for task in self.queue if task.key in keys]:
            self.queue.remove(task)
            self.write_info(f"대기 작업 취소 · {task.title}")
        self.show_tasks()
        self.update_selection_label()

    def start_task(self, task):
        self.running = task
        self.pushing, self.push_site = task.sends, task.site if task.kind == "receive" else None
        self.pausable, self.phase = not task.sends, "전송"
        self.progress_updates.clear()
        self.file_updates.clear()
        self.batch_entries.clear()
        self.show_progress(0)
        self.run_text = ""
        self.end_activity()
        self.begin_activity()  # 첫 진행률이 올 때까지(묶음을 만들어 받는 동안) 움직임을 보여 준다
        self.feedback.start_job(task.title)
        self.write_info(f"▶ 전송 시작 · {task.title} · {self.shown_target(task)}", grouped=True)
        self.status.configure(text="복사 중…")
        self.show_work_buttons(True)
        self.pause_button.configure(state="disabled" if task.sends else "normal", text="일시 정지")
        self.stop_button.configure(state="normal")
        runner = self.runner or self.executor
        if task.kind == "get" and task.single is None:
            task.future = runner.submit(task.fn, *task.args, progress=self.report_progress,
                                        on_result=self.log_updates.put, on_start=self.file_updates.append,
                                        control=task.control)
        elif task.kind == "get":
            task.future = runner.submit(task.fn, *task.args)
        else:
            task.future = runner.submit(task.fn, task)
        self.show_tasks()
        self.update_selection_label()
        self.root.after(100, self.watch_task, task)

    def shown_target(self, task):
        return str(task.target_root) if not task.sends else f"{task.target_site} {task.where}"

    def watch_task(self, task):
        self.update_progress()
        self.drain_log()
        if task.sends and self.run_text and not task.control.stopped.is_set():
            self.status.configure(text=self.run_text)
        if not task.future.done():
            self.root.after(100, self.watch_task, task)
            return
        self.finish_task(task)

    def finish_task(self, task):
        """Record what the task did, start the next one, and tell the user when nothing is left."""
        refused, failed = None, False
        try:
            outcome = task.future.result()
            if task.single is not None:
                results = [(task.single, outcome)]
                self.write_log(results)
            elif task.kind == "receive":
                task.target_root, results = outcome
            else:
                results = outcome
        except Exception as error:
            self.drain_log()
            failed = True
            if task.sends:
                status = "보류" if isinstance(error, push.Refused) else "실패"
                refused = str(error)
                results = [(item.relative, item.result or TransferResult(status, str(error))) for item in task.plan]
                self.write_log(results)
            else:
                name = task.single or ("보낸 파일 받기" if task.kind == "receive" else "가져오기")
                failure = (name, TransferResult("실패", str(error)))
                results = [failure] if task.single is not None else [*self.batch_entries, failure]
                self.write_log([failure])
        self.drain_log()
        self.batch_entries.clear()
        stopped = task.control.stopped.is_set()
        # 승인한 계획 가운데 처리되지 못한 항목은 빠뜨리지 않고 보류로 기록한다. 일부만 처리하고 끝난 작업이
        # 전부 끝난 것처럼 보이면 안 된다.
        if task.kind == "get" and task.single is None:
            done = {path for path, _ in results}
            left = [(item.relative, TransferResult("보류", "전송이 끝나기 전에 중단되어 처리하지 못했습니다."))
                    for item in task.plan if item.relative not in done]
            if left:
                self.write_log(left)
                results = [*results, *left]
        late = {path for path, result in results if result.reason == BUSY_REASON} - task.warned
        if task.single is not None and results[0][1].reason == BUSY_REASON:
            late = {Path(task.single)}
        self.running = None
        self.pushing, self.push_site, self.pausable = False, None, False
        self.end_activity()
        self.show_progress(100)
        self.status.configure(text="")
        self.pause_button.configure(state="disabled", text="일시 정지")
        self.stop_button.configure(state="disabled")
        self.show_work_buttons(False)
        if task.seq_retry is not None:
            self.seq_retry = task.seq_retry
        if task.kind != "receive":  # 받은 쪽은 다시 시도하지 않는다. 보낸 쪽의 남은 항목에 남는다
            remembered = ([(Path(task.single), results[0][1])] if task.single is not None else results)
            self.remember_results(remembered, task.policy, task.base, mode=task.mode,
                                  sites=(task.source_site, task.target_site))
        self.record_results(results, task.policy, task=task)
        self.finished.append((task, results, stopped, late, refused))
        if self.queue:
            self.start_task(self.queue.pop(0))
        self.show_tasks()
        self.update_selection_label()
        self.refresh_after(task, results)
        if self.running is None:
            self.release_runner()
            done_tasks, self.finished = list(self.finished), []
            if self.close_after_job:
                self.root.after(300, self.close)
            else:
                self.announce_tasks(done_tasks)

    def release_runner(self):
        """The connection that only runs transfers is closed once nothing is left, so an idle PC keeps two."""
        if self.runner is not None and self.runner_remote is not None:
            self.runner.submit(self.runner_remote.close)

    def refresh_after(self, task, results):
        """Show the new state, when the screen is free to be read again."""
        if self.job is not None or self.waiting or self.busy or self.dialog_open() or self.close_after_job:
            return
        # 다음 작업이 도는 중에 상대를 읽으면 그 파일 뒤에서 화면이 잠긴다. 내 쪽만 다시 대조하는 화면만 갱신한다.
        if self.running is not None and (self.mode == "normal" or self.sending):
            return
        if task.single is not None and results[0][1].status != "성공":
            return  # 중단된 한 파일은 확인했던 상태를 남겨 다시 시도할 수 있게 한다
        if self.mode == "normal":
            if task.mode.startswith("normal"):
                self.refresh()
        elif self.seq is not None and not (self.sending and task.kind == "receive"):
            self.seq.refresh()

    def announce_tasks(self, done):
        """A finished queue or task goes onto the notice strip: what I did, and what was received. Only a window
        that has to be read and acted on (files the other office is receiving, files with a bad path) stays a window."""
        if not done or self.close_requested:
            return
        if self.job is not None or (self.dialog_open() and not self.noticing):
            # 다음 작업의 확인 창이 떠 있다. 그 위에 겹쳐 두지 않고 답한 뒤에 알린다.
            self.root.after(500, self.announce_tasks, done)
            return
        if len(done) == 1:
            task, results, stopped, late, refused = done[0]
            if task.kind == "receive":
                self.announce_received(task, results)
            elif refused is not None:
                messagebox.flash_taskbar(self.root)
                self.notices.add_mine(Counter(), sent=True, refused=refused)
            else:
                self.announce_done(results, late, stopped, sent=task.sends, folder=task.target_root)
            return
        if all(stopped for _, _, stopped, _, _ in done):
            return
        messagebox.flash_taskbar(self.root)
        for task, results, stopped, late, refused in done:
            if task.kind == "receive":
                self.announce_received(task, results, flash=False)
            else:
                self.notices.add_mine(Counter(result.status for _, result in results), sent=task.sends,
                                      folder=task.target_root, refused=refused)

    def announce_received(self, task, results, flash=True):
        counts = Counter(result.status for _, result in results)
        actions = Counter(result.action for _, result in results if result.status == "성공" and result.action)
        if flash:
            messagebox.flash_taskbar(self.root)
        self.notices.add_received(task.source_site, counts, overwritten=actions["덮어쓰기"], folder=task.target_root)

    def announce_done(self, results, busy=(), stopped=False, sent=False, folder=None):
        """Blink the taskbar and put the end of a transfer on the strip. Nothing after the user stopped it or asked
        to close. A warning about files left behind because of their path or name is a window of its own."""
        if stopped or self.close_after_job or self.close_requested:
            return
        messagebox.flash_taskbar(self.root)
        if busy:
            self.warn_busy(busy)
            return   # 알림 창은 하나만
        if not sent and self.warn_paths(results):
            return
        self.notices.add_mine(Counter(result.status for _, result in results), sent=sent, folder=folder)

    def warn_paths(self, results):
        """Files left behind because of their path or name get their own window, not only a log line."""
        problems = [(path, result) for path, result in results if HINT in result.reason]
        if not problems:
            return False
        shown = [(str(path), result.reason) for path, result in problems[:200]]
        extra = f" 목록에는 처음 {len(shown):,}개만 보입니다." if len(problems) > len(shown) else ""
        messagebox.showwarning(
            "가져오지 못한 파일이 있습니다",
            f"{len(problems):,}개를 가져오지 못했습니다.{extra}\n\n{HINT} '남은 항목 다시 가져오기'로 다시 할 수 있습니다. "
            "이 항목들은 남은 항목에 저장되어 프로그램을 껐다 켜도 남고, 전체 목록은 전송 결과의 '남은 항목'에서 "
            "복사할 수 있습니다.", items=shown, parent=self.root)
        return True

    def warn_busy(self, paths):
        """The other office is receiving some of the same files; those stay pending, the rest go on."""
        other = self.remote.office if self.remote is not None else self.source_site
        shown = [(str(path), f"{other}가 받는 중") for path in sorted(paths, key=str)[:200]]
        messagebox.showwarning(
            "상대가 받는 중인 파일",
            f"{other}에서 지금 같은 파일 {len(paths):,}개를 받는 중입니다.\n\n"
            "이 파일들은 빼고 보류로 남기며, 나머지는 그대로 진행합니다.\n"
            f"{other}의 전송이 끝난 뒤 다시 시도하세요.", items=shown, parent=self.root)

    def set_busy(self, busy):
        self.busy = busy
        if not busy:
            self.seq_job = None
            self.control.reset()
        if not busy and self.running is None:
            self.push_site = None
            self.pushing = False
            self.end_activity()
            self.pausable = False
            self.pause_button.configure(state="disabled", text="일시 정지")
            self.stop_button.configure(state="disabled")
            self.show_work_buttons(False)
            if self.close_after_job:
                self.root.after(300, self.close)
        for control in (*self.mode_buttons, self.refresh_button, self.up_button, self.transfer_button,
                        self.path_entry, self.browse_button, self.hide_same_button,
                        self.only_missing_button, self.select_visible_button, self.flip_button, *self.site_buttons,
                        *self.way_buttons):
            control.configure(state="disabled" if busy else "normal")
        self.policy.configure(state="disabled" if busy else "readonly")
        if self.seq is not None:
            self.seq.set_enabled(not busy)
        self.failed_button.configure(state="normal" if not busy and self.retryable_count() else "disabled")
        if self.running is None:
            self.status.configure(text="복사 중…" if busy else "")
        elif not busy:
            self.status.configure(text="복사 중…")  # 확인 단계의 문구를 남기지 않는다
        if not busy:
            self.update_selection_label()

    # -- 일시 정지 -----------------------------------------------------------
    def work_started(self, phase):
        self.control.reset()
        if self.running is not None:
            return  # 일시 정지·중단 단추는 실행 중인 작업의 것이다
        self.pausable, self.phase = True, phase
        self.show_work_buttons(True)
        self.pause_button.configure(state="normal", text="일시 정지")
        self.stop_button.configure(state="normal")

    @property
    def active_control(self):
        return self.running.control if self.running is not None else self.control

    def pause_work(self):
        control = self.active_control
        if not self.pausable or control.paused.is_set() or control.stopped.is_set():
            return
        control.paused.set()
        if self.phase == "분석":
            self.end_activity()
        self.pause_button.configure(text="이어서 진행")
        self.status.configure(text="일시 정지 (받는 중인 것까지 마칩니다)")
        self.write_info(f"일시 정지 · {self.phase} 중이던 작업을 멈춰 둡니다.", grouped=True)

    def resume_work(self):
        if not self.active_control.paused.is_set():
            return
        self.active_control.paused.clear()
        self.pause_button.configure(text="일시 정지")
        self.status.configure(text="전송 대상 조회 중…" if self.phase == "분석" else "복사 중…")
        if self.phase == "분석":
            self.begin_activity()
        self.write_info("이어서 진행합니다.", grouped=True)

    def toggle_pause(self):
        if self.scanning:
            self.deep_stop.set()
            self.status.configure(text="확인을 멈추는 중… (읽은 만큼만 반영합니다)")
            return
        if self.active_control.paused.is_set():
            self.resume_work()
        else:
            self.pause_work()

    def stop_work(self):
        """Stop at the next safe point. What is not done yet is recorded as pending and can be retried."""
        self.active_control.stopped.set()
        self.active_control.paused.clear()
        self.pause_button.configure(state="disabled", text="일시 정지")
        self.stop_button.configure(state="disabled")
        self.status.configure(text="중단하는 중 (받는 중인 것까지 마칩니다)")
        self.write_info("중단 · 받는 중인 것까지 마치고 나머지는 보류로 남깁니다.", grouped=True)

    def request_stop(self):
        """The stop button: end this job for good, after one confirmation."""
        if (self.job is None and self.running is None) or not (self.pausable or self.pushing) or self.asking \
                or self.active_control.stopped.is_set():
            return
        self.asking = True
        try:
            question = (f"보내기를 중단할까요?\n\n{self.remote.office}가 받는 중인 파일(묶음)까지 마치고 멈춥니다. "
                        "나머지는 보류로 남아 '남은 항목 다시 보내기'로 이어 보낼 수 있습니다." if self.pushing else
                        f"{self.phase} 작업을 중단할까요?\n\n받는 중인 파일(묶음)까지 마치고 멈춥니다. "
                        "나머지는 보류로 남아 '남은 항목 다시 가져오기'로 이어서 할 수 있습니다.")
            agreed = messagebox.askyesno("작업 중단", question, parent=self.root)
        finally:
            self.asking = False
        if agreed and (self.job is not None or self.running is not None):
            self.stop_work()

    def ask_work(self, closing=False):
        if self.asking or (self.job is None and self.running is None):
            return
        if self.active_control.stopped.is_set():
            # 이미 중단을 골랐다. 다시 묻지 않고, 창을 닫으려는 것이면 끝나는 대로 닫는다.
            if closing:
                self.close_after_job = True
                self.status.configure(text="받는 중인 것까지 마치면 창을 닫습니다")
            return
        doing = f"{self.phase} 중입니다."
        if self.active_control.paused.is_set():
            title, message = "일시 정지 상태", f"{self.phase} 작업이 일시 정지되어 있습니다."
            choices = [("resume", "이어서 진행"), ("stop", "중단하고 끝내기" if closing else "작업 중단"),
                       (None, "그대로 두기")]
        else:
            title, message = doing, f"{doing} 일시 정지하겠습니까?" + "\n" + "일시 정지하면 받는 중인 파일(묶음)까지 마치고 멈춥니다."
            choices = [("pause", "일시 정지"), (None, "계속 진행")]
            if closing:
                choices.append(("stop", "중단하고 끝내기"))
        self.asking = True
        try:
            choice = WorkDialog(self.root, title, message, choices).result
        finally:
            self.asking = False
        if self.job is None and self.running is None:
            if closing and choice == "stop":
                self.close()
            return
        if choice == "pause":
            self.pause_work()
        elif choice == "resume":
            self.resume_work()
        elif choice == "stop":
            self.close_after_job = closing
            self.stop_work()

    def on_busy_click(self, event):
        """A click on what is switched off while something is being checked says why, always in the same window."""
        widget = event.widget
        if (self.job is None and not self.waiting) or isinstance(widget, str) or self.asking:
            return
        if widget in (self.transfer_button, self.failed_button):
            action = "새 전송을 시작"
        elif widget in self.mode_buttons:
            action = "다른 화면으로 이동"
        elif self.job is not None and self.switched_off(widget):
            action = "그렇게 "
        else:
            return
        self.root.after(10, self.refuse, action)

    def switched_off(self, widget):
        """A disabled control of the main window. The results, the log and pause/stop keep working."""
        if widget.winfo_class() not in ("TButton", "TRadiobutton", "TCheckbutton", "TCombobox", "TEntry"):
            return False
        if widget in (self.pause_button, self.stop_button) or str(widget).startswith(
                (str(self.results_panel), str(self.log_panel), str(self.dock_bar))):
            return False
        if widget.winfo_toplevel() is not self.root:
            return False
        if widget.winfo_class() == "TButton" and str(widget.cget("style")) == "Crumb.TButton":
            return False  # 경로 단추는 누르면 이유를 알린다
        return widget.instate(["disabled"])

    def begin_activity(self):
        """Show that something is being worked on: the bar sweeps and the elapsed time counts, so a long read
        or plan never looks like a frozen window."""
        if self.activity_start is not None or (self.running is not None and not self.running.future is None):
            return
        self.activity_start = time.monotonic()
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(18)
        self.activity_tick()

    def activity_tick(self):
        if self.activity_start is None:
            return
        elapsed = int(time.monotonic() - self.activity_start)
        self.progress_label.configure(text=f"{elapsed}초")
        self.root.after(250, self.activity_tick)

    def end_activity(self):
        if self.activity_start is None:
            return
        self.activity_start = None
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)
        self.progress_label.configure(text="0%")

    def begin_progress(self):
        if self.running is not None and self.running.future is not None:
            return  # 진행 줄은 실행 중인 작업의 것이다
        self.progress_updates.clear()
        self.file_updates.clear()
        self.show_progress(0)

    def report_progress(self, copied, total):
        self.progress_updates.append(min(99, copied * 100 // max(1, total)))

    def show_activity(self):
        if self.running is not None:
            site = self.running.site
        else:
            site = self.push_site or (self.seq_job[0] if self.seq_job is not None else self.remote)
        info = getattr(site, "activity", None)
        if not isinstance(info, dict):
            return False
        self.status.configure(text=transfer_status(
            info, time.monotonic(), self.running.source_site if self.running is not None else self.source_site,
            pausing=self.active_control.paused.is_set(), stopping=self.active_control.stopped.is_set()))
        return True

    def update_progress(self):
        try:
            path, current, total = self.file_updates.pop()
        except IndexError:
            pass
        else:
            self.status.configure(text=f"복사 중… {path} ({current}/{total})")
        self.show_activity()
        try:
            percent = self.progress_updates.pop()
        except IndexError:
            return
        self.end_activity()
        self.show_progress(percent)

    def show_progress(self, percent):
        # 진행 중은 빨강, 끝나면 초록(빨강은 가져오기 단추의 색이라 "끝남"이 오류처럼 보이지 않게 한다)
        self.progress_bar.configure(value=percent,
                                    style=f"{'Green' if percent >= 100 else 'Red'}.Horizontal.TProgressbar")
        self.progress_label.configure(text=f"{percent}%")

    def record_results(self, results, policy=None, task=None):
        self.last_results = list(results)
        counts = Counter(result.status for _, result in results)
        summary = f"총 {len(results)}개 · {counts['성공']}개 성공"
        actions = Counter(result.action for _, result in results if result.status == "성공" and result.action)
        if actions:
            breakdown = ", ".join(f"{action} {actions[action]}개"
                                  for action in ("신규 복사", "덮어쓰기", "폴더 생성") if actions[action])
            summary += f" ({breakdown})"
        for status in ("건너뜀", "보류", "실패"):
            if counts[status]:
                summary += f" · {counts[status]}개 {status}"
        if counts["보류"] or counts["실패"]:
            summary += " · 전체 작업이 끝나지 않았습니다"
        self.write_info(f"{'일괄 전송 종료' if policy else '전송 결과'} · {summary}", grouped=True)
        self.feedback.end_job()
        if task is None:
            target, direction, label = self.target, f"{self.source_site} → {self.target_site}", POLICIES.get(policy)
        else:
            target, direction, label = task.target_root, f"{task.source_site} → {task.target_site}", task.rule_label
        self.feedback.set_results(results, target, direction, label, actions)

    def record(self, name, result):
        """Something that ended before it could start (cancelled, not possible)."""
        entries = [(name, result)]
        self.write_log(entries)
        if self.running is None:  # 실행 중인 작업의 기록 묶음과 결과 표는 건드리지 않는다
            self.record_results(entries)

    def drain_log(self):
        entries = []
        while True:
            try:
                entries.append(self.log_updates.get_nowait())
            except Empty:
                break
        if entries:
            self.batch_entries.extend(entries)
            self.write_log(entries)

    def write_log(self, entries):
        lines = []
        for name, result in entries:
            message = self.format_result(name, result)
            logging.info("%s", message.replace("\n", " | "))
            lines.append((datetime.now().strftime("%H:%M:%S"), message, result.status))
        self.feedback.add_logs(lines)

    def write_info(self, message, grouped=False):
        logging.info("%s", message)
        self.feedback.add_logs([(datetime.now().strftime("%H:%M:%S"), message, "")], grouped=grouped)

    def format_result(self, name, result):
        label = f"{result.status} · {result.action}" if result.action else result.status
        return f"[{label}] {name}  {result.reason}"

    def watch_service(self, service, updates):
        """Report this office's own file-providing service (it answers the other office's requests)."""
        state = {"last": None}

        def check():
            if service.done() and self.dialog_open():
                self.root.after(1000, check)  # 열린 창에 답한 뒤에 알린다
                return
            if service.done():
                message = f"{self.local_site} 파일 제공이 중단되었습니다. 인증서, 계정 권한, 작업 폴더를 확인한 뒤 프로그램을 다시 실행하세요."
                self.write_info(message)
                # 상대가 내 파일을 받을 수 없게 되므로 로그 한 줄로 지나가지 않게 알린다.
                messagebox.showwarning("파일 제공 중단", message, parent=self.root)
                return
            latest = updates[-1] if updates else None
            if latest != state["last"]:
                state["last"] = latest
                self.write_info(f"{self.local_site} 파일 제공 · {latest}")
            self.root.after(1000, check)

        self.write_info(f"{self.local_site} 파일 제공 시작 · {self.remote.office}의 요청을 기다립니다.")
        self.root.after(1000, check)

    def close_with_queue(self):
        """Closing with tasks waiting: they go to the saved list and the running one stops at a safe point."""
        agreed = messagebox.Popup(
            self.root, "종료 확인",
            f"대기 중인 작업 {len(self.queue)}개가 있습니다.\n\n지금 받는 파일(묶음)까지 마치고 종료합니다. "
            "대기 중인 작업은 남은 항목에 저장되어 다음에 다시 시작할 수 있습니다.",
            ((True, "남은 항목에 저장하고 종료"), (False, "취소")), closed=False).result
        if not agreed:
            return
        kept = TransferResult("보류", "대기 중에 프로그램을 닫아 실행하지 않았습니다.")
        for task in self.queue:
            entries = ([(Path(task.single), kept)] if task.single is not None
                       else [(item.relative, kept) for item in task.plan if item.result is None])
            self.remember_results(entries, task.policy, task.base, mode=task.mode,
                                  sites=(task.source_site, task.target_site))
        self.queue.clear()
        self.close_after_job = True
        if self.running is not None:
            self.stop_work()
        else:
            self.root.after(100, self.close)

    def close(self):
        if self.dialog_open():
            # 확인 창에 답하기 전에는 닫지 않는다. 창 아래에서 프로그램이 사라지면 안 된다.
            self.root.bell()
            grabbed = self.root.grab_current()
            grabbed.lift()
            if self.close_after_job:
                self.root.after(500, self.close)
            return
        if self.waiting:
            # 상대 사무실 요청 중이다. 요청을 중단시키고 끝나면 창을 닫는다.
            self.close_requested = True
            self.remote_cancel.set()
            self.root.after(200, self.close)
            return
        if self.close_requested:
            # 조회를 멈추게 하려던 표시다. 여기서부터는 묻고 정한다. 취소하면 평소대로 이어져야 한다.
            self.close_requested = False
            self.remote_cancel.clear()
        if self.queue:
            self.close_with_queue()
            return
        if self.running is not None or self.job is not None:
            if self.pushing:
                self.request_stop()
                if self.active_control.stopped.is_set():
                    self.close_after_job = True
            elif self.pausable:
                self.ask_work(closing=True)
            else:
                self.hint("지금 하는 일이 끝난 뒤 창을 닫을 수 있습니다.")
            return
        self.executor.shutdown(wait=False)
        if self.runner is not None:
            self.runner.shutdown(wait=False)
            for site in (self.runner_drive, self.runner_remote):
                if site is not None:
                    site.close()
        self.root.destroy()


def open_window(source=None, target=None, *, remote=None, service=None, service_updates=None, drive=None,
                hub=None):
    """Open the main window. Local test: two folders. FTPS: `remote` supplies the other office."""
    base = data_directory()
    theme.enable_dpi_awareness()
    root = tk.Tk()
    try:
        base.mkdir(exist_ok=True)
        require_local_folder(base)
        if remote is None:
            source = Path(source) if source else base / "gwangju"
            target = Path(target) if target else base / "seoul"
            for folder in (source, target):
                if folder.parent == base:
                    folder.mkdir(exist_ok=True)
                require_local_folder(folder)
            if source.samefile(target):
                raise OSError("광주와 서울 테스트 폴더는 서로 달라야 합니다.")
        else:
            roots = {remote.office: remote.root, remote.my_office: remote.local_root}
            source, target = roots["광주"], roots["서울"]
            require_local_folder(remote.local_root)
        log_path = base / "transfer.log"
        log_state = inspect_file(log_path)
        if log_state is not None and not log_state.regular:
            raise OSError("전송 로그는 일반 파일이어야 합니다.")
        configure_transfer_log(log_path)
        remove_old_logs(log_path)
        if remote is not None:
            remove_old_results(baseline_path())
    except OSError as error:
        messagebox.showerror("프로그램 시작 실패", str(error), parent=root)
        root.destroy()
        return
    showing = []

    def report(exc_type, exc, tb):
        # 콘솔이 숨겨진 EXE에서 예상 밖 오류로 조용히 꺼지지 않게 기록하고 알린다.
        # 오류 문구에는 업무 경로가 들어갈 수 있어 종류와 코드 위치만 남긴다.
        logging.error("처리되지 않은 오류 %s · %s", exc_type.__name__, " > ".join(
            f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in traceback.extract_tb(tb)[-8:]))
        if not showing:  # 같은 오류가 반복돼도 창은 하나만
            showing.append(True)
            try:
                messagebox.showerror("FileTransfer", f"예상하지 못한 오류가 발생했습니다.\n{exc_type.__name__}: {exc}")
            finally:
                showing.clear()

    root.report_callback_exception = report
    try:
        app = TransferApp(root, source, target, log_path, remote=remote, drive=drive, hub=hub)
    except Exception as error:
        logging.error("시작 중 오류 %s", type(error).__name__)
        messagebox.showerror("프로그램 시작 실패", f"{type(error).__name__}: {error}", parent=root)
        root.destroy()
        return
    if service is not None:
        app.watch_service(service, service_updates)
    if app.hub is not None:
        root.after(400, app.ask_receive_permission)
    root.mainloop()


main = open_window


if __name__ == "__main__":
    open_window()
