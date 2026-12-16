"""Sequence sync logic: list projects, episodes and cuts of the other office and compare them with this PC.

The other office is read through a RemoteSite for the work drive (area "drive"); this PC's side is the drive
folder (for example S:\\). Nothing here writes anything: planning and copying use the same approved plan,
conflict and bundle code as every other transfer.
"""
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from .remote_copy import MAX_NAMES_PER_REQUEST, fetch_manifest
from .remote_copy import STAGED_FILE
from .sequence import (
    ASSET_CATEGORIES, ASSET_TREES, EDIT_PREFIX, EDIT_TAIL, RENDER_EXT, RENDER_TAIL, RIG_TAIL, SHOT_RANGES,
    allowed_file, asset_walk, below_old, drive_page, edit_walk, extension_ok, is_old, shot_walk, without_old,
)
from .transfer import FileState, inspect_file, list_files, nothing_to_receive, same_file_metadata

ASSET_CHUNK = 20  # 한 번의 전송 계획 요청에 담는 어셋 수. 중간에 멈추고 진행을 보여 줄 수 있다.


@dataclass(frozen=True)
class Frame:
    name: str
    source: FileState | None      # the other office's file
    target: FileState | None      # this PC's file

    @property
    def status(self):
        if self.target is None:
            return "new"
        if self.source is None:
            return "extra"
        if same_file_metadata(self.source, self.target):
            return "same"
        return "kept" if nothing_to_receive(self.source, self.target) else "changed"  # kept: 내 날짜만 최신


@dataclass(frozen=True)
class CutInfo:
    name: str
    source_count: int
    target_count: int | None      # None: this PC has no such folder yet
    new: int = 0                  # frames only the other office has
    changed: int = 0              # same name, different size or time
    extra: int = 0                # frames only this PC has (never deleted)
    bytes_to_copy: int = 0
    total_bytes: int = 0
    size_diff: int = 0            # of the changed: the size differs
    time_diff: int = 0            # of the changed: only the modification time differs
    frames: tuple = ()
    source_latest_ns: int = 0     # newest modification time among the other office's frames
    target_latest_ns: int = 0     # the same on this PC (0: no frames or no folder)
    target_bytes: int = 0         # total size of this PC's frames
    newer: int = 0                # of the changed: the other office's frame is newer
    older: int = 0                # of the changed: this PC's frame is newer
    same_time: int = 0            # of the changed: same modification time, different size
    kept: int = 0                 # same size, only this PC's date is newer: nothing to receive

    @property
    def status(self):
        if self.target_count is None:
            return "miss"
        return "diff" if (self.new or self.changed) else "same"


class LocalDrive:
    """This PC's work drive listed with the same rules as the other office's, for choosing what to send."""

    def __init__(self, root):
        self.root = Path(root)

    def list_files(self, path, old=False):
        relative = Path(path).relative_to(self.root).as_posix()
        entries, after = {}, None
        while True:
            rows, after = drive_page(self.root, relative, after, old=old)
            for row in rows:
                state = inspect_file(Path(path) / row[0])
                if state is not None:
                    entries[row[0]] = state
            if not after:
                return entries


def swap_rows(rows):
    """Compared assets or cuts the other way round, for sending: (name, this PC's files, the other office's)."""
    return [row if row[1] is None else (row[0], row[2] or {}, row[1] or None) for row in rows]


def child_folders(site, parts, old=False):
    entries = site.list_files(site.root.joinpath(*parts), old=old)
    return sorted((name for name, state in entries.items() if state.directory and (old or not is_old(name))),
                  key=str.casefold)


def project_list(site, old=False):
    return child_folders(site, (), old)


def episode_list(site, project, kind, old=False):
    return child_folders(site, (project, "shots") if kind == "render" else (project, "editorial", "mov"), old)


def cut_list(site, project, episode, old=False):
    return child_folders(site, (project, "shots", episode), old)


def category_list(site, project):
    found = child_folders(site, (project, "assets"))
    return [name for name in ASSET_CATEGORIES if name in found]


def asset_list(site, project, category, old=False):
    return [name for name in child_folders(site, (project, "assets", category), old) if name.casefold() != "_trash"]


def in_range(name, option):
    """Is this path (from the asset or cut folder) part of what the chosen way of taking it covers?"""
    if option in SHOT_RANGES:
        folder, inside, _ = name.partition("/")
        return bool(inside) and (folder,) in SHOT_RANGES[option]
    if name.startswith("/".join(ASSET_TREES[option]) + "/"):
        return True
    return option == "anim" and name.startswith("/".join(RIG_TAIL) + "/")


def folder_base(project, group, option):
    """Where the compared folders are: assets/<category> for assets, shots/<episode> for animation data."""
    return (project, "shots" if option in SHOT_RANGES else "assets", group)


def local_asset(drive, base, asset, old=False, option=None):
    """This PC's files of one asset (or cut) as {path from its folder: state}, or None when it has no such folder."""
    if not Path(drive, *base, asset).is_dir():
        return None
    start = len(base) + 1
    return {"/".join(PurePosixPath(path).parts[start:]): FileState(**state)
            for path, state in (shot_walk if option in SHOT_RANGES else asset_walk)(
                Path(drive), base, asset, quick=True, old=old, option=option)}


def compare_assets(site, local_drive, project, category, assets, progress=None, stop=None, old=False,
                   option="anim"):
    """Assets of a category, or (option in SHOT_RANGES) cuts of an episode: [(asset, the other office's files, this PC's files or None)] in the given order. An asset that was not
    reached because `stop` was set is (asset, None, None)."""
    base = folder_base(project, category, option)
    rows = []
    for start in range(0, len(assets), ASSET_CHUNK):
        if stop is not None and stop.is_set():
            break
        chunk = list(assets[start:start + ASSET_CHUNK])
        manifest = fetch_manifest(site.exchange, "/".join(base), chunk, quick=True, old=old, asset_range=option)
        grouped = {}
        for path, state in manifest["entries"] if old else without_old(manifest["entries"]):
            parts = PurePosixPath(path).parts
            if parts[:3] == base and len(parts) > 4 and not in_range("/".join(parts[4:]), option):
                continue  # 상대가 예전 버전이면 sur 전체를 보낸다. 고른 방식의 것만 남긴다.
            if not state or not allowed_file(parts) or parts[:3] != base:
                raise ValueError("동기화 규칙 밖의 경로가 목록에 들어 있어 중단했습니다.")
            grouped.setdefault(parts[3], {})["/".join(parts[4:])] = FileState(**state)
        rows += [(asset, grouped.get(asset, {}), local_asset(local_drive, base, asset, old, option))
                 for asset in chunk]
        if progress is not None:
            progress(len(rows), len(assets))
    return rows + [(asset, None, None) for asset in assets[len(rows):]]


def recompare_assets(local_drive, project, category, rows, old=False, option="anim"):
    base = folder_base(project, category, option)
    return [(asset, source, None if source is None else local_asset(local_drive, base, asset, old, option))
            for asset, source, _ in rows]


def asset_info(asset, source, target, option, show_old=False):
    """One asset as the screen shows it. "anim" takes the rig file and sur/pub/tex/proxy, "image" sur/pub/_image."""
    if source is None:
        return CutInfo(asset, 0, None)  # 아직 확인하지 않은 어셋
    source = {name: state for name, state in source.items() if in_range(name, option)}
    target = None if target is None else {
        name: state for name, state in target.items() if in_range(name, option)}
    # _old 파일은 개수·상태·전체 가져오기에 넣지 않는다. 보기를 켜면 줄로만 보여 주고 직접 고를 수 있다.
    current = {name: state for name, state in source.items() if not below_old(name)}
    mine = None if target is None else {name: state for name, state in target.items() if not below_old(name)}
    info = cut_info(asset, current, mine)
    if not show_old:
        return info
    names = sorted((name for name in {*source, *(target or {})} if below_old(name)), key=str.casefold)
    past = tuple(Frame(name, source.get(name), (target or {}).get(name)) for name in names)
    return replace(info, frames=info.frames + past)


def has_rig(info):
    prefix = "/".join(RIG_TAIL) + "/"
    return any(frame.source is not None and frame.name.startswith(prefix) for frame in info.frames)


def local_files(folder, extensions):
    """The sequence files of a folder on this PC, or None when it does not exist.

    Only the same kind of files the other office lists (png / mp4, mov) are counted, so hidden or system files
    such as Thumbs.db and our own temporary files never show up as extra frames."""
    try:
        return {name: state for name, state in list_files(folder).items()
                if state.regular and not name.startswith(".") and not STAGED_FILE.fullmatch(name)
                and extension_ok(name, extensions)}
    except (FileNotFoundError, NotADirectoryError):
        return None


def group_entries(entries, base, tail):
    """Group manifest entries by their cut: {name: {file name: FileState}}."""
    grouped = {}
    for path, state in entries:
        parts = PurePosixPath(path).parts
        if not state or not allowed_file(parts) or parts[:len(base)] != tuple(base):
            raise ValueError("시퀀스 동기화 규칙 밖의 경로가 목록에 들어 있어 중단했습니다.")
        grouped.setdefault(parts[len(base)], {})[parts[-1]] = FileState(**state)
    return grouped


def compare(source, target):
    new = [name for name in source if target is None or name not in target]
    changed = [name for name, state in source.items()
               if target is not None and name in target and not nothing_to_receive(state, target[name])]
    extra = [] if target is None else [name for name in target if name not in source]
    return new, changed, extra


def cut_info(cut, source, target):
    new, changed, extra = compare(source, target)
    size_diff = sum(source[name].size != target[name].size for name in changed)
    names = sorted({*source, *(target or {})}, key=str.casefold)
    frames = tuple(Frame(name, source.get(name), (target or {}).get(name)) for name in names)
    # Only numbers already read for the comparison are added up here: nothing is asked of the NAS or the disk again.
    newer = sum(source[name].modified_ns > target[name].modified_ns for name in changed)
    older = sum(source[name].modified_ns < target[name].modified_ns for name in changed)
    mine = (target or {}).values()
    return CutInfo(
        cut, len(source), None if target is None else len(target), len(new), len(changed), len(extra),
        sum(source[name].size for name in (*new, *changed)), sum(state.size for state in source.values()),
        size_diff, len(changed) - size_diff, frames,
        source_latest_ns=max((state.modified_ns for state in source.values()), default=0),
        target_latest_ns=max((state.modified_ns for state in mine), default=0),
        target_bytes=sum(state.size for state in mine),
        newer=newer, older=older, same_time=len(changed) - newer - older,
        kept=sum(frame.status == "kept" for frame in frames))


def compare_render(site, local_drive, project, episode, cuts, progress=None):
    """One CutInfo per cut: how its png frames differ between the other office and this PC."""
    base = (project, "shots", episode)
    manifest = fetch_manifest(site.exchange, "/".join(base), list(cuts), progress)
    grouped = group_entries(manifest["entries"], base, RENDER_TAIL)
    result = []
    for cut in cuts:
        target = local_files(Path(local_drive, *base, cut, *RENDER_TAIL), RENDER_EXT)
        result.append(cut_info(cut, grouped.get(cut, {}), target))
    return result


def recompare_render(local_drive, project, episode, infos):
    """The same cut table against this PC's folders as they are now, using the other office's file states
    already read. No request goes to the NAS."""
    result = []
    for info in infos:
        source = {frame.name: frame.source for frame in info.frames if frame.source is not None}
        target = local_files(Path(local_drive, project, "shots", episode, info.name, *RENDER_TAIL), RENDER_EXT)
        result.append(cut_info(info.name, source, target))
    return result


def video_folder(project, folder):
    """Where the videos of one folder under editorial/mov are: 04_render of an epi_ folder, else the folder itself."""
    tail = EDIT_TAIL if folder.startswith(EDIT_PREFIX) else ()
    return PurePosixPath(project, "editorial", "mov", folder, *tail)


def named_videos(entries, project, folder):
    inside = video_folder(project, folder).parts
    videos = {}
    for path, state in entries:
        parts = PurePosixPath(path).parts
        if not state or not allowed_file(parts) or parts[:len(inside)] != inside:
            raise ValueError("영상 동기화 규칙 밖의 경로가 목록에 들어 있어 중단했습니다.")
        videos["/".join(parts[len(inside):])] = FileState(**state)
    return videos


def local_videos(local_drive, project, folder):
    base = (project, "editorial", "mov")
    return named_videos(edit_walk(Path(local_drive), base, folder), project, folder) \
        if Path(local_drive, *base, folder).is_dir() else {}


def recompare_edit(local_drive, project, epi, rows):
    return video_rows({row[0]: row[1] for row in rows}, local_videos(local_drive, project, epi))


def compare_edit(site, local_drive, project, epi, progress=None, sending=False):
    """Videos of one folder under editorial/mov against this PC:
    [(name, other office's state, status, my state or None)]."""
    base = (project, "editorial", "mov")
    manifest = fetch_manifest(site.exchange, "/".join(base), [epi], progress)
    # 상대가 예전 버전이면 하위 폴더의 영상도 보낸다. 바로 안에 있는 것만 남긴다.
    inside = video_folder(project, epi)
    direct = [(path, state) for path, state in manifest["entries"] if PurePosixPath(path).parent == inside]
    source = named_videos(direct, project, epi)
    mine = local_videos(local_drive, project, epi)
    return video_rows(mine, source) if sending else video_rows(source, mine)


def video_rows(source, target):
    rows = []
    for name in sorted(source, key=str.casefold):
        if name not in target:
            status = "miss"
        else:
            status = ("same" if same_file_metadata(source[name], target[name])
                      else "kept" if nothing_to_receive(source[name], target[name]) else "diff")
        rows.append((name, source[name], status, target.get(name)))
    return rows
