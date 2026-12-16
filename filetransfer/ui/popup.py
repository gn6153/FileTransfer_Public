"""Message and question windows that only the mouse can answer.

These windows can appear while the user is typing in another program. A key pressed then (Enter, Space) must
not choose anything before the text has been read, so no button takes the keyboard focus and none is bound to
a key. Escape still closes a window, which never approves anything. The names follow tkinter.messagebox.

Every window has the same frame (UI_SPEC 14.5): a dark title bar, the kind of message in words and a small symbol
(안내, 주의, 오류, 질문), the text, and one red button for the answer that goes ahead. A long list of files is not
pasted into the text: it goes into a box that shows five rows and scrolls, and a right click on it copies the rows.
"""
import ctypes
import os
import tkinter as tk
from pathlib import Path
from tkinter import simpledialog, ttk

from . import theme

# kind -> (word, symbol, color)
KINDS = {
    "info": ("안내", "i", theme.seoul_accent),
    "warning": ("주의", "!", theme.warn),
    "error": ("오류", "×", theme.red_text),
    "question": ("질문", "?", theme.text),
}
NARROW, NORMAL, WIDE = 440, 640, 760   # 창 폭은 세 가지만 쓴다
LIST_ROWS = 5


ICONS = {"info": "info", "warning": "warn", "error": "er", "question": "q", "send": "send"}


def kind_icon(master, name):
    """assets/modal_<name>_<px>.png (bold filled icons), the size that fits the screen scale; None if it cannot be read."""
    try:
        scale = max(1.0, master.winfo_fpixels("1i") / 96)
    except tk.TclError:
        scale = 1.0
    wanted = 32 * scale
    size = next((size for size in (32, 48, 64) if size >= wanted - 1), 64)
    path = Path(__file__).resolve().parents[2] / "assets" / f"modal_{name}_{size}.png"
    try:
        return tk.PhotoImage(master=master, file=str(path))
    except tk.TclError:
        return None


def kind_label(card, kind, icon=None):
    """The kind in words and a bold icon: neither depends on the color alone. `icon` picks another picture (e.g. "send")."""
    word, symbol, color = KINDS[kind]
    row = ttk.Frame(card, style="Card.TFrame")
    picture = kind_icon(row, icon or ICONS[kind])
    if picture is not None:
        mark = tk.Label(row, image=picture, background=theme.surface, borderwidth=0)
        mark.image = picture   # 그림은 라벨이 붙들고 있어야 사라지지 않는다
    else:
        mark = tk.Label(row, text=symbol, font="font_bold", foreground=theme.bg, background=color, width=2, borderwidth=0)
    mark.pack(side="left")
    tk.Label(row, text=word, font="font_bold", foreground=color, background=theme.surface).pack(
        side="left", padx=(theme.space_2, 0))
    return row


def width_for(message, items=False):
    """The narrow width for a short one-line message, the normal one otherwise, the wide one with a list."""
    if items:
        return WIDE
    return NARROW if len(message) <= 60 and "\n" not in message else NORMAL


def item_list(card, items, width):
    """A box of (name, reason) rows: five rows high, scrolls, and a right click copies the chosen rows (all if none)."""
    frame = ttk.Frame(card, style="Card.TFrame")
    tree = ttk.Treeview(frame, columns=("name", "reason"), show="headings", height=min(LIST_ROWS, max(1, len(items))),
                        selectmode="extended", style="Results.Treeview", takefocus=False)
    tree.heading("name", text="파일", anchor="w")
    tree.heading("reason", text="이유", anchor="w")
    tree.column("name", width=round(width * .58), minwidth=120, anchor="w", stretch=True)
    tree.column("reason", width=round(width * .34), minwidth=100, anchor="w", stretch=True)
    for name, reason in items:
        tree.insert("", "end", values=(name, " ".join(str(reason).splitlines())))
    tree.pack(side="left", fill="both", expand=True)
    if len(items) > LIST_ROWS:
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")

    def copy():
        rows = tree.selection() or tree.get_children()
        tree.clipboard_clear()
        tree.clipboard_append("\n".join("\t".join(str(part) for part in tree.item(row, "values")) for row in rows))

    def menu(event):
        row = tree.identify_row(event.y)
        if row and row not in tree.selection():
            tree.selection_set(row)
        popup = tk.Menu(tree, tearoff=False, font="font_body")
        popup.add_command(label="복사" if tree.selection() else "전체 복사", command=copy)
        try:
            popup.tk_popup(event.x_root, event.y_root)
        finally:
            popup.grab_release()
        return "break"

    tree.bind("<Button-3>", menu)
    return frame


def flash_taskbar(window):
    """Blink the taskbar button until the window is brought to the front. Windows only; it never takes the focus."""
    if os.name != "nt":
        return False
    from ctypes import wintypes

    class FlashInfo(ctypes.Structure):
        _fields_ = (("size", wintypes.UINT), ("hwnd", wintypes.HWND), ("flags", wintypes.DWORD),
                    ("count", wintypes.UINT), ("timeout", wintypes.DWORD))

    try:
        window.update_idletasks()
        info = FlashInfo(ctypes.sizeof(FlashInfo), int(window.wm_frame(), 16), 2 | 12, 0, 0)  # TRAY | TIMERNOFG
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except (OSError, TypeError, ValueError, tk.TclError):
        return False  # 깜빡임은 덤이다. 실패해도 알림 창은 뜬다.
    return True


class Popup(simpledialog.Dialog):
    def __init__(self, parent, title, message, choices, closed=None, kind="info", items=None):
        self.message, self.choices, self.kind, self.items = message, choices, kind, items
        self.result = closed
        super().__init__(parent, title)

    def body(self, master):
        if ttk.Style(self).lookup("Card.TFrame", "background") != theme.surface:
            theme.install(self.master)  # 시작 중에 난 오류처럼 화면 모양을 정하기 전에 뜨는 창
        card = theme.dialog_card(self, master)
        width = width_for(self.message, bool(self.items))
        kind_label(card, self.kind).pack(anchor="w", pady=(0, theme.space_2))
        ttk.Label(card, text=self.message, wraplength=width, justify="left").pack(anchor="w")
        if self.items:
            item_list(card, self.items, width).pack(fill="x", pady=(theme.space_2, 0))
            if len(self.items) > LIST_ROWS:
                ttk.Label(card, text=f"모두 {len(self.items):,}개 · 목록 상자에서 오른쪽 버튼 → 복사",
                          style="Meta.TLabel").pack(anchor="w", pady=(theme.space_1, 0))
            else:
                ttk.Label(card, text="목록 상자에서 오른쪽 버튼 → 복사", style="Meta.TLabel").pack(
                    anchor="w", pady=(theme.space_1, 0))

    def buttonbox(self):
        theme.place_buttons(theme.dialog_footer(self), [
            (label, "Primary.TButton" if index == 0 else "Ghost.TButton", lambda chosen=value: self.choose(chosen))
            for index, (value, label) in enumerate(self.choices)])
        self.bind("<Escape>", self.cancel)

    def choose(self, value):
        self.result = value
        self.cancel()


def _tell(kind):
    def show(title, message, parent=None, items=None, **_):
        Popup(parent, title, message, ((True, "확인"),), kind=kind, items=items)
    return show


showinfo, showwarning, showerror = _tell("info"), _tell("warning"), _tell("error")


def askyesno(title, message, parent=None, **_):
    return Popup(parent, title, message, ((True, "예"), (False, "아니요")), closed=False, kind="question").result


def askyesnocancel(title, message, parent=None, **_):
    return Popup(parent, title, message, ((True, "예"), (False, "아니요"), (None, "취소")), kind="question").result


class FingerprintDialog(simpledialog.Dialog):
    """Asks for the reference fingerprint of a server certificate. The one window you type into: the entry takes the
    keyboard, the register button stays off until something is typed, and the real check (the typed fingerprint must
    equal the server's) is made by the caller."""

    def __init__(self, parent, title, facts, fingerprint):
        self.facts, self.fingerprint = facts, fingerprint
        self.result = None
        super().__init__(parent, title)

    def body(self, master):
        card = theme.dialog_card(self, master)
        kind_label(card, "warning").pack(anchor="w", pady=(0, theme.space_1))
        ttk.Label(card, text="처음 보는 서버 인증서입니다", style="CardTitle.TLabel").pack(anchor="w")
        grid = ttk.Frame(card, style="Card.TFrame")
        grid.pack(fill="x", pady=(theme.space_2, theme.space_2))
        for row, (label, value) in enumerate(self.facts):
            ttk.Label(grid, text=label, style="Meta.TLabel").grid(row=row, column=0, sticky="nw", padx=(0, theme.space_3))
            ttk.Label(grid, text=value, wraplength=NORMAL - 110, justify="left").grid(row=row, column=1, sticky="w")
        box = tk.Frame(card, background=theme.surface_inset, highlightbackground=theme.ctl_border, highlightthickness=1)
        box.pack(fill="x")
        ttk.Label(box, text="SHA-256 지문", style="Meta.TLabel", background=theme.surface_inset).pack(
            anchor="w", padx=theme.space_2, pady=(theme.space_1, 0))
        groups = self.fingerprint.split(":")
        lines = "\n".join(":".join(groups[start:start + 8]) for start in range(0, len(groups), 8))
        tk.Label(box, text=lines, font="font_mono", foreground=theme.text, background=theme.surface_inset,
                 justify="left").pack(anchor="w", padx=theme.space_2, pady=(0, theme.space_1))
        ttk.Label(card, text="담당자가 별도로 확인한 기존 NAS의 기준 지문을 붙여넣으세요. 위 지문과 같을 때만 등록합니다.",
                  wraplength=NORMAL, justify="left").pack(anchor="w", pady=(theme.space_2, theme.space_1))
        self.entered = tk.StringVar(master=self)
        self.entry = ttk.Entry(card, textvariable=self.entered, style="Path.TEntry", font="font_mono")
        self.entry.pack(fill="x")
        self.entered.trace_add("write", lambda *_: self.refresh())
        return self.entry

    def buttonbox(self):
        buttons = theme.dialog_footer(self)
        self.reason = ttk.Label(buttons, text="", style="Meta.TLabel")
        self.reason.pack(side="left")
        ttk.Button(buttons, text="취소", style="Ghost.TButton", command=self.cancel, takefocus=False).pack(side="right")
        self.register = ttk.Button(buttons, text="등록", style="Primary.TButton", command=self.accept, takefocus=False)
        self.register.pack(side="right", padx=(0, theme.space_2))
        self.bind("<Escape>", self.cancel)
        self.bind("<Return>", lambda event: self.accept() if self.entered.get().strip() else None)
        self.refresh()

    def refresh(self):
        ready = bool(self.entered.get().strip())
        self.register.configure(state="normal" if ready else "disabled")
        self.reason.configure(text="" if ready else "기준 지문이 비어 있어 등록할 수 없습니다")

    def accept(self):
        self.result = self.entered.get()
        self.cancel()


def ask_fingerprint(title, facts, fingerprint, parent=None):
    """The fingerprint the user typed, or None when the window was closed or cancelled."""
    return FingerprintDialog(parent, title, facts, fingerprint).result
