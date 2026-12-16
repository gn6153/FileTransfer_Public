"""Sequence sync, video sync and asset screens: project -> episode -> cuts (or videos) -> import,
or project -> category -> every asset compared -> import. Animation data (lay, anm) is chosen by episode and cut
and compared like assets. In the send direction (video, animation data) this PC's drive is browsed and is the source.

It replaces only the middle of the main window (path bar and the two file lists). The progress bar, results,
log and every confirmation dialog are the main window's own.
"""
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
import tkinter as tk
from tkinter import ttk

from .. import sequence_sync as sync
from ..sequence import below_old
from ..remote_site import PeerWaiting, WaitCancelled
from . import theme
from .keyboard import CellTip, Tooltip, cell_text, hover_rows, list_menu, truncated
from .local import compare_label, comparison, display_size as human

COLUMNS = ("#0", "src_time", "src_size", "dst_time", "dst_size", "compare", "size")  # 컷 목록과 영상 목록이 같은 열을 쓴다
MAX_FRAME_ROWS = 3000  # 한 컷을 펼칠 때 그리는 프레임 줄 수. 다른 프레임을 먼저 보여 준다.


def stamp_ns(nanoseconds):
    """Same format as the main lists (2026-12-08 17:42:11); "—" where there is nothing to show."""
    if not nanoseconds:
        return "—"
    return datetime.fromtimestamp(nanoseconds // 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")


def stamp(state):
    return "—" if state is None else stamp_ns(state.modified_ns)


def frame_columns(frame, source_office, my_office):
    """(comparison text, row tag) for one frame or video, worded exactly like the main comparison column."""
    status = frame.status
    if status == "new":
        return f"● {my_office}에 없음", "cmp_missing"
    if status == "extra":
        return f"● {source_office}에 없음", "target_only"
    if status == "same":
        return "같음", ""
    if status == "kept":
        return f"같음 · {my_office} 날짜만 최신", ""
    gwangju, seoul = (frame.source, frame.target) if source_office == "광주" else (frame.target, frame.source)
    return compare_label(comparison(gwangju, seoul), source_office)


def frame_cells(frame, compare):
    """The columns after the name for one frame: both offices' time and size, comparison, size to take."""
    take = human(frame.source.size) if frame.status in ("new", "changed") else ""
    return (stamp(frame.source), "—" if frame.source is None else human(frame.source.size),
            stamp(frame.target), "—" if frame.target is None else human(frame.target.size), compare, take)


def cut_comparison(info, source_office, my_office):
    """(comparison text, row tag) for a cut: how many frames are in each state, in the words used for one frame."""
    if info.target_count is None:
        return f"● {my_office}에 없음", "cmp_missing"
    parts = []
    if info.new:
        parts.append(f"● {my_office}에 없음 {info.new:,}")
    if info.newer:
        parts.append(f"▲ {source_office} 최신 {info.newer:,}")
    if info.older:
        parts.append(f"▼ {my_office} 최신 {info.older:,}")
    if info.same_time:
        parts.append(f"△ 수정 시각 같음 · 크기 다름 {info.same_time:,}")
    if info.extra:
        parts.append(f"● {source_office}에 없음 {info.extra:,}")
    if info.kept:
        parts.append(f"같음({my_office} 날짜만 최신) {info.kept:,}")
    tag = ""
    if info.new:
        tag = "cmp_missing"
    elif info.newer:
        tag = "cmp_newer"   # 원본이 더 최신인 프레임이 있으면 호박색(없는 프레임이 있으면 빨강이 우선)
    elif info.extra and not (info.newer or info.older or info.same_time):
        tag = "target_only"
    return " · ".join(parts) or "같음", tag


class SequenceView:
    def __init__(self, app, parent, site, kind, sending=False):
        self.app, self.site = app, site
        self.sending = sending
        self.names = sync.LocalDrive(site.local_root) if sending else site   # 폴더를 고를 때 보는 쪽(원본)
        self.source_office, self.target_office = ((site.my_office, site.office) if sending
                                                  else (site.office, site.my_office))
        self.take_word = "보낼" if sending else "가져올"
        self.kind = kind  # "render": 시퀀스 동기화 탭, "edit": 영상 동기화 탭, "asset": 어셋 탭, "shot": 애니데이터 탭
        self.deep = kind in ("asset", "shot")   # 하위 폴더까지 파일을 비교하고, 받을 폴더 범위를 고르는 탭
        self.single_files = None
        self.assets = []   # 어셋: (이름, 상대 파일 또는 None(미확인), 내 파일 또는 None)
        # 방식별로 읽은 결과, 지금 보이는 방식. 애니데이터는 항목이 어셋이 아니라 컷이다.
        self.asset_reads, self.shown_option = {}, "layanm" if kind == "shot" else "anim"
        self.sort = None
        self.key = theme.offices[self.source_office][0]
        self.project = self.episode = None
        self.step = "project"
        self.infos = []
        self.videos = []
        self.frame = ttk.Frame(parent, style=f"{self.key}.Card.TFrame", padding=theme.card_pad)
        top = ttk.Frame(self.frame, style=f"{self.key}.Card.TFrame")
        top.pack(fill="x", pady=(0, theme.space_2))
        self.refresh_button = ttk.Button(top, text="⟳ 새로고침", style=f"{self.key}.Ghost.TButton", command=self.reload)
        self.refresh_button.pack(side="right")
        Tooltip(self.refresh_button, "지금 보는 목록 새로고침 · F5")
        self.show_old = tk.BooleanVar(master=self.frame)
        self.read_old = False   # 지금 가진 비교 결과가 _old까지 읽은 것인지
        self.old_button = ttk.Checkbutton(top, text="_old 보기", variable=self.show_old,
                                          style=f"{self.key}.TCheckbutton", command=self.toggle_old)
        self.old_button.pack(side="right", padx=theme.space_3)
        Tooltip(self.old_button, "지난 자료(_old 폴더)도 보여 줍니다. 전체 선택·통째 가져오기에는 들어가지 않습니다.")
        self.crumbs = ttk.Frame(top, style=f"{self.key}.Card.TFrame")
        self.crumbs.pack(side="left", fill="x")
        self.summary = ttk.Label(self.frame, text="", style=f"{self.key}.Meta.TLabel")
        self.summary.pack(side="bottom", fill="x", pady=(theme.space_2, 0))  # 본문이 줄어도 안내 줄은 가려지지 않게 먼저 자리를 잡는다
        self.body = ttk.Frame(self.frame, style=f"{self.key}.Card.TFrame")
        self.body.pack(fill="both", expand=True)
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)
        self.pages = {}
        self.build_list("project", "프로젝트를 고르세요",
                        "광주·서울 S:\\ 에서 shots, editorial, assets 폴더가 있는 프로젝트만 보입니다.")
        if kind == "asset":
            self.build_list("episode", "구분을 고르세요", "assets\\<구분>\\<어셋> · chr / env / prp / etc / ui")
        elif kind == "shot":
            self.build_list("episode", "에피소드를 고르세요", "shots\\<에피소드>\\<컷>\\lay · anm 아래 전부")
        else:
            self.build_list("episode", "에피소드를 고르세요" if kind == "render" else "폴더를 고르세요",
                            "shots\\<에피소드>\\<컷>\\lgt\\pub\\nuke\\png 의 이미지" if kind == "render"
                            else "editorial\\mov 의 폴더 · epi_ 는 04_render, 그 밖의 폴더는 바로 안의 mp4 · mov (하위 폴더 제외)")
        self.build_items()
        self.loaded = False

    # -- 화면 조각 -----------------------------------------------------------
    def tree(self, parent, columns, headings, widths, height=8, selectmode="browse"):
        table = ttk.Frame(parent, style=f"{self.key}.Card.TFrame")
        tree = ttk.Treeview(table, columns=columns, show="tree headings" if headings else "tree",
                            selectmode=selectmode, height=height, style=f"{self.key}.Files.Treeview")
        scroll = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=theme.autohide(scroll))
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        tree.column("#0", width=widths[0], minwidth=100, stretch=not headings, anchor="w")
        tree.heading("#0", text=headings[0] if headings else "", anchor="w")
        for column, label, width in zip(columns, headings[1:] if headings else (), widths[1:]):
            tree.heading(column, text=label, anchor="w")
            tree.column(column, width=width, minwidth=60, stretch=column == columns[-1], anchor="w")
        tree.tag_configure("cmp_missing", foreground=theme.red_text)
        tree.tag_configure("cmp_newer", foreground=theme.warn)
        tree.tag_configure("target_only", foreground=theme.red_soft)
        tree.tag_configure("muted", foreground=theme.text_mute)
        hover_rows(tree, theme.surface_pick)
        CellTip(tree, lambda row, column: cell_text(tree, row, column) if truncated(tree, row, column) else None)
        return table, tree

    def build_list(self, name, title, hint):
        page = ttk.Frame(self.body, style=f"{self.key}.Card.TFrame")
        ttk.Label(page, text=title, style=f"{self.key}.CardTitle.TLabel").pack(anchor="w")
        if hint:
            ttk.Label(page, text=hint, style=f"{self.key}.Meta.TLabel").pack(anchor="w", pady=(0, theme.space_1))
        table, tree = self.tree(page, (), None, (300,))
        table.pack(fill="both", expand=True, pady=(theme.space_1, 0))
        tree.bind("<Double-1>", lambda event, n=name: self.pick(n))
        tree.bind("<Return>", lambda event, n=name: self.pick(n))
        tree.bind("<Button-3>", lambda event, n=name: self.show_menu(n, event))
        self.pages[name] = (page, tree)

    def build_items(self):
        page = ttk.Frame(self.body, style=f"{self.key}.Card.TFrame")
        bar = ttk.Frame(page, style=f"{self.key}.Card.TFrame")
        bar.pack(fill="x")
        self.items_title = ttk.Label(bar, text="", style=f"{self.key}.CardTitle.TLabel")
        self.items_title.pack(side="left")
        self.only_diff = tk.BooleanVar(master=page)
        verb = self.take_word
        self.only_diff_button = ttk.Checkbutton(bar, text=f"{verb} 항목만 보기", variable=self.only_diff,
                                                style=f"{self.key}.TCheckbutton", command=self.draw_items)
        self.only_diff_button.pack(side="right")
        self.clear_button = ttk.Button(bar, text="선택 해제", style=f"{self.key}.Ghost.TButton",
                                       command=lambda: self.items.selection_set(()))
        self.clear_button.pack(side="right", padx=theme.space_2)
        self.pick_diff_button = ttk.Button(bar, text=f"{verb} 항목 전체 선택", style=f"{self.key}.Ghost.TButton",
                                           command=self.select_different)
        self.pick_diff_button.pack(side="right")
        self.option_buttons = []
        if self.deep:
            self.compare_button = ttk.Button(bar, text=f"선택한 {self.word()} 다시 비교", style=f"{self.key}.Ghost.TButton",
                                             command=self.compare_selected)
            self.compare_button.pack(side="right", padx=(0, theme.space_2))
            self.option = tk.StringVar(master=page, value=self.shown_option)
            row = ttk.Frame(page, style=f"{self.key}.Card.TFrame")
            row.pack(fill="x", pady=(theme.space_1, 0))
            choices = ((("anim", "애니용"), ("image", "이미지")) if self.kind == "asset"
                       else (("layanm", "lay + anm"), ("lay", "lay"), ("anm", "anm")))
            ttk.Label(row, text=f"{self.take_word} 범위",
                      style=f"{self.key}.Meta.TLabel").pack(side="left", padx=(0, theme.space_2))
            for value, text in choices:
                button = ttk.Radiobutton(row, text=text, value=value, variable=self.option,
                                         style="Segment.TRadiobutton", command=self.change_option)
                button.pack(side="left")
                self.option_buttons.append(button)
            self.option_note = ttk.Label(row, text="", style=f"{self.key}.Meta.TLabel")
            self.option_note.pack(side="left", padx=(theme.space_3, 0))
        table, self.items = self.tree(page, COLUMNS[1:], ("이름", "수정일", "크기", "수정일", "크기", "비교",
                                                          f"{self.take_word} 용량"),
                                      # 애니데이터의 파일 줄은 lay/anm부터의 경로라 길다.
                                      (330 if self.kind == "shot" else 215, 150, 120, 150, 120,
                                       200 if self.kind == "shot" else 300, 100), height=10, selectmode="extended")
        # 남는 폭은 비교 열만 받는다(일반 전송 목록과 같은 규칙).
        self.items.column("compare", stretch=True)
        self.items.column("size", stretch=False)
        table.pack(fill="both", expand=True, pady=(theme.space_1, 0))
        for column in COLUMNS:
            self.items.heading(column, command=lambda value=column: self.sort_by(value))
        if self.kind != "edit":
            ttk.Label(page, text={"render": "▶ 컷을 펼치면 프레임별로 무엇이 다른지 보입니다.",
                                  "asset": "▶ 어셋을 펼치면 파일별로 무엇이 다른지 보입니다.",
                                  "shot": "▶ 컷을 펼치면 파일별로 무엇이 다른지 보입니다."}[self.kind],
                      style=f"{self.key}.Meta.TLabel").pack(anchor="w")
        self.items.bind("<<TreeviewSelect>>", lambda event: self.update_summary())
        self.items.bind("<<TreeviewOpen>>", self.open_cut)
        self.items.bind("<Button-3>", lambda event: self.show_menu("items", event))
        self.filled = set()
        self.pages["items"] = (page, None)

    # -- 단계 이동 -----------------------------------------------------------
    def show(self, step):
        self.step = step
        for name, (page, _) in self.pages.items():
            if name == step:
                page.grid(row=0, column=0, sticky="nsew")
            else:
                page.grid_forget()
        for child in self.crumbs.winfo_children():
            child.destroy()
        trail = [("project", "프로젝트")]
        if self.project:
            trail.append(("episode", self.project))
        if self.episode:
            trail.append(("items", self.episode))
        for index, (name, text) in enumerate(trail):
            if index:
                ttk.Label(self.crumbs, text="›", style=f"{self.key}.Meta.TLabel").pack(side="left")
            ttk.Button(self.crumbs, text=text, style="Crumb.TButton",
                       command=lambda value=name: self.go(value)).pack(side="left")
        self.update_summary()
        self.app.sync_failed_items()  # 다시 받기 대상은 지금 보는 에피소드의 저장된 남은 항목

    def go(self, step):
        if self.app.refuse("다른 목록으로 이동"):
            return
        if step == "project":
            self.project = self.episode = None
        elif step == "episode":
            self.episode = None
        self.show(step)

    def place(self, step, row):
        """Where a row of this screen is, as a path from the work drive."""
        if row.endswith(("/:placeholder", "/:more")):
            row = row.rsplit("/", 1)[0]
        if step == "project":
            return PurePosixPath(row)
        area = {"render": ("shots",), "shot": ("shots",), "asset": ("assets",), "edit": ("editorial", "mov")}[self.kind]
        if step == "episode":
            return PurePosixPath(self.project, *area, row)
        if self.kind == "edit":
            folder = sync.video_folder(self.project, self.episode)
            return folder / row if row else folder
        if not row:
            return self.base()
        name, _, inner = row.partition("/")
        tail = sync.RENDER_TAIL if self.kind == "render" else ()
        return self.base().joinpath(name, *tail, *PurePosixPath(inner).parts)

    def show_menu(self, step, event):
        tree = self.items if step == "items" else self.pages[step][1]
        row = tree.identify_row(event.y)
        if not row and step != "items":
            return None
        where = self.place(step, row)
        root = str(self.site.root_text or self.site.office) if not self.sending else str(self.site.local_root)
        shown = str(PureWindowsPath(root, *where.parts))
        return list_menu(tree, event, self.site.local_root.joinpath(*where.parts), self.sending, shown)

    def note(self, text):
        self.summary.configure(text=text)

    def toggle_old(self):
        """Hiding only redraws what is here; showing reads again when _old was not read."""
        if self.app.busy or self.app.waiting:
            self.show_old.set(not self.show_old.get())
            return
        if self.step == "items" and self.deep:
            if self.show_old.get() and not self.read_old:
                if not self.read_items():
                    self.show_old.set(False)
                    return
            else:
                self.build_infos()
                self.draw_items()
            return
        if self.step != "items":
            self.reload()

    def run(self, task, text, stoppable=False):
        """Run a slow read of the other office; returns None when it cannot be read right now."""
        try:
            if stoppable:
                self.app.deep_stop.clear()
                return self.app.scan_with_stop(task, text)
            return self.app.wait_for_remote(task, text)
        except WaitCancelled:
            self.note("조회를 취소했습니다.")
        except PeerWaiting:
            self.note(f"{self.site.office} 연결 대기 중 · {self.site.office} 앱이 실행되면 다시 열어 주세요.")
        except (OSError, ValueError) as error:
            self.note(f"조회하지 못했습니다. {error}")
        return None

    def open(self):
        self.show(self.step)
        if self.loaded:
            return
        old = self.show_old.get()
        names = self.run(lambda: sync.project_list(self.names, old), f"{self.source_office} 프로젝트 확인 중…")
        if names is None:
            return
        self.loaded = True
        self.fill("project", names)

    def fill(self, name, names):
        tree = self.pages[name][1]
        chosen = next((item for item in tree.selection() if item in names), None)
        tree.delete(*tree.get_children())
        for item in names:
            tree.insert("", "end", iid=item, text=item)
        if names:
            tree.selection_set(chosen or names[0])
            tree.see(chosen or names[0])
            tree.focus_set()
        self.note("" if names else "표시할 항목이 없습니다.")

    def pick(self, name):
        tree = self.pages[name][1]
        if not tree.selection() or self.app.refuse("다른 목록으로 이동"):
            return
        value = tree.selection()[0]
        if name == "project":
            self.choose_project(value)
        elif self.kind == "asset":
            self.choose_category(value)
        else:
            self.choose_episode(value)

    def episodes(self, project):
        """The second list of this tab: episodes, or the asset categories."""
        if self.kind == "asset":
            return self.run(lambda: sync.category_list(self.site, project), f"{self.site.office} 어셋 구분 확인 중…")
        kind, old = "render" if self.kind == "shot" else self.kind, self.show_old.get()
        return self.run(lambda: sync.episode_list(self.names, project, kind, old),
                        f"{self.source_office} 에피소드 확인 중…")

    def choose_project(self, project):
        self.site.forget()  # 고를 때마다 상대 폴더를 새로 읽는다
        names = self.episodes(project)
        if names is None:
            return
        self.project, self.episode = project, None
        self.fill("episode", names)
        self.show("episode")

    def choose_category(self, category):
        """Open a category: every asset in it is listed and compared with this PC."""
        self.app.set_failed_items(())
        self.episode = category
        if not self.read_items():
            self.episode = None
            return
        self.show("items")
        self.app.sync_failed_items()

    def compare_all(self, category, names=None):
        """Read the asset names and their files. It can take a while, so it can be stopped part way."""
        old, option = self.show_old.get(), self.option.get()

        listing = sync.cut_list if self.kind == "shot" else sync.asset_list
        word = self.word()

        def task():
            wanted = listing(self.names, self.project, category, old) if names is None else names
            return sync.compare_assets(
                self.site, self.site.local_root, self.project, category, wanted,
                lambda done, total: self.app.note_progress(f"{word} 비교 중… {done:,}/{total:,} (확인 중단 가능)"),
                self.app.deep_stop, old, option)

        data = self.run(task, f"{category} {word} 비교 중… (확인 중단 가능)", stoppable=True)
        if data is not None and names is None:
            self.read_old = old
        if data is not None and self.sending:
            data = sync.swap_rows(data)
        return data

    def compare_selected(self):
        names = self.selected()
        if not names or self.app.refuse(f"{self.word()} 비교를 시작"):
            return
        self.site.forget()
        data = self.compare_all(self.episode, names)
        if data is None:
            return
        read = {row[0]: row for row in data if row[1] is not None}
        self.assets = [read.get(row[0], row) for row in self.assets]
        self.asset_reads[self.shown_option] = (self.assets, self.read_old)
        self.build_infos()
        self.draw_items()

    def choose_episode(self, value):
        self.app.set_failed_items(())  # 저장된 남은 항목이 없으면(저장 불가) 이전 전송의 재시도 목록은 버린다
        self.episode = value
        if not self.read_items():
            self.episode = None
            return
        self.show("items")
        self.app.sync_failed_items()  # 저장된 남은 항목 가운데 이 에피소드의 것이 다시 받기 대상이다

    def read_items(self):
        """Read the chosen episode from the other office and compare it. False when it cannot be read now."""
        episode = self.episode
        self.site.forget()
        if self.kind == "render":
            old = self.show_old.get()  # 화면 값은 화면 쪽에서 읽어 작업에 넘긴다
            task = lambda: self.collect_render(episode, old)
        elif self.deep:
            task = None
        else:
            task = lambda: sync.compare_edit(self.site, self.site.local_root, self.project, episode, self.progress,
                                             self.sending)
        data = (self.compare_all(episode) if self.deep
                else self.run(task, f"{episode} {'컷' if self.kind == 'render' else '영상'} 비교 중…"))
        if data is None:
            return False
        if self.kind == "render":
            self.infos = data
        elif self.deep:
            self.assets, self.shown_option = data, self.option.get()
            self.asset_reads = {self.shown_option: (data, self.read_old)}  # 새로 읽었으니 다른 방식은 다시 읽는다
            self.build_infos()
        else:
            self.videos = data
        self.draw_items()
        return True

    def reload(self):
        """Read the list on screen again. Only on the user's click or F5; selection and open cuts are kept."""
        if self.app.busy or self.app.waiting:
            return
        if self.step == "items" and self.episode:
            if self.read_items():
                self.update_summary()
            return
        self.site.forget()
        if self.step == "episode" and self.project:
            names = self.episodes(self.project)
            if names is not None:
                self.fill("episode", names)
            return
        old = self.show_old.get()
        names = self.run(lambda: sync.project_list(self.names, old), f"{self.source_office} 프로젝트 확인 중…")
        if names is not None:
            self.loaded = True
            self.fill("project", names)

    def refresh(self):
        """After an import, compare again with this PC's folders only. The other office is not asked again
        (open the episode again to read it fresh), so a finished copy adds no NAS requests."""
        if self.step != "items" or not self.episode:
            return
        if self.sending:
            self.read_items()  # 바뀐 것은 상대 쪽이다. 한 번 다시 읽는다
            return
        drive = self.site.local_root
        if self.kind == "render":
            self.infos = sync.recompare_render(drive, self.project, self.episode, self.infos)
        elif self.deep:
            self.assets = sync.recompare_assets(drive, self.project, self.episode, self.assets, self.read_old,
                                                self.shown_option)
            self.asset_reads[self.shown_option] = (self.assets, self.read_old)
            self.build_infos()
        else:
            self.videos = sync.recompare_edit(drive, self.project, self.episode, self.videos)
        self.draw_items()

    def progress(self, count):
        self.app.note_progress(f"비교 중… {count:,}개 확인")

    def collect_render(self, episode, old):
        cuts = sync.cut_list(self.site, self.project, episode, old)
        return sync.compare_render(self.site, self.site.local_root, self.project, episode, cuts, self.progress)

    def build_infos(self):
        option = self.option.get()
        show = self.show_old.get()
        self.infos = [sync.asset_info(name, source, target, option, show) for name, source, target in self.assets]
        self.option_note.configure(text={"anim": "rig_engine_v000 .ma 파일 + sur\\pub\\tex\\proxy",
                                         "image": "sur\\pub\\_image 폴더 전체",
                                         "layanm": "컷 폴더의 lay, anm 아래 전부",
                                         "lay": "컷 폴더의 lay 아래 전부",
                                         "anm": "컷 폴더의 anm 아래 전부"}[option])

    def chosen_range(self):
        """The words of the chosen range, for the confirmation window."""
        return {"anim": "애니용 (rig .ma + sur\\pub\\tex\\proxy)", "image": "이미지 (sur\\pub\\_image)",
                "layanm": "lay + anm", "lay": "lay", "anm": "anm"}[self.option.get()]

    def word(self):
        """What one row of the item list is."""
        return {"render": "컷", "edit": "영상", "asset": "어셋", "shot": "컷"}[self.kind]

    def change_option(self):
        """Each way reads only its own folders: the first switch reads the other office, later ones do not."""
        option = self.option.get()
        if option == self.shown_option:
            return
        if self.app.busy or self.app.waiting:
            self.option.set(self.shown_option)
            return
        cached = self.asset_reads.get(option)
        if cached is None or self.sending or (self.show_old.get() and not cached[1]):
            self.site.forget()
            data = self.compare_all(self.episode)
            if data is None:
                self.option.set(self.shown_option)
                return
        else:
            rows, self.read_old = cached
            data = sync.recompare_assets(self.site.local_root, self.project, self.episode, rows, self.read_old, option)
        self.assets, self.shown_option = data, option
        self.asset_reads[option] = (data, self.read_old)
        self.build_infos()
        self.draw_items()

    def unchecked(self, name):
        return any(row[0] == name and row[1] is None for row in self.assets)

    def nothing_to_take(self, info):
        """An asset that was checked and has no file of the chosen range on the other side."""
        return self.deep and not info.source_count and not self.unchecked(info.name)

    def compared(self, info):
        """(comparison text, row tag) of a cut or an asset."""
        if self.deep and self.unchecked(info.name):
            return f"확인하지 않음 · '선택한 {self.word()} 다시 비교'", ""
        if self.deep and not info.source_count:
            return f"{self.take_word} 파일 없음", "muted"
        compare, tag = cut_comparison(info, self.source_office, self.target_office)
        if self.kind == "asset" and self.option.get() == "anim" and not sync.has_rig(info):
            return f"! rig 파일 없음 · {compare}", "cmp_missing"
        return compare, tag

    # -- 목록 ----------------------------------------------------------------
    def draw_items(self):
        tree = self.items
        keep = set(tree.selection())
        opened = {name for name in self.filled if tree.exists(name) and tree.item(name, "open")}
        tree.delete(*tree.get_children())
        self.filled = set()
        only = self.only_diff.get()
        render = self.kind != "edit"  # 컷과 어셋은 파일 묶음 한 줄
        word = self.word()
        self.items_title.configure(text=f"{word} 선택 · {self.episode}" if self.episode else "")
        self.show_headings()
        rows = []  # (iid, {column: sort value}, row tag, values, has frames)
        theirs, mine = self.source_office, self.target_office
        if render:
            for info in self.infos:
                if only and (info.status == "same" or self.nothing_to_take(info)):
                    continue
                compare, tag = self.compared(info)
                size = info.bytes_to_copy if info.status != "same" else 0
                has_mine = info.target_count is not None
                keys = {"src_time": info.source_latest_ns, "src_size": info.total_bytes,
                        "dst_time": info.target_latest_ns if has_mine else -1,
                        "dst_size": info.target_bytes if has_mine else -1, "compare": compare, "size": size}
                values = (stamp_ns(info.source_latest_ns),
                          "—" if self.deep and not info.source_count
                          else f"{info.source_count:,}개 · {human(info.total_bytes)}",
                          stamp_ns(info.target_latest_ns) if has_mine else "—",
                          f"{info.target_count:,}개 · {human(info.target_bytes)}"
                          if has_mine and (info.target_count or not self.deep) else "—",
                          compare, human(size) if info.status != "same" and not self.nothing_to_take(info) else "")
                rows.append((info.name, keys, tag, values, bool(info.frames)))
        else:
            for name, source, status, target in self.videos:
                if only and status in ("same", "kept"):
                    continue
                frame = sync.Frame(name, source, target)
                compare, tag = frame_columns(frame, theirs, mine)
                size = source.size if status not in ("same", "kept") else 0
                keys = {"src_time": source.modified_ns, "src_size": source.size,
                        "dst_time": -1 if target is None else target.modified_ns,
                        "dst_size": -1 if target is None else target.size, "compare": compare, "size": size}
                rows.append((name, keys, tag, frame_cells(frame, compare), False))
        if self.sort is not None:
            column, descending = self.sort
            rows.sort(key=lambda row: row[0].casefold())
            rows.sort(key=lambda row: row[0].casefold() if column == "#0" else row[1][column], reverse=descending)
        for name, _, tag, values, has_frames in rows:
            tree.insert("", "end", iid=name, text=name, tags=(tag,) if tag else (), values=values)
            if has_frames:
                tree.insert(name, "end", iid=f"{name}/:placeholder", text="")
        for name in opened:
            if tree.exists(name):
                self.fill_frames(name)
                tree.item(name, open=True)
        present = [name for name in keep if tree.exists(name)]
        if present:
            tree.selection_set(*present)
        self.update_summary()

    def show_headings(self):
        first = "파일" if self.kind == "edit" else self.word()
        theirs, mine = self.source_office, self.target_office
        for column, label in zip(COLUMNS, (first, f"{theirs} 수정일", f"{theirs} 크기", f"{mine} 수정일", f"{mine} 크기",
                                           "비교", f"{self.take_word} 용량")):
            if self.sort is not None and self.sort[0] == column:
                label += " ▼" if self.sort[1] else " ▲"
            self.items.heading(column, text=label)

    def sort_by(self, column):
        descending = self.sort is not None and self.sort[0] == column and not self.sort[1]
        self.sort = (column, descending)
        self.draw_items()

    def open_cut(self, event=None):
        if self.kind == "edit":
            return
        name = self.items.focus()
        if name and self.items.exists(name) and not self.items.parent(name):
            self.fill_frames(name)

    def fill_frames(self, name):
        """Show a cut's frames: the different ones first, then the rest, like the main lists do."""
        if name in self.filled:
            return
        info = next((item for item in self.infos if item.name == name), None)
        if info is None:
            return
        self.filled.add(name)
        tree = self.items
        tree.delete(*tree.get_children(name))
        only = self.only_diff.get()
        order = {"new": 0, "changed": 1, "extra": 2, "kept": 3, "same": 4}
        frames = sorted((frame for frame in info.frames if not (only and frame.status in ("same", "kept"))),
                        key=lambda frame: (below_old(frame.name), order[frame.status], frame.name.casefold()))
        for frame in frames[:MAX_FRAME_ROWS]:
            compare, tag = frame_columns(frame, self.source_office, self.target_office)
            if below_old(frame.name):
                tag = "muted"
            tree.insert(name, "end", iid=f"{name}/{frame.name}", text=frame.name, tags=(tag,) if tag else (),
                        values=frame_cells(frame, compare))
        if len(frames) > MAX_FRAME_ROWS:
            tree.insert(name, "end", iid=f"{name}/:more", text=f"… 외 {len(frames) - MAX_FRAME_ROWS:,}개 (같은 프레임)")

    def select_different(self):
        rows = [info.name for info in self.infos if info.status != "same" and info.source_count] \
            if self.kind != "edit" else [name for name, _, status, _ in self.videos if status not in ("same", "kept")]
        rows = [name for name in rows if self.items.exists(name)]
        self.items.selection_set(*rows)

    def chosen_files(self):
        """{cut, video or asset: None for the whole of it, else the names of its chosen files}. Choosing the row of
        a cut or asset takes all of it; choosing only file rows below it takes only those files."""
        if self.step != "items":
            return {}
        chosen = {}
        for item in self.items.selection():
            if item.endswith(("/:placeholder", "/:more")):
                continue
            owner = self.items.parent(item)
            if not owner:
                chosen[item] = None
            elif chosen.get(owner, set()) is not None:
                chosen.setdefault(owner, set()).add(item[len(owner) + 1:])
        return chosen

    def selected(self):
        """The cuts, videos or assets that have something selected."""
        return list(self.chosen_files())

    def wanted(self):
        """(cuts or assets with something to take, their frames to take, True when single files were chosen)."""
        chosen = self.chosen_files()
        infos, frames = [], {}
        for info in self.infos:
            if info.name not in chosen:
                continue
            only = chosen[info.name]
            take = [frame for frame in info.frames if frame.source is not None
                    and (not below_old(frame.name) if only is None else frame.name in only)]
            if take:
                infos.append(info)
                frames[info.name] = take
        return infos, frames, any(chosen[info.name] is not None for info in infos)

    def update_summary(self):
        if self.step != "items":
            self.app.update_sequence_button(0)
            return
        names = self.selected()
        files = None
        if self.kind != "edit":
            chosen, frames, single = self.wanted()
            differing = [frame for take in frames.values() for frame in take if frame.status in ("new", "changed")]
            size = human(sum(frame.source.size for frame in differing))
            word, unit = self.word(), "프레임" if self.kind == "render" else "파일"
            take_word, move = self.take_word, "보냅니다" if self.sending else "가져옵니다"
            if single:
                files = sum(len(take) for take in frames.values())
                text = f"선택 {unit} {files:,}개 · {take_word} {unit} 약 {len(differing):,}개 · 예상 {size} · 고른 {unit}만 {move}"
            elif chosen:
                head = f"선택 어셋 {len(chosen)}개" if self.kind == "asset" else f"선택 {len(chosen)}컷"
                text = f"{head} · {take_word} {unit} 약 {len(differing):,}개 · 예상 {size} · 이미 같은 {unit}은 건너뜁니다"
            else:
                only_there = f"{self.target_office}에만" if self.sending else "내 쪽에만"
                text = f"{word} {len(self.infos)}개 · {take_word} {word}을 선택하세요. {only_there} 있는 {unit}은 지우지 않습니다."
                if names:
                    text = (f"고른 항목에는 {self.target_office}에 보낼 {unit}이 없습니다." if self.sending
                            else f"고른 항목에는 상대에게서 가져올 {unit}이 없습니다.")
            left = sum(self.unchecked(name) for name in names) if self.deep else 0
            if left:
                text += f" · 확인하지 않은 {left}개는 빠집니다"
        else:
            chosen = [row for row in self.videos if row[0] in names]
            size = sum(state.size for _, state, status, _ in chosen if status not in ("same", "kept"))
            text = (f"선택 영상 {len(chosen)}개 · 예상 {human(size)}" if chosen
                    else f"영상 {len(self.videos)}개 · {self.take_word} 영상을 선택하세요.")
        self.note(text)
        self.app.update_sequence_button(len(chosen), files)

    def set_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        extra = (self.compare_button, *self.option_buttons) if self.deep else ()
        for widget in (self.refresh_button, self.old_button, self.only_diff_button, self.clear_button,
                       self.pick_diff_button, *extra):
            widget.configure(state=state)

    def base(self):
        if self.kind == "asset":
            return PurePosixPath(self.project, "assets", self.episode)
        if self.kind in ("render", "shot"):
            return PurePosixPath(self.project, "shots", self.episode)
        return PurePosixPath(self.project, "editorial", "mov")

    def request(self):
        """(names, only) for the plan: render imports whole cuts; edit imports chosen videos of one folder."""
        self.single_files = None   # 파일만 골랐을 때 확인 창에 보여 줄 이름
        names = self.selected()
        if self.kind != "edit":
            chosen, frames, single = self.wanted()
            if single:
                self.single_files = [frame.name for info in chosen for frame in frames[info.name]]
            if self.kind == "render" and not single:
                return [info.name for info in chosen], None  # 컷 전체: 비교 뒤에 늘어난 프레임도 받는다
            tail = sync.RENDER_TAIL if self.kind == "render" else ()
            only = {str(self.base().joinpath(info.name, *tail, frame.name))
                    for info in chosen for frame in frames[info.name]}
            return [info.name for info in chosen], only
        folder = sync.video_folder(self.project, self.episode)
        return [self.episode], {str(folder / name) for name in names}
