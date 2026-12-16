"""Sequence sync: the only paths of the work drive (for example S:\\) that are ever opened.

Four kinds of data, all below <project>:
  shot    <project>/shots/<episode>/<cut>/lay|anm/<anything below>
  render  <project>/shots/<episode>/<cut>/lgt/pub/nuke/png/<frame>.png
  edit    <project>/editorial/mov/<epi_...>/04_render/<video>.mp4|.mov
          <project>/editorial/mov/<any other folder>/<video>.mp4|.mov   (not its subfolders)
  asset   <project>/assets/<chr|env|prp|etc|ui>/<asset>/rig/pub/maya/<...rig_engine_v000...>.ma
          <project>/assets/<category>/<asset>/sur/pub/tex/proxy/<anything below>
          <project>/assets/<category>/<asset>/sur/pub/_image/<anything below>
Everything else on the drive stays closed. The providing app enforces these rules for every request that
names the drive area, and the receiving app checks them again before it plans or writes anything.
"""
from dataclasses import asdict
import os
from pathlib import Path, PurePosixPath

from .remote_copy import (
    LIST_PAGE, MANIFEST_PAGE, Changed, PathDenied, child_names, cursor_path, folder_identity, folder_page, inspect_file,
    manifest_walk, relative_path, sort_key, take_page, verify_folder_identity, STAGED_FILE, SHOT_RANGE_NAMES,
)
from .security import audit
from .transfer import FileState, is_junk_name


RENDER_TAIL = ("lgt", "pub", "nuke", "png")
EDIT_TAIL = ("04_render",)
RENDER_EXT = {".png"}
EDIT_EXT = {".mp4", ".mov"}
EDIT_PREFIX = "epi_"
ASSET_CATEGORIES = ("chr", "env", "prp", "etc", "ui")
RIG_TAIL = ("rig", "pub", "maya")
RIG_TAG = "rig_engine_v000"     # 이름 어딘가에 들어 있어야 한다(앞에 어셋 이름이 붙는다)
RIG_EXT = {".ma"}
# 받는 방식별 폴더(어셋 폴더 기준, 아래 전부). 애니용은 여기에 rig 파일이 더해진다. 이름순으로 적는다.
ASSET_TREES = {"anim": ("sur", "pub", "tex", "proxy"), "image": ("sur", "pub", "_image")}
# 애니데이터: 컷 폴더 아래 이 폴더 전부. 화면의 선택(lay+anm / lay / anm)별로 읽는 폴더.
SHOT_FOLDERS = ("anm", "lay")
SHOT_RANGES = dict(zip(SHOT_RANGE_NAMES, ((("anm",), ("lay",)), (("lay",),), (("anm",),))))
OLD_FOLDER = "_old"             # 지난 자료 폴더. 동기화 화면에서는 읽지도 받지도 않는다


def is_old(name):
    return name.casefold() == OLD_FOLDER


def below_old(path):
    """Is this "/"-separated path inside (or itself) an _old folder?"""
    return any(is_old(part) for part in path.split("/"))


def without_old(entries):
    """Drop manifest entries below an _old folder: an other office still on an earlier version lists them."""
    return [(path, state) for path, state in entries if not below_old(path)]


def safe_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 128 and name not in (".", "..")
            and not any(char in name for char in '\\/:*?"<>|') and all(ord(char) >= 32 for char in name)
            and name == name.strip() and not name.endswith("."))


def extension_ok(name, allowed):
    return os.path.splitext(name)[1].lower() in allowed


def kind_of_folder(parts):
    """'render' / 'edit' for a folder that holds the files, else None."""
    if len(parts) == 4 + len(RENDER_TAIL) and parts[1] == "shots" and parts[4:] == RENDER_TAIL:
        return "render"
    if len(parts) == 4 + len(EDIT_TAIL) and parts[1:3] == ("editorial", "mov") and parts[3].startswith(EDIT_PREFIX) \
            and parts[4:] == EDIT_TAIL:
        return "edit"
    return None


def rig_file(name):
    return safe_name(name) and extension_ok(name, RIG_EXT) and RIG_TAG in name.casefold()


def plain_part(name):
    """One path step below sur. Any name is allowed there that cannot leave the folder; a name Windows cannot
    save is still listed, so the plan reports it instead of leaving it out in silence."""
    return isinstance(name, str) and name not in ("", ".", "..") and not any(char in name for char in "\\/:")


def is_asset_base(parts):
    return len(parts) == 3 and parts[1] == "assets" and parts[2] in ASSET_CATEGORIES and safe_name(parts[0])


def allowed_asset_file(parts):
    if len(parts) < 6 or not is_asset_base(parts[:3]) or not safe_name(parts[3]):
        return False
    if parts[4:-1] == RIG_TAIL:
        return rig_file(parts[-1])
    return any(len(parts) > 4 + len(tree) and parts[4:4 + len(tree)] == tree
               and all(plain_part(part) for part in parts[4 + len(tree):]) for tree in ASSET_TREES.values())


def allowed_file(parts):
    """True for a file path (from the drive root) that sequence sync may read or write."""
    parts = tuple(parts)
    if len(parts) > 1 and parts[1] == "assets":
        return allowed_asset_file(parts)
    if len(parts) > 5 and parts[1] == "shots" and parts[4] in SHOT_FOLDERS:
        return all(safe_name(part) for part in parts[:4]) and all(plain_part(part) for part in parts[5:])
    if len(parts) == 5 and parts[1:3] == ("editorial", "mov") and not parts[3].startswith(EDIT_PREFIX):
        return all(safe_name(part) for part in parts) and extension_ok(parts[-1], EDIT_EXT)
    if not parts or not all(safe_name(part) for part in parts):
        return False
    kind = kind_of_folder(parts[:-1])
    if kind == "render":
        return extension_ok(parts[-1], RENDER_EXT)
    if kind == "edit":
        return extension_ok(parts[-1], EDIT_EXT)
    return False


def list_level(parts):
    """Which folder level this is (all other levels are not listable)."""
    parts = tuple(parts)
    if not all(safe_name(part) for part in parts):
        return None
    if len(parts) == 0:
        return "projects"
    if len(parts) == 1:
        return "project"
    if len(parts) == 2 and parts[1] == "shots":
        return "episodes"
    if len(parts) == 3 and parts[1] == "shots":
        return "cuts"
    if len(parts) == 2 and parts[1] == "editorial":
        return "editorial"
    if len(parts) == 3 and parts[1:3] == ("editorial", "mov"):
        return "episodes_edit"
    if len(parts) == 2 and parts[1] == "assets":
        return "categories"
    if is_asset_base(parts):
        return "assets"
    return kind_of_folder(parts)


def accepts(level, folder, name, state, old=False):
    """May this child of a listed folder be shown?"""
    if not safe_name(name) or (is_old(name) and not old):
        return False
    if level == "projects":
        return state.directory and any((folder / name / child).is_dir() for child in ("shots", "editorial", "assets"))
    if level == "project":
        return state.directory and name in ("shots", "editorial", "assets")
    if level == "categories":
        return state.directory and name in ASSET_CATEGORIES
    if level in ("episodes", "cuts", "assets"):
        return state.directory
    if level == "editorial":
        return state.directory and name == "mov"
    if level == "episodes_edit":
        return state.directory
    if level == "render":
        return state.regular and extension_ok(name, RENDER_EXT)
    if level == "edit":
        return state.regular and extension_ok(name, EDIT_EXT)
    return False


def drive_page(root, relative, after=None, size=None, old=False):
    parts = relative_path(relative).parts
    level = list_level(parts)
    if level is None:
        audit("path_denied")
        raise PathDenied("시퀀스 동기화에서 열 수 없는 경로입니다.")
    folder = root.joinpath(*parts)
    return folder_page(root, relative, after, size,
                       accept=lambda name, state: accepts(level, folder, name, state, old))


def tail_for(kind):
    return RENDER_TAIL if kind == "render" else EDIT_TAIL


def manifest_kind(base):
    """The kind of data a manifest of this base folder describes, or None."""
    parts = tuple(base)
    if len(parts) == 3 and parts[1] == "shots":
        return "render"
    if len(parts) == 3 and parts[1:3] == ("editorial", "mov"):
        return "edit"
    if is_asset_base(parts):
        return "asset"
    return None


def listing_walk(root, parts, resume=(), old=False):
    """(path from `root`, state) of the files below a folder, like manifest_walk but taking size and time from the
    folder listing instead of opening every file. For comparing only: these states have no file id, so a transfer
    plan is always made with the full walk. Links are not followed and every folder is checked as it is listed."""
    folder = root.joinpath(*parts)
    identity = folder_identity(folder)
    with os.scandir(folder) as found:
        entries = sorted((entry for entry in found if not STAGED_FILE.fullmatch(entry.name)
                          and not is_junk_name(entry.name) and (old or not is_old(entry.name))),
                         key=lambda entry: sort_key(entry.name))
    verify_folder_identity(folder, identity)
    for entry in entries:
        inner = ()
        if resume:
            if sort_key(entry.name) < sort_key(resume[0]):
                continue
            if entry.name.casefold() == resume[0].casefold():
                inner, resume = tuple(resume[1:]), ()
                if not inner:
                    continue
            else:
                resume = ()
        state = FileState.from_stat(entry.stat(follow_symlinks=False))
        if state.directory:
            yield from listing_walk(root, (*parts, entry.name), inner, old)
        elif state.regular and not inner:
            yield "/".join((*parts, entry.name)), asdict(state)


def asset_walk(root, base, asset, resume=(), quick=False, old=False, option=None):
    """(path from the drive root, state) of one asset's files: for "anim" the rig file(s) and sur/pub/tex/proxy,
    for "image" sur/pub/_image, without an option both. `resume` is the last path already given, from the asset
    folder. Both offices read an asset through this."""
    home = (*base, asset)
    if option != "image" and (not resume or resume[0] == RIG_TAIL[0]):
        folder = root.joinpath(*home, *RIG_TAIL)
        try:
            identity = folder_identity(folder)
            files = child_names(folder)
            verify_folder_identity(folder, identity)
        except (FileNotFoundError, NotADirectoryError):
            files = []
        for file in files:
            if resume and sort_key(file) <= sort_key(resume[-1]):
                continue
            if not rig_file(file):
                continue
            state = inspect_file(folder / file)
            if state is not None and state.regular:
                yield "/".join((*home, *RIG_TAIL, file)), asdict(state)
        resume = ()
    elif resume and resume[0] == RIG_TAIL[0]:
        resume = ()
    yield from tree_walk(root, home, [tree for name, tree in ASSET_TREES.items() if option in (None, name)],
                         resume, quick, old)


def shot_walk(root, base, cut, resume=(), quick=False, old=False, option=None):
    """(path from the drive root, state) of one cut's lay and anm files. Both offices read a cut through this."""
    yield from tree_walk(root, (*base, cut), SHOT_RANGES[option or "layanm"], resume, quick, old)


def tree_walk(root, home, trees, resume=(), quick=False, old=False):
    """The files below the given folders of `home`. `resume` is the last path already given, from `home`."""
    # 읽는 순서는 폴더 이름순. 이어 읽을 때는 끊긴 폴더부터다.
    trees = sorted(trees, key=lambda tree: [sort_key(part) for part in tree])
    if resume:
        trees = trees[next((index for index, tree in enumerate(trees) if tuple(resume[:len(tree)]) == tree), 0):]
    for tree in trees:
        inner = tuple(resume[len(tree):]) if resume and tuple(resume[:len(tree)]) == tree else ()
        try:
            top = inspect_file(root.joinpath(*home, *tree))
            if top is None or not top.directory:
                continue
            if quick:
                yield from listing_walk(root, (*home, *tree), inner, old)
                continue
            after = PurePosixPath(tree[-1], *inner) if inner else None
            for path, state in manifest_walk(root, PurePosixPath(*home, *tree[:-1]), [tree[-1]], after,
                                             skip=None if old else is_old):
                if state and FileState(**state).regular:
                    yield path, state
        except (FileNotFoundError, NotADirectoryError):
            continue


def edit_walk(root, base, folder, resume=()):
    """(path from the drive root, state) of the videos of one folder under editorial/mov: the files directly in
    04_render of an epi_ folder, or directly in any other folder. Subfolders are not read.
    `resume` is the last path already given, from `base`. Both offices read a folder through this."""
    parts = (*base, folder, *(EDIT_TAIL if folder.startswith(EDIT_PREFIX) else ()))
    path = root.joinpath(*parts)
    try:
        identity = folder_identity(path)
        files = child_names(path)
        verify_folder_identity(path, identity)
    except (FileNotFoundError, NotADirectoryError):
        return
    for name in files:
        if resume and sort_key(name) <= sort_key(resume[-1]):
            continue
        if not extension_ok(name, EDIT_EXT) or name.startswith("."):
            continue
        state = inspect_file(path / name)
        if state is not None and state.regular:
            yield "/".join((*parts, name)), asdict(state)


def drive_manifest(root, request):
    """Rule-aware, paged manifest: names are cuts (render), folders under editorial/mov (edit) or assets."""
    base = relative_path(request["folder"]).parts
    kind = manifest_kind(base)
    if kind == "render" and request.get("range") in SHOT_RANGES:
        kind = "shot"
    names = list(dict.fromkeys(relative_path(name).parts[0] for name in request["names"]
                                if len(relative_path(name).parts) == 1))
    if (kind is None or request.get("page") is not True or not names or not all(safe_name(part) for part in base)
            or not all(safe_name(name) for name in names)):
        audit("path_denied")
        raise PathDenied("시퀀스 동기화에서 열 수 없는 경로입니다.")
    after = request.get("after")
    resume = None
    if after is not None:
        resume = cursor_path(after).parts
        if resume[:len(base)] != base or len(resume) <= len(base):
            raise ValueError("이어받을 위치가 선택한 폴더 밖입니다.")
        resume = ((resume[len(base)], resume[len(base) + 1:]) if kind in ("asset", "shot")
                  else (resume[len(base)], resume[len(base):]) if kind == "edit"
                  else (resume[len(base)], resume[-1]))
    extensions = RENDER_EXT if kind == "render" else EDIT_EXT
    tail = tail_for(kind)
    ordered = sorted(names, key=sort_key)

    def walk_trees():
        for name in ordered:
            if resume is not None and sort_key(name) < sort_key(resume[0]):
                continue
            try:
                folder_identity(root.joinpath(*base, name))
            except (FileNotFoundError, NotADirectoryError):
                continue
            walker, ranges = (shot_walk, SHOT_RANGES) if kind == "shot" else (asset_walk, ASSET_TREES)
            yield from walker(root, base, name, resume[1] if resume is not None and name == resume[0] else (),
                              quick=request.get("quick") is True, old=request.get("old") is True,
                              option=request.get("range") if request.get("range") in ranges else None)

    def walk_videos():
        for name in ordered:
            if resume is not None and sort_key(name) < sort_key(resume[0]):
                continue
            yield from edit_walk(root, base, name, resume[1] if resume is not None and name == resume[0] else ())

    def walk():
        for name in ordered:
            if resume is not None and sort_key(name) < sort_key(resume[0]):
                continue
            folder = root.joinpath(*base, name, *tail)
            try:
                identity = folder_identity(folder)
                files = child_names(folder)
                verify_folder_identity(folder, identity)
            except (FileNotFoundError, NotADirectoryError):
                continue
            for file in files:
                if resume is not None and name == resume[0] and sort_key(file) <= sort_key(resume[1]):
                    continue
                if not extension_ok(file, extensions):
                    continue
                state = inspect_file(folder / file)
                if state is not None and state.regular:
                    yield "/".join((*base, name, *tail, file)), asdict(state)

    walker = {"asset": walk_trees, "shot": walk_trees, "edit": walk_videos, "render": walk}[kind]()
    entries = take_page(walker, MANIFEST_PAGE)
    more = next(walker, None) is not None
    import hashlib
    scope = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    reply = {"scope": scope, "entries": entries}
    if kind == "shot":
        reply["data"] = "shot"  # 예전 버전은 같은 시작 경로를 시퀀스로 읽는다. 받는 쪽이 이 표시로 확인한다
    if more and entries:
        reply["next"] = entries[-1][0]
    return reply


def check_drive_request(request):
    """Every other action on the drive area may touch only allowed files."""
    action = request["action"]
    if action in ("fetchmany", "receiptmany"):
        for entry in request.get("items") or ():
            if not isinstance(entry, list) or not entry or not isinstance(entry[0], str) \
                    or not allowed_file(relative_path(entry[0]).parts):
                audit("path_denied")
                raise PathDenied("시퀀스 동기화에서 열 수 없는 경로입니다.")
        return
    if action in ("fetch", "verify", "receipt"):
        if not allowed_file(relative_path(request["folder"]).parts):
            audit("path_denied")
            raise PathDenied("시퀀스 동기화에서 열 수 없는 경로입니다.")
        return
    audit("path_denied")
    raise PathDenied("시퀀스 동기화에서 지원하지 않는 요청입니다.")
