from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import font

from . import theme


def next_focus(widgets, currently_focused, reverse=False):
    available = [widget for widget in widgets if widget.winfo_viewable()
                 and not (hasattr(widget, "instate") and widget.instate(("disabled",)))]
    if not available:
        return None
    if currently_focused not in available:
        return available[-1] if reverse else available[0]
    offset = -1 if reverse else 1
    return available[(available.index(currently_focused) + offset) % len(available)]


DELAY = 450  # 올린 뒤 이만큼(밀리초) 지나야 툴팁이 뜬다


class Balloon:
    """One small tooltip window. It is placed beside the pointer or under a widget and pushed inside the screen so it
    is never cut off at the edge."""

    def __init__(self, widget):
        self.widget = widget
        self.window = None

    def show(self, text, x, y):
        self.hide()
        window = tk.Toplevel(self.widget)
        window.wm_overrideredirect(True)
        label = tk.Label(window, text=text, font="font_small", background=theme.surface_inset,
                         foreground=theme.text, highlightbackground=theme.ctl_border,
                         highlightthickness=1, padx=theme.space_2, pady=theme.space_1, justify="left")
        label.pack()
        window.update_idletasks()
        x = max(0, min(x, window.winfo_screenwidth() - window.winfo_reqwidth() - 8))
        y = max(0, min(y, window.winfo_screenheight() - window.winfo_reqheight() - 8))
        window.wm_geometry(f"+{x}+{y}")
        self.window = window

    def hide(self):
        if self.window is not None:
            self.window.destroy()
            self.window = None


class Tooltip:
    """A tip under a widget. `text` may be a function: it is asked each time, and an empty answer shows nothing, so a
    button can explain why it is disabled while it is and show its shortcut otherwise."""

    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.pending = None
        self.balloon = Balloon(widget)
        widget.bind("<Enter>", self.schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<FocusOut>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    @property
    def popup(self):
        return self.balloon.window

    def schedule(self, event=None):
        self.hide()
        self.pending = self.widget.after(DELAY, self.show)

    def show(self):
        self.pending = None
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        self.balloon.show(text, self.widget.winfo_rootx(),
                          self.widget.winfo_rooty() + self.widget.winfo_height() + theme.space_1)

    def hide(self, event=None):
        if self.pending is not None:
            self.widget.after_cancel(self.pending)
            self.pending = None
        self.balloon.hide()


def hover_rows(tree, color):
    """Brighten the row under the pointer. Only the background changes, so the text and the row colors that tell a
    state stay as they are; a selected row keeps the selection color."""
    tree.tag_configure("hover", background=color)
    current = {"row": ""}

    def clear():
        row = current["row"]
        current["row"] = ""
        if row and tree.exists(row):
            tree.item(row, tags=tuple(tag for tag in tree.item(row, "tags") if tag != "hover"))

    def move(event):
        row = tree.identify_row(event.y)
        if row == current["row"]:
            return
        clear()
        if row and not row.endswith("/:placeholder"):
            tree.item(row, tags=(*tree.item(row, "tags"), "hover"))
            current["row"] = row

    tree.bind("<Motion>", move, add="+")
    tree.bind("<Leave>", lambda event: clear(), add="+")
    return clear


class CellTip:
    """A tip for the cell under the pointer of a table. `provider(row, column)` gives the text or None: use
    `truncated()` to answer only for text that does not fit its cell, so the whole name can be read."""

    def __init__(self, tree, provider):
        self.tree, self.provider = tree, provider
        self.pending = None
        self.cell = None
        self.balloon = Balloon(tree)
        tree.bind("<Motion>", self.move, add="+")
        tree.bind("<Leave>", self.leave, add="+")
        tree.bind("<ButtonPress>", self.leave, add="+")
        tree.bind("<Destroy>", self.leave, add="+")

    def move(self, event):
        cell = (self.tree.identify_row(event.y), self.tree.identify_column(event.x))
        if cell == self.cell:
            return
        self.leave()
        self.cell = cell
        if cell[0]:
            self.pending = self.tree.after(DELAY, self.show, cell, event.x_root, event.y_root)

    def show(self, cell, x, y):
        self.pending = None
        if cell != self.cell or not cell[1] or not self.tree.exists(cell[0]):  # 열 밖의 빈 곳은 열이 ""이다
            return
        text = self.provider(*cell)
        if text:
            self.balloon.show(text, x + 12, y + 18)

    def leave(self, event=None):
        if self.pending is not None:
            self.tree.after_cancel(self.pending)
            self.pending = None
        self.cell = None
        self.balloon.hide()


def cell_text(tree, row, column):
    """The text shown in one cell of a table ("#0" is the name column)."""
    return tree.item(row, "text") if column == "#0" else (
        tree.set(row, tree.column(column, "id")) if column != "#0" else "")


def truncated(tree, row, column, text=None):
    """Is the text of this cell wider than the cell? Then it is cut off on screen."""
    box = tree.bbox(row, column)
    if not box:
        return False
    text = cell_text(tree, row, column) if text is None else text
    return font.nametofont("font_body").measure(text) > box[2] - theme.space_4


def reveal(path):
    """Show a file or folder in Explorer. A file is only selected in its folder, never opened or run. When the
    item is not there, the nearest folder that exists is shown. Returns what was shown, or None."""
    path = Path(path)
    found = path
    while not found.exists() and found != found.parent:
        found = found.parent
    if not found.exists():
        return None
    # 경로를 따옴표로 감싸 넘긴다(Windows 이름에는 따옴표가 들어갈 수 없다).
    if found == path and path.is_file():
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        folder = str(found)
        subprocess.Popen(f'explorer "{folder + "." if folder.endswith(chr(92)) else folder}"')
    return found


def list_menu(widget, event, here, mine, shown):
    """Right click on a file list. `here` is the item's place on this PC, `mine` whether the clicked list is this
    PC's, `shown` the path text of the clicked item."""
    def copy():
        widget.clipboard_clear()
        widget.clipboard_append(shown)

    popup_menu(widget, event, (
        ("탐색기에서 보기" if mine else "이 PC의 같은 위치 보기", lambda: reveal(here)),
        ("경로 복사", copy)))
    return "break"


def popup_menu(widget, event, entries):
    menu = tk.Menu(widget, tearoff=False, font="font_body")
    for label, command in entries:
        menu.add_command(label=label, command=command)
    try:
        menu.tk_popup(event.x_root, event.y_root)
    finally:
        menu.grab_release()
