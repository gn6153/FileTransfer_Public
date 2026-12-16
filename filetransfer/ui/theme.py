import ctypes
from pathlib import Path
import tkinter as tk
from tkinter import font, ttk


# 색은 2026-12-16 승인한 리디자인 시안(런처와 같은 블랙·차콜 바탕, 직각, 절제된 레드) 기준이다. 글자와 조절 요소의 대비는
# 아래 값으로 맞췄다(일반 글자 4.5:1 이상, 단추·입력칸 테두리 3:1 이상). 빨강은 시안의 #E60012보다 한 단계 어둡게 해
# 흰 글자 대비 4.5:1을 지킨다.
bg = "#0c0c0e"
surface = "#18181b"
surface_inset = "#121214"
surface_hover = "#222226"
surface_pick = "#2a2a2e"
row_selected = "#35191d"
nav_selected = "#2a1216"     # 사이드바에서 지금 화면의 바탕(왼쪽 빨간 세로선과 함께)
line = "#333336"
ctl_border = "#74747c"
text = "#f5f5f5"
text_sub = "#a1a1aa"
text_mute = "#9696a0"
brand_red = "#e00011"
red_text = "#ff626b"
red_soft = "#ff8a91"
# 사무실별 구분 색: 서울 하늘색 / 광주 보라. 목록 제목(왼쪽 세로선과 글자)과 머리글 글자에 쓴다.
seoul_accent, seoul_tint = "#5fd3ee", "#18181b"
gwangju_accent, gwangju_tint = "#c3a9ee", "#18181b"
offices = {"서울": ("Seoul", seoul_accent, seoul_tint), "광주": ("Gwangju", gwangju_accent, gwangju_tint)}
# 목록 카드: 얇은 중성 테두리와 머리줄 바탕. 사무실 색은 제목의 세로선과 글자가 나타낸다.
pane_colors = {"Seoul": ("#26262a", "#18181b"), "Gwangju": ("#26262a", "#18181b")}
ok = "#86d9a5"
warn = "#f5b942"
folder = "#e9c46a"
checkbox_border = "#74747c"
focus = "#5fd3ee"          # 키보드(Tab)로 옮겨 다닐 때만 보이는 테두리
primary_hover = "#c4000f"
primary_pressed = "#a8000e"
disabled = "#1f1f22"
secondary = "#29292c"
secondary_hover = "#333336"
filter_border = "#55555c"
# 알림 띠와 안내 상자의 바탕(종류마다 색과 글자를 함께 쓴다)
ok_bg, warn_bg, err_bg, info_bg = "#10201a", "#2a2112", "#2f1519", "#12202b"
space_1, space_2, space_3, space_4 = 4, 8, 12, 16
card_pad = (16, 14)
control_h = 32
indent = 18
window = (1440, 900)
minimum_window = (1280, 720)  # 두 목록의 네 열이 모두 보이는 가장 작은 폭(UI_SPEC 14.1). 글자를 키워 1200에서 올렸다
status_colors = {"성공": ok, "건너뜀": warn, "보류": warn, "실패": red_text}


def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def dark_title_bar(window):
    """Give the window a dark title bar like the rest of the app (Windows 10 and 11). Where it is not supported
    the title bar simply stays as it is."""
    def apply():
        try:
            window.update_idletasks()  # 틀(프레임) 창이 만들어져 있어야 제목줄에 적용된다. 창을 보이게 하지는 않는다
            hwnd = ctypes.windll.user32.GetAncestor(window.winfo_id(), 2) or window.winfo_id()  # 2 = 맨 위 틀 창
            value = ctypes.c_int(1)
            for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (19 on older Windows 10 builds)
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                    break
        except (AttributeError, OSError, tk.TclError):
            pass

    apply()
    try:
        window.after_idle(apply)  # the first call may come before the window exists on screen
    except tk.TclError:
        pass


def hand_cursor(widget):
    """A hand over everything that can be pressed (buttons, tabs, check boxes); the usual arrow over a disabled one.
    Call again after widgets are added."""
    def point(event):
        pressable = not event.widget.instate(("disabled",))
        event.widget.configure(cursor="hand2" if pressable else "")

    for child in [widget, *widget.winfo_children()]:
        if isinstance(child, (ttk.Button, ttk.Radiobutton, ttk.Checkbutton)) and not getattr(child, "hand_set", False):
            child.hand_set = True
            child.bind("<Enter>", point, add="+")
        if child is not widget:
            hand_cursor(child)


DIALOG_WIDTH = 440      # 어떤 대화상자도 이보다 좁지 않다
ROW_PIXELS = 28         # 터치패드 스크롤에서 한 줄로 치는 픽셀


def smooth_touchpad(root):
    """Precision touchpads and smooth wheels send <TouchpadScroll> in pixels. Tk 9's own list binding takes that
    number as a count of rows, so a list leaps by tens of rows. Collect the pixels and move row by row instead."""
    rest = {}

    def scroll(event):
        pixels = event.delta & 0xffff
        pixels -= 0x10000 if pixels >= 0x8000 else 0
        sideways = event.delta >> 16
        widget = event.widget
        total = rest.get(str(widget), 0) - pixels
        rows = int(total / ROW_PIXELS)
        rest[str(widget)] = total - rows * ROW_PIXELS
        if rows:
            widget.yview_scroll(rows, "units")
        if sideways:
            widget.xview_scroll(-sideways, "units")
        return "break"

    try:
        root.bind_class("Treeview", "<TouchpadScroll>", scroll)
    except tk.TclError:
        pass  # 이 신호가 없는 예전 Tk


def dialog_card(dialog, master):
    """The common frame of every dialog: dark title bar, surface background and one padded card. Returns the card."""
    dialog.configure(background=surface)
    master.configure(background=surface)
    dark_title_bar(dialog)
    card = ttk.Frame(master, style="Card.TFrame", padding=card_pad)
    card.pack(fill="both", expand=True)
    tk.Frame(card, width=DIALOG_WIDTH, height=1, background=surface).pack(side="bottom")  # 짧은 글이어도 좁지 않게
    def hands():
        try:
            hand_cursor(dialog)  # the buttons are added after the card
        except tk.TclError:
            pass  # the dialog was closed before it was drawn

    dialog.after_idle(hands)
    return card


def dialog_footer(dialog):
    """The button row every dialog ends with: a thin line above it, the buttons on the right. Returns the row."""
    bar = tk.Frame(dialog, background=surface, highlightthickness=0)
    tk.Frame(bar, height=1, background=line).pack(fill="x")
    row = tk.Frame(bar, background=surface)
    row.pack(fill="x", padx=card_pad[0], pady=space_3)
    bar.pack(fill="x", side="bottom")
    return row


def place_buttons(row, specs):
    """Buttons on the right of a footer row. `specs` are (text, style, command) in the order they read, left to
    right; the buttons are returned in that order. None of them takes the keyboard focus (CTL-05)."""
    made = []
    for index, (label, style, command) in enumerate(reversed(specs)):
        button = ttk.Button(row, text=label, style=style, command=command, takefocus=False)
        button.pack(side="right", padx=(space_2 if index else 0, 0))
        made.append(button)
    return made[::-1]


def checkbox_image(root, fill, border, mark=None, size=20):
    image = tk.PhotoImage(master=root, width=size + 8, height=size)  # 오른쪽 8px는 투명 여백
    image.put(border, to=(0, 0, size, size))
    image.put(fill, to=(2, 2, size - 2, size - 2))
    if mark:
        # ✓ : 짧은 획(왼쪽 위→아래)과 긴 획(아래→오른쪽 위), 두께 2px
        scale = size / 20
        points = [(round((5 + i) * scale), round((10 + i) * scale)) for i in range(4)]
        points += [(round((8 + i) * scale), round((13 - i) * scale)) for i in range(1, 8)]
        for x, y in points:
            image.put(mark, to=(x, y, x + 2, y + 2))
    return image


def app_icon(root):
    """The app icon (assets/FileTransfer.png, 512 px, transparent corners) for the window and taskbar. None if the file
    is missing. The EXE file icon is assets/FileTransfer.ico, which the build passes to PyInstaller."""
    path = Path(__file__).resolve().parents[2] / "assets" / "FileTransfer.png"
    try:
        return tk.PhotoImage(master=root, file=str(path))
    except tk.TclError:
        return None


def install(root):
    smooth_touchpad(root)
    icon = app_icon(root)
    if icon is not None:
        root.filetransfer_icon = icon  # 참조를 유지해야 사라지지 않는다
        root.iconphoto(True, icon)  # 작업 표시줄과 창 제목줄의 아이콘
    style = ttk.Style(root)
    style.theme_use("clam")
    families = {name.casefold(): name for name in font.families(root)}
    default = font.nametofont("TkDefaultFont", root).actual("family")

    def installed(*names):
        return next((families[name.casefold()] for name in names if name.casefold() in families), default)

    body = installed("Noto Sans KR", "Pretendard", "맑은 고딕", "Malgun Gothic")
    title = installed("Poppins", "Segoe UI Semibold", "Segoe UI")
    mono = installed("Consolas", "D2Coding", font.nametofont("TkFixedFont", root).actual("family"))
    specifications = {
        "font_title": (title, 17, "bold"), "font_heading": (body, 13, "bold"), "font_pane": (body, 15, "bold"),
        "font_body": (body, 11, "normal"), "font_small": (body, 10, "normal"),
        "font_number": (title, 16, "bold"), "font_mono": (mono, 10, "normal"),
        "font_bold": (body, 11, "bold"),
    }
    root.filetransfer_fonts = {}
    for name, (family, size, weight) in specifications.items():
        root.filetransfer_fonts[name] = font.Font(root, name=name, family=family, size=size, weight=weight)
    font.nametofont("TkDefaultFont", root).configure(family=body, size=10)
    root.configure(background=bg)
    dark_title_bar(root)
    root.option_add("*Menu.background", surface)
    root.option_add("*Menu.foreground", text)
    root.option_add("*TCombobox*Listbox.background", surface_inset)
    root.option_add("*TCombobox*Listbox.foreground", text)
    root.option_add("*TCombobox*Listbox.selectBackground", surface_pick)
    root.option_add("*TCombobox*Listbox.selectForeground", text)
    rowheight = max(34, root.filetransfer_fonts["font_body"].metrics("linespace") + 14)  # 시안의 목록 줄 높이 32~36px
    padding = max(space_1, (control_h - rowheight + 12) // 2)

    style.configure(".", background=surface, foreground=text, font="font_body",
                    bordercolor=ctl_border, darkcolor=surface, lightcolor=surface,
                    focuscolor=focus, troughcolor=surface_inset)
    style.configure("App.TFrame", background=bg)
    style.configure("Card.TFrame", background=surface)
    style.configure("TLabel", background=surface, foreground=text)
    style.configure("App.TLabel", background=bg)
    style.configure("Title.App.TLabel", font="font_title")
    style.configure("Bold.App.TLabel", font="font_bold")
    style.configure("CardTitle.TLabel", font="font_heading")
    style.configure("Source.CardTitle.TLabel", foreground=red_text)
    style.configure("Meta.TLabel", font="font_small", foreground=text_mute)
    style.configure("Meta.App.TLabel", font="font_small", foreground=text_mute, background=bg)
    style.configure("Sub.TLabel", foreground=text_sub)
    style.configure("Red.TLabel", foreground=red_text)
    style.configure("Red.App.TLabel", foreground=red_text)
    style.configure("TSeparator", background=line)
    style.configure("TLabelframe", background=surface, bordercolor=ctl_border)
    style.configure("TLabelframe.Label", background=surface, foreground=text, font="font_heading")

    style.configure("TButton", padding=(10, padding), borderwidth=2, relief="flat")
    for name, base, active, pressed in (
        ("TButton", secondary, secondary_hover, surface_pick),
        ("Secondary.TButton", secondary, secondary_hover, surface_pick),
        ("Ghost.TButton", secondary, secondary_hover, surface_pick),   # 취소 등: 바탕이 있는 칩으로 보인다
        ("Filter.TButton", surface, surface_hover, surface_pick),
        ("Selected.Filter.TButton", surface_pick, surface_pick, surface_hover),
        ("Crumb.TButton", bg, surface_hover, surface_pick),
        ("Primary.TButton", brand_red, primary_hover, primary_pressed),
    ):
        style.configure(name, background=base, foreground=text, bordercolor=ctl_border, focuscolor=focus)
        quiet = surface if "Filter" in name else disabled
        style.map(name, background=[("disabled", quiet), ("pressed", pressed), ("active", active)],
                  foreground=[("disabled", text_mute)],
                  bordercolor=[("focus", focus), ("disabled", ctl_border)],
                  focuscolor=[("focus", focus)])
    # 대기 중인 작업이 있을 때 아래 막대에 나오는 단추. 눈에 띄게 흰 바탕이다.
    style.configure("Queue.TButton", background=text, foreground=bg, font="font_bold", bordercolor=text)
    style.map("Queue.TButton", background=[("pressed", text_sub), ("active", text_sub)], bordercolor=[("focus", focus)])
    style.configure("Primary.TButton", font="font_bold", padding=(30, padding + 6))  # 전송 단추는 가장 크게(높이 약 44px)
    style.configure("Filter.TButton", padding=(0, 16))
    style.configure("Selected.Filter.TButton", bordercolor=filter_border)
    style.configure("Crumb.TButton", padding=(5, 2))
    # 마우스를 올리면 clam 기본 바탕(밝은 회색)이 깔려 흰 글자가 안 보인다. 라디오·머리글·스크롤바 모두 어둡게 지정한다.
    style.configure("TRadiobutton", background=surface, foreground=text, indicatorbackground=surface_inset,
                    indicatorforeground=text, focuscolor=focus)
    style.map("TRadiobutton", background=[("active", surface_hover)],
              foreground=[("disabled", text_mute), ("active", text)],
              indicatorbackground=[("selected", brand_red)], indicatorforeground=[("selected", text)])
    style.map("TScrollbar", background=[("disabled", surface), ("active", surface_pick)],
              arrowcolor=[("active", text)])
    style.layout("Segment.TRadiobutton", style.layout("Toolbutton"))
    style.configure("Segment.TRadiobutton", background=surface, foreground=text, font="font_bold",
                    padding=(11, padding), borderwidth=2)
    style.map("Segment.TRadiobutton",
              background=[("disabled", disabled), ("selected", row_selected), ("pressed", surface_pick), ("active", surface_hover)],
              foreground=[("disabled", text_mute), ("selected", text)],
              bordercolor=[("focus", focus)], focuscolor=[("focus", focus)])
    # 전송 방향 단추: 가져오기는 빨강, 보내기(상대 파일이 바뀜)는 주황. 올림·초점 규칙은 탭 단추와 같다.
    for name, chosen, letters in (("Recv.Segment.TRadiobutton", brand_red, text), ("Send.Segment.TRadiobutton", warn, bg)):
        style.map(name, background=[("disabled", "selected", chosen), ("disabled", disabled), ("selected", chosen),
                                    ("pressed", surface_pick), ("active", surface_hover)],
                  foreground=[("disabled", "selected", letters), ("disabled", text_mute), ("selected", letters)],
                  bordercolor=[("focus", focus)], focuscolor=[("focus", focus)])
    # 사이드바 메뉴(일반 전송 · 시퀀스 · 영상 · 어셋 · 애니데이터)와 아래의 전송 이력 단추
    style.layout("Nav.TRadiobutton", style.layout("Toolbutton"))
    for name in ("Nav.TRadiobutton", "Nav.TButton"):
        style.configure(name, background=bg, foreground="#d4d4d8", font="font_body", padding=(14, 11), anchor="w",
                        borderwidth=0, relief="flat", bordercolor=bg, lightcolor=bg, darkcolor=bg)
    style.map("Nav.TRadiobutton",
              background=[("disabled", bg), ("selected", nav_selected), ("pressed", surface_pick), ("active", surface_hover)],
              foreground=[("disabled", text_mute), ("selected", text), ("active", text)],
              font=[("selected", "font_bold")], bordercolor=[("focus", focus)], focuscolor=[("focus", focus)])
    style.map("Nav.TButton", background=[("disabled", bg), ("pressed", surface_pick), ("active", surface_hover)],
              foreground=[("disabled", text_mute), ("active", text)], bordercolor=[("focus", focus)], focuscolor=[("focus", focus)])
    # 가져오기 · 보내기 단추는 시안대로 조금 더 넓게
    for name in ("Recv.Segment.TRadiobutton", "Send.Segment.TRadiobutton"):
        style.configure(name, padding=(18, padding + 3))
    style.configure("Warn.App.TLabel", foreground=warn, background=bg, font="font_bold")
    style.configure("Warn.CardTitle.TLabel", foreground=warn, font="font_heading")
    style.configure("Send.Primary.TButton", background=warn, foreground=bg)
    style.map("Send.Primary.TButton", background=[("disabled", disabled), ("pressed", "#d9913f"), ("active", "#f6bd7d")],
              foreground=[("disabled", text_mute), ("active", bg)])
    # 체크박스: 꺼짐은 빈 칸, 켜짐은 빨간 칸 + 흰 ✓ (X로 보이면 '끔'과 헷갈린다)
    root.filetransfer_images = [
        checkbox_image(root, fill, border, mark)
        for fill, border, mark in (
            (surface_inset, checkbox_border, None), (brand_red, brand_red, text),
            (surface_inset, focus, None), (brand_red, focus, text),
            (disabled, disabled, None), (disabled, disabled, text_mute),
        )
    ]
    off, on, off_focus, on_focus, off_disabled, on_disabled = root.filetransfer_images
    style.element_create("Box.indicator", "image", off,
                         ("disabled", "selected", on_disabled), ("disabled", off_disabled),
                         ("focus", "selected", on_focus), ("focus", off_focus), ("selected", on))
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Box.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})])
    style.configure("TCheckbutton", background=surface, foreground=text, padding=(0, space_1))
    style.map("TCheckbutton", background=[("active", surface_hover)],
              foreground=[("disabled", text_mute)])

    for name in ("TEntry", "TCombobox"):
        style.configure(name, fieldbackground=surface_inset, foreground=text, borderwidth=2,
                        insertcolor=text, arrowcolor=text, padding=(space_2, padding))
        style.map(name, bordercolor=[("focus", focus)], fieldbackground=[("readonly", surface_inset)],
                  foreground=[("disabled", text_mute)], selectbackground=[("focus", surface_pick)],
                  selectforeground=[("focus", text)])
    style.configure("Path.TEntry", font="font_body")
    # 틀린 칸: 빨간 테두리(칸 아래 안내 글이 무엇이 틀렸는지 말한다). 고치기 시작하면 원래대로 돌아온다.
    style.configure("Error.TEntry", bordercolor=red_text, lightcolor=red_text, darkcolor=red_text)
    style.map("Error.TEntry", bordercolor=[("focus", red_text)])

    for name, selected in (("Files.Treeview", row_selected), ("Results.Treeview", surface_pick)):
        style.configure(name, background=surface, fieldbackground=surface, foreground=text,
                        rowheight=rowheight, indent=indent, borderwidth=2, relief="flat")
        style.map(name, background=[("selected", selected)], foreground=[("selected", text)],
                  bordercolor=[("focus", focus)], focuscolor=[("focus", focus)])
        style.configure(f"{name}.Heading", background=surface, foreground=text_mute,
                        font="font_small", relief="flat", bordercolor=ctl_border, padding=(space_1, space_1))
        style.map(f"{name}.Heading", background=[("pressed", surface_pick), ("active", surface_hover)],
                  foreground=[("active", text)])
    for key, accent, tint in offices.values():
        style.configure(f"{key}.Title.App.TLabel", foreground=accent)
        style.configure(f"{key}.Office.App.TLabel", foreground=accent, background=bg, font="font_bold")
        style.configure(f"{key}.Card.TFrame", background=tint)
        for base in ("CardTitle.TLabel", "Source.CardTitle.TLabel", "Warn.CardTitle.TLabel", "Meta.TLabel"):
            style.configure(f"{key}.{base}", background=tint)
        style.configure(f"{key}.TCheckbutton", background=tint)
        style.configure(f"{key}.Ghost.TButton", background=tint)
        style.configure(f"{key}.Files.Treeview", background=tint, fieldbackground=tint)
        style.configure(f"{key}.Files.Treeview.Heading", background=tint)
        head = pane_colors[key][1]
        style.configure(f"{key}.Head.TFrame", background=head)
        style.configure(f"{key}.Head.Pane.TLabel", background=head, foreground=accent, font="font_pane")
        style.configure(f"{key}.Head.Warn.Pane.TLabel", background=head, foreground=accent, font="font_pane")
        style.configure(f"{key}.Head.Meta.TLabel", background=head, foreground=text_sub, font="font_small")
        style.map(f"{key}.Files.Treeview.Heading", background=[("pressed", surface_pick), ("active", surface_hover)],
                  foreground=[("active", text)])
    # 진행 중은 빨강, 끝나면 초록(빨강은 가져오기 단추의 색이라 "끝남"이 오류처럼 보이지 않게 한다)
    for name, color in (("Red", brand_red), ("Green", ok)):
        style.configure(f"{name}.Horizontal.TProgressbar", thickness=16, background=color,
                        troughcolor=surface_pick, lightcolor=color, darkcolor=color, bordercolor=surface_pick)
    # 결과·로그를 펼쳤을 때 목록과의 경계 막대: 눈에 잘 띄고 잡기 쉽게 굵게(끄는 동안은 선만 움직이고 놓을 때 배치한다)
    style.configure("Vertical.TPanedwindow", background=bg, sashwidth=14)
    style.configure("Sash", sashthickness=14, gripcount=9, background=ctl_border)
    style.configure("App.TCheckbutton", background=bg, foreground=text, padding=(0, space_1))
    style.map("App.TCheckbutton", background=[("active", surface_hover)], foreground=[("disabled", text_mute)])


def autohide(scrollbar):
    """Show a grid-managed scrollbar only while its content overflows."""
    def update(first, last):
        scrollbar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.grid_remove()
        else:
            scrollbar.grid()
    return update


def scrolled_text(parent, height, wrap="word", horizontal=False):
    """Read-only text with scrollbars that appear only when needed. Returns (frame, text)."""
    frame = ttk.Frame(parent, style="Card.TFrame")
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    widget = tk.Text(frame, height=height, state="disabled", **{**text_options("font_body"), "wrap": wrap})
    widget.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
    vertical.grid(row=0, column=1, sticky="ns")
    widget.configure(yscrollcommand=autohide(vertical))
    if horizontal:
        across = ttk.Scrollbar(frame, orient="horizontal", command=widget.xview)
        across.grid(row=1, column=0, sticky="ew")
        widget.configure(xscrollcommand=autohide(across))
    return frame, widget


def text_options(font_name="font_body"):
    return dict(font=font_name, background=surface_inset, foreground=text, insertbackground=text,
                selectbackground=surface_pick, selectforeground=text, relief="flat", borderwidth=0,
                highlightbackground=ctl_border, highlightcolor=focus, highlightthickness=2,
                padx=space_2, pady=space_1, spacing1=2, spacing3=2, wrap="word")
