"""File manifests and verified copies shared by the FTPS endpoints."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import hmac
import json
from bisect import bisect_right
from itertools import islice
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tempfile
import time

from . import receiving
from .transfer import (
    FileState, TransferResult, allows_copy, check_target_folders, inspect_file, is_junk_name,
    comparable_to, list_files, publish_staged, require_local_folder,
)
from .paths import data_directory
from .path_help import name_reason, unusable_name
from .receiving import BUSY_REASON
from .security import DISK_RESERVE, MAX_FILE_BYTES, audit


class Changed(Exception):
    pass


class PathDenied(ValueError):
    pass


MAX_MANIFEST_ITEMS = 4096
# 한 번의 요청(응답)이 담는 항목 수. 개별 요청의 한도는 그대로 두고, 큰 폴더는 클라이언트가 여러 요청으로 나눠 가져온다.
LIST_PAGE = 2000
MANIFEST_PAGE = 2000
PAGE_SECONDS = 15  # 한 번의 목록·계획 응답에 쓰는 시간 상한
MAX_NAMES_PER_REQUEST = 256
MAX_CURSOR = 1024
SHOT_RANGE_NAMES = ("layanm", "lay", "anm")  # 애니데이터: shots 아래 lay·anm. 시퀀스와 시작 경로가 같아 이 값으로 구분한다
# 묶음 전송: 작은 파일 여러 개를 요청 한 번으로 받는다. 요청 크기(64 KiB)와 파일 수·용량 한도 안에서 묶는다.
MAX_BUNDLE_ITEMS = 250
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
SMALL_FILE_BYTES = 8 * 1024 * 1024   # 이보다 큰 파일은 묶지 않고 하나씩 받는다
BUNDLE_REQUEST_BYTES = 48 * 1024
MAX_PLAN_ITEMS = 100_000  # 한 번에 계획할 수 있는 전체 항목 수. 넘으면 일부만 하지 않고 계획 자체를 거부한다.
STAGE_PREFIX = ".filetransfer-ftps-"
STAGED_FILE = re.compile(r"\.filetransfer-ftps-[a-z0-9_]{8}\.tmp", re.IGNORECASE)


def folder_identity(folder):
    identities = []
    for path in (*reversed(folder.parents), folder):
        state = inspect_file(path)
        if state is None:
            raise FileNotFoundError("작업 폴더가 사라졌습니다.")
        if not state.directory:
            audit("path_denied")
            raise PathDenied("작업 폴더에 링크 또는 일반 폴더가 아닌 항목이 있습니다.")
        identities.append((state.device, state.inode))
    return tuple(identities)


def verify_folder_identity(folder, expected):
    try:
        actual = folder_identity(folder)
    except (PathDenied, FileNotFoundError) as error:
        audit("folder_identity_changed")
        raise Changed("확인 이후 작업 폴더가 변경되거나 사라졌습니다.") from error
    if actual != expected:
        audit("folder_identity_changed")
        raise Changed("확인 이후 작업 폴더가 변경되었습니다.")


def require_space(folder, size):
    if size < 0 or size > MAX_FILE_BYTES:
        audit("file_size_limit")
        raise ValueError("파일이 테스트 전송 크기 한도를 초과합니다.")
    if shutil.disk_usage(folder).free < size + DISK_RESERVE:
        audit("local_disk_reserve")
        raise OSError("파일을 저장할 여유 공간이 부족합니다.")


def clear_stale_staging(folder, identity):
    before = time.time_ns() - 24 * 60 * 60 * 10**9
    for path in islice(folder.glob(f"{STAGE_PREFIX}*.tmp"), 64):
        if not STAGED_FILE.fullmatch(path.name):
            continue
        try:
            verify_folder_identity(folder, identity)
            state = inspect_file(path)
            if state is not None and state.regular and state.modified_ns < before and inspect_file(path) == state:
                path.unlink(missing_ok=True)
        except (OSError, Changed):
            audit("local_cleanup_failed")


def remote_entries(path):
    return {name: state for name, state in list_files(path, limit=MAX_MANIFEST_ITEMS).items()
            if not STAGED_FILE.fullmatch(name)}


def set_staging_time(writer, timestamp_ns):
    if os.name != "nt":
        os.utime(writer.fileno(), ns=(timestamp_ns, timestamp_ns))
        return

    import ctypes
    from ctypes import wintypes
    import msvcrt

    ticks = timestamp_ns // 100 + 116444736000000000
    if not 0 <= ticks < 2**63:
        raise ValueError("파일 수정 시각이 Windows 범위를 벗어났습니다.")
    stamp = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
    set_file_time = ctypes.WinDLL("kernel32", use_last_error=True).SetFileTime
    set_file_time.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                             ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME))
    set_file_time.restype = wintypes.BOOL
    if not set_file_time(msvcrt.get_osfhandle(writer.fileno()), None, ctypes.byref(stamp), ctypes.byref(stamp)):
        raise ctypes.WinError(ctypes.get_last_error())


def folder_snapshot(folder):
    try:
        require_local_folder(folder)
        return list_files(folder)
    except FileNotFoundError:
        return None


def snapshot_changes(previous, current, office):
    if previous is None or current is None:
        if previous is current:
            return []
        return [f"{office} 폴더 {'없어짐' if current is None else '생김'}"]
    changes = []
    for name in sorted(previous.keys() | current.keys(), key=str.casefold):
        if name not in previous:
            changes.append(f"{office} · 추가 · {name}")
        elif name not in current:
            changes.append(f"{office} · 삭제 · {name}")
        elif previous[name] != current[name]:
            changes.append(f"{office} · 변경 · {name}")
    return changes


def paired_snapshot(exchange, folder, destination):
    rows = exchange("list", folder=folder)["rows"]
    return ({row[0]: tuple(row[1:]) for row in rows},
            folder_snapshot(destination) if destination is not None else None)


def recheck_download(exchange, folder, names, destination, policy, previous,
                     source_name, target_name, *, only=None, check_target=True):
    latest = paired_snapshot(exchange, folder, destination)
    changes = []
    if previous is not None:
        changes.extend(snapshot_changes(previous[0], latest[0], source_name))
        if check_target:
            changes.extend(snapshot_changes(previous[1], latest[1], target_name))
    planned = None if latest[1] is None else plan_download(exchange, folder, names, destination, policy, only)
    return latest, changes, planned


def relative_path(value):
    if not isinstance(value, str):
        raise PathDenied("잘못된 폴더 경로입니다.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(
        part == ".." or ntpath.isreserved(part) or ":" in part or "\\" in part or STAGED_FILE.fullmatch(part)
        for part in path.parts
    ):
        raise PathDenied("허용된 작업 폴더 안에서만 탐색할 수 있습니다.")
    return path


@contextmanager
def checked_reader(path, expected):
    identity = folder_identity(path.parent)
    if not expected.regular or inspect_file(path) != expected:
        raise Changed("조회 이후 파일이 변경되거나 사라졌습니다.")
    with path.open("rb") as reader:
        opened = FileState.from_stat(os.fstat(reader.fileno()))
        if comparable_to(expected, opened) != expected:
            raise Changed("열린 파일이 확인한 파일과 다릅니다.")
        verify_folder_identity(path.parent, identity)
        yield reader
        if FileState.from_stat(os.fstat(reader.fileno())) != opened:
            raise Changed("읽는 동안 파일이 변경되었습니다.")
    verify_folder_identity(path.parent, identity)
    if inspect_file(path) != expected:
        raise Changed("읽는 동안 파일이 변경되거나 사라졌습니다.")


def state_values(state):
    return [state.size, state.modified_ns, state.created_or_changed_ns, state.device, state.inode, state.mode,
            int(state.reparse)]


def state_from_values(values):
    if (not isinstance(values, list) or len(values) != 7
            or any(type(value) is not int for value in values)):
        raise ValueError("파일 상태가 올바르지 않습니다.")
    return FileState(*values[:6], bool(values[6]))


def bundle_items(request):
    """The files a bundle request names, checked: count, total size, safe paths, regular files only."""
    items = request.get("items")
    if not isinstance(items, list) or not 0 < len(items) <= MAX_BUNDLE_ITEMS:
        raise ValueError("묶음의 파일 수가 올바르지 않습니다.")
    parsed, total = [], 0
    for entry in items:
        if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[0], str):
            raise ValueError("묶음 항목이 올바르지 않습니다.")
        relative = relative_path(entry[0])
        if not relative.parts:
            raise ValueError("묶음 항목이 올바르지 않습니다.")
        state = state_from_values(entry[1])
        if not state.regular or not 0 <= state.size <= SMALL_FILE_BYTES:
            raise ValueError("묶음에는 작은 일반 파일만 담을 수 있습니다.")
        total += state.size
        parsed.append((relative, state, entry[2:] ))
    if total > MAX_BUNDLE_BYTES:
        raise ValueError("묶음의 전체 용량이 한도를 초과합니다.")
    return parsed


class BundleReader:
    """File-like stream of the bundle's files one after another, with a per-file result.

    Every file is opened through checked_reader, so a file that changed or vanished is detected and left out
    (its already sent bytes are counted so the receiver can skip them). Per-file result: [status, sent, digest].
    """

    def __init__(self, root, items):
        self.root = root
        self.items = items
        self.index = -1
        self.manager = None
        self.reader = None
        self.digest = None
        self.sent = 0
        self.entries = []

    def _open_next(self):
        self.index += 1
        if self.index >= len(self.items):
            return False
        relative, state = self.items[self.index][:2]
        try:
            self.manager = checked_reader(self.root.joinpath(*relative.parts), state)
            self.reader = self.manager.__enter__()
        except (Changed, OSError, PathDenied):
            self.manager = self.reader = None
            self.entries.append(["changed", 0, ""])
            return True
        self.digest, self.sent = hashlib.sha256(), 0
        return True

    def _close(self, failed=None):
        manager, self.manager, self.reader = self.manager, None, None
        try:
            if failed is None:
                manager.__exit__(None, None, None)
            else:
                manager.__exit__(type(failed), failed, failed.__traceback__)
        except (Changed, OSError, PathDenied):
            return False
        except BaseException:
            return False
        return failed is None

    def read(self, size=-1):
        while True:
            if self.reader is None:
                if not self._open_next():
                    return b""
                continue
            expected = self.items[self.index][1].size
            try:
                data = self.reader.read(size if size and size > 0 else 1 << 20)
            except OSError as error:
                self._close(error)
                self.entries.append(["changed", self.sent, ""])
                continue
            if data:
                self.sent += len(data)
                self.digest.update(data)
                if self.sent > expected:
                    # 이 덩어리는 보내지 않는다. 보낸 바이트 수에 넣으면 받는 쪽이 본문을 잘못 나눠 묶음 전체가 실패한다.
                    self.sent -= len(data)
                    self._close(Changed("읽는 동안 파일이 커졌습니다."))
                    self.entries.append(["changed", self.sent, ""])
                    continue
                return data
            ok = self._close()
            if self.sent != expected:
                ok = False
            self.entries.append(["ok", self.sent, self.digest.hexdigest()] if ok else ["changed", self.sent, ""])


def file_digest(path, expected):
    with checked_reader(path, expected) as reader:
        return hashlib.file_digest(reader, "sha256").hexdigest()


def sort_key(name):
    return (name.casefold(), name)


def child_names(folder):
    return sorted((name for name in os.listdir(folder) if not STAGED_FILE.fullmatch(name) and not is_junk_name(name)),
                  key=sort_key)


def row_of(name, state):
    return [name, state.directory, state.modified_ns, state.size,
            state.created_or_changed_ns, state.device, state.inode, state.mode]


def folder_page(root, relative, after=None, size=None, accept=None):
    """One page of a folder listing in a stable name order: (rows, cursor for the next page or None)."""
    size = size or LIST_PAGE
    path = relative_path(relative)
    folder = root.joinpath(*path.parts)
    identity = folder_identity(folder)
    names = child_names(folder)
    keys = [sort_key(name) for name in names]
    index = bisect_right(keys, sort_key(after)) if after else 0
    rows, last, began = [], None, time.monotonic()
    while index < len(names) and len(rows) < size and not (rows and time.monotonic() - began >= PAGE_SECONDS):
        name = names[index]
        index += 1
        last = name
        state = inspect_file(folder / name)
        if state is not None and (state.regular or state.directory) and (accept is None or accept(name, state)):
            rows.append(row_of(name, state))
    verify_folder_identity(folder, identity)
    return rows, (last if index < len(names) else None)


def manifest_walk(root, base, names, after, skip=None):
    """Every file and empty folder below the named items, in one stable order, resuming after `after`."""
    def visit(parts, resume):
        path = root.joinpath(*parts)
        state = inspect_file(path)
        if state is not None and state.directory:
            identity = folder_identity(path)
            children = child_names(path)
            verify_folder_identity(path, identity)
            if children:
                yield from scan(parts, children, resume)
                return
        elif resume:
            return  # 이어받을 위치가 파일이 되었거나 사라졌다. 이 항목은 건너뛴다.
        yield "/".join(parts), asdict(state) if state else None

    def scan(parts, children, resume):
        for name in children:
            if skip is not None and skip(name):
                continue
            if resume:
                if sort_key(name) < sort_key(resume[0]):
                    continue
                if name.casefold() == resume[0].casefold():
                    inner = resume[1:]
                    resume = ()
                    if inner:
                        yield from visit((*parts, name), inner)
                    continue
                resume = ()
            yield from visit((*parts, name), ())

    folder_identity(root.joinpath(*base.parts))  # 선택한 폴더까지의 경로를 확인한다. 하위 폴더는 열 때마다 확인한다.
    yield from scan(tuple(base.parts), sorted(names, key=sort_key), tuple(after.parts) if after else ())


def take_page(walk, size):
    """Up to one page, ending early after PAGE_SECONDS: the asking side waits only 40 seconds for a reply,
    and a large folder on a network drive can need minutes. The next request continues where this one ended."""
    entries, began = [], time.monotonic()
    for entry in walk:
        entries.append(entry)
        if len(entries) >= size or time.monotonic() - began >= PAGE_SECONDS:
            break
    return entries


def cursor_path(value):
    """Where to continue a listing. It is only compared with names, never opened, so a name Windows cannot
    save may stand here; leaving the folder ("..", drive, backslash) is refused as everywhere else."""
    return PurePosixPath(value) if unusable_name(value) is not None else relative_path(value)


def manifest_page(root, request):
    folder = relative_path(request["folder"])
    names = list(dict.fromkeys(name for name in (relative_path(item) for item in request["names"])))
    if not names or any(len(name.parts) != 1 for name in names):
        raise ValueError("현재 폴더의 항목을 지정해야 합니다.")
    after = request.get("after")
    cursor = None
    if after is not None:
        if not isinstance(after, str) or len(after) > MAX_CURSOR:
            raise ValueError("이어받을 위치가 올바르지 않습니다.")
        cursor = cursor_path(after)
        if not cursor.parts[:len(folder.parts)] == folder.parts:
            raise ValueError("이어받을 위치가 선택한 폴더 밖입니다.")
        cursor = Path(*cursor.parts[len(folder.parts):])
    walk = manifest_walk(root, folder, [name.parts[0] for name in names], cursor)
    entries = take_page(walk, MANIFEST_PAGE)
    more = next(walk, None) is not None
    scope = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    reply = {"scope": scope, "entries": entries}
    if more and entries:
        reply["next"] = entries[-1][0]
    return reply


def source_manifest(root, request):
    if request.get("page") is True:
        return manifest_page(root, request)
    folder = relative_path(request["folder"])
    names = [relative_path(name) for name in request["names"]]
    if not names or any(len(name.parts) != 1 for name in names):
        raise ValueError("현재 폴더의 항목을 지정해야 합니다.")
    pending = [folder / name for name in reversed(list(dict.fromkeys(names)))]
    entries = []
    visited = 0
    while pending:
        visited += 1
        if visited + len(pending) > MAX_MANIFEST_ITEMS:
            audit("manifest_limit")
            raise ValueError("선택한 폴더 또는 파일 수가 전송 계획 한도를 초과합니다.")
        relative = pending.pop()
        path = root.joinpath(*relative.parts)
        folder_identity(path.parent)
        state = inspect_file(path)
        if state is not None and state.directory:
            identity = folder_identity(path)
            children = remote_entries(path)
            verify_folder_identity(path, identity)
            if children:
                pending.extend(relative / name for name in reversed(children))
                continue
        entries.append([relative.as_posix(), asdict(state) if state else None])
    scope = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    return {"scope": scope, "entries": entries}


def respond(root, request, upload):
    action = request["action"]
    if action == "manifest":
        return source_manifest(root, request)
    if action == "fetchmany":
        if upload is None:
            raise ValueError("지원하지 않는 요청입니다.")
        items = [(relative, state) for relative, state, _ in bundle_items(request)]
        busy = set(receiving.held(root, [relative.as_posix() for relative, _ in items]))
        reader = BundleReader(root, [item for item in items if item[0].as_posix() not in busy])
        upload(reader, lambda block: None)  # 콜백이 있으면 1 MiB 블록으로 보낸다
        if reader.reader is not None:
            reader._close(Changed("묶음 전송이 끝나기 전에 중단되었습니다."))
            raise Changed("묶음 전송이 끝나기 전에 중단되었습니다.")
        if len(reader.entries) != len(reader.items):
            raise Changed("묶음 전송이 끝나기 전에 중단되었습니다.")
        sent = iter(reader.entries)
        return {"entries": [["busy", 0, ""] if relative.as_posix() in busy else next(sent)
                            for relative, _ in items]}
    relative = relative_path(request["folder"])
    if not relative.parts:
        raise ValueError("파일 또는 하위 폴더를 지정해야 합니다.")
    path = root.joinpath(*relative.parts)
    state = FileState(**request["state"])
    if action == "verify":
        if state.directory:
            require_local_folder(path)
            if inspect_file(path) != state or remote_entries(path):
                raise Changed("확인 이후 원본 폴더가 변경되었습니다.")
            return {}
        if file_digest(path, state) != request["digest"]:
            audit("file_integrity_failed")
            raise Changed("복사 중 원본 내용이 변경되었습니다.")
        return {}
    if action == "fetch" and upload is not None:
        if state.size < 0 or state.size > MAX_FILE_BYTES:
            audit("file_size_limit")
            raise ValueError("파일이 테스트 전송 크기 한도를 초과합니다.")
        digest = hashlib.sha256()
        transferred = 0

        def checked_block(block):
            nonlocal transferred
            transferred += len(block)
            if transferred > state.size:
                audit("source_size_changed")
                raise Changed("전송 중 원본 크기가 변경되었습니다.")
            digest.update(block)

        with checked_reader(path, state) as reader:
            upload(reader, checked_block)
        return {"digest": digest.hexdigest(), "size": state.size}
    raise ValueError("지원하지 않는 요청입니다.")


@dataclass(frozen=True)
class DownloadItem:
    source_path: str
    relative: Path
    source: FileState | None = None
    target: FileState | None = None
    result: TransferResult | None = None


def fetch_manifest(exchange, folder, names, progress=None, limit=None, quick=False, old=False, asset_range=None):
    """The whole manifest of the selected names, gathered over as many requests as needed.

    Each request keeps its own limits (256 names, one page of items). The result is complete or an error,
    never a partial list presented as complete.
    """
    limit = limit or MAX_PLAN_ITEMS
    entries, seen, scope, busy = [], set(), None, set()
    names = list(dict.fromkeys(names))
    for start in range(0, len(names), MAX_NAMES_PER_REQUEST):
        chunk = names[start:start + MAX_NAMES_PER_REQUEST]
        after = None
        while True:
            fields = {"folder": folder, "names": chunk, "page": True}
            if asset_range:
                fields["range"] = asset_range
            if old:
                fields["old"] = True
            if quick:
                fields["quick"] = True  # 비교용. 전송 계획에는 쓰지 않는다(상대가 예전 버전이면 보통 방식으로 답한다)
            if after:
                fields["after"] = after
            reply = exchange("manifest", **fields)
            if asset_range in SHOT_RANGE_NAMES and reply.get("data") != "shot":
                raise ValueError("상대 PC의 FileTransfer가 애니데이터 동기화를 지원하지 않습니다. 새 버전으로 설치해 주세요.")
            if scope is not None and reply["scope"] != scope:
                raise ValueError("전송 계획을 만드는 중 작업 범위가 바뀌었습니다.")
            scope = reply["scope"]
            busy.update(reply.get("busy") or ())
            for item in reply["entries"]:
                if item[0] not in seen:
                    seen.add(item[0])
                    entries.append(item)
            if len(entries) > limit:
                raise ValueError(f"선택한 항목이 {limit:,}개를 넘어 전송 계획을 만들 수 없습니다. 하위 폴더로 나누어 선택하세요.")
            if progress is not None:
                progress(len(entries))
            following = reply.get("next")
            if not following:
                break
            if following == after:
                raise ValueError("전송 계획을 이어서 가져오지 못했습니다.")
            after = following
    return {"scope": scope, "entries": entries, "busy": busy}


def wanted_range(folder, only):
    """Which folders of an asset or cut to ask for when only some files are wanted, or None."""
    # 어셋은 고른 파일이 한 방식의 것뿐이면 그 폴더만 읽어 달라고 한다.
    kinds = {"image" if "/sur/pub/_image/" in path else "anim" for path in only or ()} \
        if "/assets/" in f"/{folder}/" else set()
    # 애니데이터는 고른 파일이 <프로젝트>/shots/<에피소드>/<컷>/lay·anm 아래에 있다(시퀀스는 lgt 아래).
    shot_folders = {parts[4] for parts in (path.split("/") for path in only or ())
                    if len(parts) > 5 and parts[1] == "shots" and parts[4] in ("lay", "anm")}
    if shot_folders:
        return shot_folders.pop() if len(shot_folders) == 1 else "layanm"
    return kinds.pop() if len(kinds) == 1 else None


def plan_download(exchange, folder, names, destination, policy, only=None, progress=None, missing_root_ok=False):
    root_missing = False
    try:
        require_local_folder(destination)
    except FileNotFoundError:
        if not missing_root_ok:
            raise
        root_missing = True  # 받는 폴더가 아직 없다. 승인 뒤 전송할 때 규칙 안에서 만든다.
    # 고른 파일이 _old 안에 있으면 그 폴더도 읽어 달라고 해야 계획에 들어간다.
    old = bool(only) and any("_old" in path.casefold().split("/") for path in only)
    manifest = fetch_manifest(exchange, folder, names, progress, old=old, asset_range=wanted_range(folder, only))
    origin = relative_path(folder)
    plan = []
    target_keys = set()
    missing = set(only or ())
    for number, (path, source) in enumerate(manifest["entries"]):
        if progress is not None and number % 500 == 0:
            progress(number)
        bad = unusable_name(path)
        if bad is not None:
            # 이 항목만 받지 않는다. 이름 하나 때문에 폴더 전체가 실패하지 않게 한다.
            parts = PurePosixPath(path).relative_to(origin).parts
            if not parts or parts[0] not in names:
                raise ValueError("선택 범위 밖의 파일이 응답에 포함되어 있습니다.")
            if only is None or path in only:
                missing.discard(path)
                plan.append(DownloadItem(path, Path(*parts), result=TransferResult("보류", name_reason(bad))))
            continue
        source_relative = relative_path(path).relative_to(origin)
        if not source_relative.parts or source_relative.parts[0] not in names:
            raise ValueError("선택 범위 밖의 파일이 응답에 포함되어 있습니다.")
        if only is not None and path not in only:
            continue
        missing.discard(path)
        relative = Path(*source_relative.parts)
        target_key = os.path.normcase(str(relative))
        if target_key in target_keys:
            raise ValueError("받는 폴더에서 이름이 겹치는 파일을 함께 전송할 수 없습니다.")
        target_keys.add(target_key)
        state = FileState(**source) if source else None
        target = None
        result = None
        try:
            if root_missing:
                target = None
            else:
                check_target_folders(destination, relative.parent)
                target = inspect_file(destination / relative)
            if state is None:
                result = TransferResult("보류", "원본이 사라졌습니다.")
            elif state.directory and target is not None and target.directory:
                result = TransferResult("건너뜀", "받는 쪽에 같은 폴더가 있습니다.")
            elif not (state.directory or state.regular) or (
                target is not None and not (state.regular and target.regular)
            ):
                result = TransferResult("보류", "같은 경로에 일반 파일 또는 폴더와 유형이 다른 항목이 있습니다.")
            elif not allows_copy(policy, state, target):
                result = TransferResult("건너뜀", "선택한 덮어쓰기 규칙에 해당하지 않습니다.")
            elif path in manifest.get("busy", ()):
                result = TransferResult("보류", BUSY_REASON)
        except OSError as error:
            result = TransferResult("실패", str(error))
        plan.append(DownloadItem(path, relative, state, target, result))
    for path in sorted(missing):
        relative = Path(*relative_path(path).relative_to(origin).parts)
        result = TransferResult("보류", "재조회에서 원본 항목을 찾을 수 없습니다.")
        plan.append(DownloadItem(path, relative, result=result))
    return manifest["scope"], plan


def baseline_db(path):
    database = sqlite3.connect(path)
    database.execute("CREATE TABLE IF NOT EXISTS copies (pair TEXT PRIMARY KEY, digest TEXT NOT NULL)")
    database.execute(
        "CREATE TABLE IF NOT EXISTS transfer_log ("
        "recorded_at TEXT DEFAULT CURRENT_TIMESTAMP, source TEXT, status TEXT, reason TEXT)"
    )
    return database


def baseline_path():
    directory = data_directory()
    directory.mkdir(exist_ok=True)
    require_local_folder(directory)
    path = directory / "remote-baseline.sqlite3"
    state = inspect_file(path)
    if state is not None and not state.regular:
        raise OSError("전송 기준 기록은 일반 파일이어야 합니다.")
    return path


def peer_baseline_key(root, key, source_path):
    namespace = hmac.digest(key, b"FileTransfer peer baseline v1", "sha256").hex()
    path = root.joinpath(*relative_path(source_path).parts)
    return json.dumps(["peer-v1", namespace, os.path.normcase(str(path))])


def record_peer_receipts(root, key, request, db_path):
    """Record the finished copies of one bundle. Each file is verified like a single receipt; returns {"recorded": [...]}."""
    recorded, rows = [], []
    with closing(baseline_db(db_path)) as database:
        for relative, state, extra in bundle_items(request):
            digest = extra[0] if extra else None
            ok = False
            if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
                try:
                    path = root.joinpath(*relative.parts)
                    if file_digest(path, state) == digest:
                        rows.append((peer_baseline_key(root, key, relative.as_posix()), digest))
                        ok = True
                except (Changed, OSError, PathDenied):
                    audit("receipt_item_rejected")
            recorded.append(ok)
        try:
            with database:  # 디스크 동기화가 느려서 묶음 전체를 한 번에 기록한다
                database.executemany("INSERT OR REPLACE INTO copies VALUES (?, ?)", rows)
        except sqlite3.Error:
            audit("receipt_item_rejected")
            recorded = [False] * len(recorded)
    return {"recorded": recorded}


def record_peer_receipt(root, key, request, db_path):
    if not FileState(**request["state"]).regular:
        raise ValueError("일반 파일의 전송 완료만 기록할 수 있습니다.")
    respond(root, {**request, "action": "verify"}, None)
    pair = peer_baseline_key(root, key, request["folder"])
    with closing(baseline_db(db_path)) as database, database:
        database.execute("INSERT OR REPLACE INTO copies VALUES (?, ?)", (pair, request["digest"]))


class StagedDownload:
    """One file received into a temporary file next to its target and published only after every check.

    Shared by single and bundled downloads so both keep the same protections: unchanged target, baseline
    (conflict) decision, free space, size and SHA-256 of what arrived, folder identity, atomic publish.
    """

    def __init__(self, database, pair, destination, item, allow_unknown):
        self.database, self.pair, self.destination = database, pair, destination
        self.item, self.allow_unknown = item, allow_unknown
        self.source, self.target = item.source, item.target
        self.target_path = destination / item.relative
        self.temporary = None
        self.writer = None
        self.created_stage = None
        self.digest = None
        self.received = 0

    def begin(self):
        """Checks before any bytes move. Returns a TransferResult to stop here, or None to go on."""
        item, target = self.item, self.target
        self.root_identity = folder_identity(self.destination)
        check_target_folders(self.destination, item.relative.parent)
        if inspect_file(self.target_path) != target:
            raise Changed("확인 이후 대상이 변경되거나 사라졌습니다.")
        row = self.database.execute("SELECT digest FROM copies WHERE pair = ?", (self.pair,)).fetchone()
        self.previous = row[0] if row else None
        if target is not None and self.previous is None and not self.allow_unknown:
            # 승인되지 않은 대상은 내용을 읽기 전에 보류한다. 파일이 많을 때 읽는 시간만 쓰고 끝나지 않게 한다.
            return TransferResult("보류", "이전 전송 기록이 없는 대상입니다. 같은 이름 파일 창에서 덮어쓰기를 선택하면 받습니다.")
        self.target_digest = file_digest(self.target_path, target) if target else None
        verify_folder_identity(self.destination, self.root_identity)
        check_target_folders(self.destination, item.relative.parent, create=True)
        self.parent_identity = folder_identity(self.target_path.parent)
        clear_stale_staging(self.target_path.parent, self.parent_identity)
        require_space(self.target_path.parent, self.source.size)
        return None

    def open(self):
        self.digest = hashlib.sha256()
        self.received = 0
        self.writer = tempfile.NamedTemporaryFile(dir=self.target_path.parent, prefix=STAGE_PREFIX, suffix=".tmp",
                                                  delete=False)
        self.temporary = Path(self.writer.name)
        opened = os.fstat(self.writer.fileno())
        self.created_stage = opened.st_dev, opened.st_ino

    def write(self, block):
        self.received += len(block)
        if self.received > self.source.size:
            audit("file_integrity_failed")
            raise ValueError("다운로드 크기가 확인한 원본보다 큽니다.")
        self.writer.write(block)
        self.digest.update(block)

    def seal(self, size, digest):
        """All bytes are in: compare with what the source signed (size and SHA-256), then close the temp file."""
        if self.received != self.source.size or size != self.received or digest != self.digest.hexdigest():
            audit("file_integrity_failed")
            raise ValueError("다운로드한 파일의 크기 또는 SHA-256이 일치하지 않습니다.")
        self.writer.flush()
        os.fsync(self.writer.fileno())
        set_staging_time(self.writer, self.source.modified_ns)
        self.writer.close()
        self.writer = None

    def commit(self, verify_source, cancel, record=True):
        """Final checks and publish. Returns the TransferResult; records the baseline on success.

        With record=False the caller records (pair, incoming) itself, for one database write per bundle."""
        target, target_path, temporary = self.target, self.target_path, self.temporary
        incoming = self.digest.hexdigest()
        self.incoming = incoming
        previous, target_digest = self.previous, self.target_digest
        if target_digest is not None and target_digest != incoming and previous is not None:
            if target_digest != previous:
                reason = ("마지막 정상 복사 이후 양쪽이 변경되었습니다."
                          if incoming != previous else "마지막 정상 복사 이후 대상 파일이 변경되었습니다.")
                return TransferResult("보류", reason)
        verify_folder_identity(target_path.parent, self.parent_identity)
        staging_identity = inspect_file(temporary)
        if (staging_identity is None or not staging_identity.regular
                or (staging_identity.device, staging_identity.inode) != self.created_stage
                or file_digest(temporary, staging_identity) != incoming):
            audit("file_integrity_failed")
            raise Changed("임시 파일의 내용이 변경되었습니다.")
        if verify_source is not None:
            verify_source(incoming)
        if target is not None and file_digest(target_path, target) != target_digest:
            raise Changed("전송 중 대상의 내용이 변경되었습니다.")
        if cancel is not None and cancel.is_set():
            raise Changed("사용자가 전송을 중단했습니다.")
        verify_folder_identity(target_path.parent, self.parent_identity)
        if inspect_file(temporary) != staging_identity:
            audit("file_integrity_failed")
            raise Changed("최종 반영 전 임시 파일이 변경되었습니다.")
        if target_digest == incoming:
            result = TransferResult("건너뜀", "내용이 같아 쓰지 않았습니다. (수정 시각만 다름)")
        else:
            result = publish_staged(temporary, target_path, target)
        if result.status in ("성공", "건너뜀") and record:
            try:
                with self.database:
                    self.database.execute("INSERT OR REPLACE INTO copies VALUES (?, ?)", (self.pair, incoming))
            except sqlite3.Error:
                return replace(result, reason=f"{result.reason} 전송 기준 기록을 저장하지 못했습니다.")
        return result

    def cleanup(self):
        if self.writer is not None:
            try:
                self.writer.close()
            except OSError:
                pass
            self.writer = None
        if self.temporary is not None:
            try:
                verify_folder_identity(self.target_path.parent, self.parent_identity)
                state = inspect_file(self.temporary)
                if state is None:
                    pass
                elif state.regular and (state.device, state.inode) == self.created_stage:
                    self.temporary.unlink(missing_ok=True)
                else:
                    audit("local_cleanup_failed")
            except (OSError, Changed):
                audit("local_cleanup_failed")


def give_way(peer, item):
    """The other office is receiving this file: this PC is not going to, so it may be given out again."""
    if peer is not None:
        receiving.release(peer[0], (item.source_path,))


def make_directory(exchange, destination, item, cancel):
    source, target_path = item.source, destination / item.relative
    root_identity = folder_identity(destination)
    check_target_folders(destination, item.relative.parent)
    if inspect_file(target_path) != item.target:
        raise Changed("확인 이후 대상이 변경되거나 사라졌습니다.")
    exchange("verify", folder=item.source_path, state=asdict(source))
    if cancel is not None and cancel.is_set():
        raise Changed("사용자가 전송을 중단했습니다.")
    verify_folder_identity(destination, root_identity)
    check_target_folders(destination, item.relative.parent, create=True)
    try:
        target_path.mkdir()
    except FileExistsError as error:
        raise Changed("확인 이후 같은 경로에 대상이 생겼습니다.") from error
    return TransferResult("성공", "받는 쪽에 빈 폴더를 만들었습니다.")


def download_one(exchange, database, pair, destination, item, allow_unknown, cancel, peer, on_bytes=None):
    source = item.source
    if source.directory:
        return make_directory(exchange, destination, item, cancel)
    stage = StagedDownload(database, pair, destination, item, allow_unknown)
    try:
        early = stage.begin()
        if early is not None:
            return early
        stage.open()

        def receive(block):
            stage.write(block)
            if on_bytes is not None:
                on_bytes(len(block))

        reply = exchange("fetch", folder=item.source_path, state=asdict(source), receive=receive)
        if reply.get("busy"):
            give_way(peer, item)
            return TransferResult("보류", BUSY_REASON)
        stage.seal(reply["size"], reply["digest"])
        result = stage.commit(
            lambda digest: exchange("verify", folder=item.source_path, state=asdict(source), digest=digest), cancel)
        if result.status in ("성공", "건너뜀") and peer is not None:
            try:
                exchange("receipt", folder=item.source_path, state=asdict(source), digest=stage.incoming)
            except Exception:
                return replace(result, reason=f"{result.reason} 상대편의 전송 기준 기록을 갱신하지 못했습니다.")
        return result
    finally:
        stage.cleanup()


class BundleSplitter:
    """Cuts the bundle stream into its files using the sizes the source signed in its reply."""

    def __init__(self, stages, entries):
        if len(entries) != len(stages):
            raise ValueError("묶음 응답의 항목 수가 요청과 다릅니다.")
        self.stages, self.entries = stages, entries
        self.failures = {}
        self.index = -1
        self.left = 0
        self.ok = False
        for entry in entries:
            if (not isinstance(entry, list) or len(entry) != 3 or entry[0] not in ("ok", "changed", "busy")
                    or type(entry[1]) is not int or entry[1] < 0 or not isinstance(entry[2], str)):
                raise ValueError("묶음 응답이 올바르지 않습니다.")
        for stage, entry in zip(stages, entries):
            if entry[0] == "ok" and entry[1] != stage.source.size:
                raise ValueError("묶음 응답의 크기가 확인한 원본과 다릅니다.")
        self._advance()

    def _advance(self):
        while self.left == 0:
            self._finish_entry()
            self.index += 1
            if self.index >= len(self.entries):
                return
            status, sent, _ = self.entries[self.index]
            self.left, self.ok = sent, status == "ok"
            if self.ok:
                try:
                    self.stages[self.index].open()
                except Exception as error:
                    self.failures[self.index] = error
                    self.ok = False

    def _finish_entry(self):
        if self.index < 0 or self.index >= len(self.entries):
            return
        status, sent, digest = self.entries[self.index]
        if status == "ok" and self.index not in self.failures:
            try:
                self.stages[self.index].seal(sent, digest)
            except Exception as error:
                self.failures[self.index] = error

    def feed(self, block):
        view, position = memoryview(block), 0
        while position < len(view):
            if self.index >= len(self.entries):
                raise ValueError("묶음에 예상보다 많은 데이터가 들어 있습니다.")
            take = min(self.left, len(view) - position)
            chunk = view[position:position + take]
            if self.ok and self.index not in self.failures:
                try:
                    self.stages[self.index].write(chunk)
                except Exception as error:
                    self.failures[self.index] = error
            position += take
            self.left -= take
            if self.left == 0:
                self._advance()

    def finish(self):
        self._advance()
        if self.index < len(self.entries) or self.left:
            raise ValueError("묶음의 데이터가 예상보다 적습니다.")


def download_bundle(exchange, database, destination, entries, allow_unknown, cancel, peer, on_bytes=None):
    """Receive several small files with one request and one receipt. entries: [(item, pair)].

    Returns {index in entries: TransferResult}. Each file is checked, conflict-tested and published on its own,
    exactly like a single download; a failure of one file never fails the others.
    """
    results, stages = {}, []
    try:
        for number, (item, pair) in enumerate(entries):
            stage = StagedDownload(database, pair, destination, item, allow_unknown)
            stage.number = number
            try:
                early = stage.begin()
            except (Changed, FileNotFoundError) as error:
                results[number] = TransferResult("보류", str(error))
                continue
            except Exception as error:
                results[number] = TransferResult("실패", str(error))
                continue
            if early is not None:
                results[number] = early
                continue
            stages.append(stage)
        if not stages:
            return results
        request = [[stage.item.source_path, state_values(stage.source)] for stage in stages]
        splitter = None

        def on_reply(reply):
            nonlocal splitter
            splitter = BundleSplitter(stages, reply["entries"])

        def receive(block):
            if on_bytes is not None:
                on_bytes(len(block))
            splitter.feed(block)

        try:
            reply = exchange("fetchmany", folder=".", items=request, on_reply=on_reply, receive=receive)
            if splitter is None:
                splitter = BundleSplitter(stages, reply["entries"])
            splitter.finish()
        except (Changed, FileNotFoundError) as error:
            for stage in stages:
                results[stage.number] = TransferResult("보류", str(error))
            return results
        except Exception as error:
            for stage in stages:
                results[stage.number] = TransferResult("실패", str(error))
            return results
        receipts = []
        for index, stage in enumerate(stages):
            status = splitter.entries[index][0]
            if status == "busy":
                give_way(peer, stage.item)
                results[stage.number] = TransferResult("보류", BUSY_REASON)
            elif status != "ok":
                results[stage.number] = TransferResult("보류", "묶음을 만드는 동안 원본이 변경되거나 사라졌습니다.")
            elif index in splitter.failures:
                results[stage.number] = TransferResult("실패", str(splitter.failures[index]))
            else:
                try:
                    result = stage.commit(None, cancel, record=False)
                except (Changed, FileNotFoundError) as error:
                    result = TransferResult("보류", str(error))
                except Exception as error:
                    result = TransferResult("실패", str(error))
                results[stage.number] = result
                if result.status in ("성공", "건너뜀"):
                    receipts.append((stage, result))
        if receipts:
            try:
                with database:  # 파일마다 기록하면 디스크 동기화가 파일 수만큼 일어난다. 묶음 하나를 한 번에 기록한다.
                    database.executemany("INSERT OR REPLACE INTO copies VALUES (?, ?)",
                                         [(stage.pair, stage.incoming) for stage, _ in receipts])
            except sqlite3.Error:
                for stage, result in receipts:
                    results[stage.number] = replace(result, reason=f"{result.reason} 전송 기준 기록을 저장하지 못했습니다.")
        if receipts and peer is not None:
            note = " 상대편의 전송 기준 기록을 갱신하지 못했습니다."
            items = [[stage.item.source_path, state_values(stage.source), stage.incoming] for stage, _ in receipts]
            try:
                recorded = exchange("receiptmany", folder=".", items=items).get("recorded")
            except Exception:
                recorded = None
            for position, (stage, result) in enumerate(receipts):
                if not (isinstance(recorded, list) and len(recorded) == len(receipts) and recorded[position] is True):
                    results[stage.number] = replace(result, reason=f"{result.reason}{note}")
        return results
    finally:
        for stage in stages:
            stage.cleanup()


def can_bundle(item):
    source = item.source
    return (item.result is None and source is not None and source.regular
            and 0 <= source.size <= SMALL_FILE_BYTES)


def split_bundles(items):
    """Group consecutive plan items into bundles of small files; everything else stays alone.

    A bundle ends at MAX_BUNDLE_ITEMS files, MAX_BUNDLE_BYTES, or when its request would pass the size budget.
    Returns a list of lists; a list with several items is a bundle.
    """
    groups, current, size, request = [], [], 0, 0

    def close():
        nonlocal current, size, request
        if current:
            groups.append(current)
        current, size, request = [], 0, 0

    for item in items:
        if not can_bundle(item):
            close()
            groups.append([item])
            continue
        cost = len(item.source_path.encode("utf-8")) + 140  # 경로 + 7개 숫자의 상태 + 구분 기호
        if current and (len(current) >= MAX_BUNDLE_ITEMS or size + item.source.size > MAX_BUNDLE_BYTES
                        or request + cost > BUNDLE_REQUEST_BYTES):
            close()
        current.append(item)
        size += item.source.size
        request += cost
    close()
    return groups


def execute_bundle(exchange, db_path, endpoint, scope, destination, group, allow_unknown=False,
                   cancel=None, *, peer=None, on_bytes=None):
    """Download one bundle of small files. Returns [(source_path, TransferResult)] in the group's order."""
    with closing(baseline_db(db_path)) as database:
        entries = []
        for item in group:
            pair = (peer_baseline_key(*peer, item.source_path) if peer is not None
                    else json.dumps([endpoint, scope, item.source_path,
                                     os.path.normcase(str(destination / item.relative))]))
            entries.append((item, pair))
        try:
            if cancel is not None and cancel.is_set():
                raise Changed("사용자가 전송을 중단했습니다.")
            results = download_bundle(exchange, database, destination, entries, allow_unknown, cancel, peer, on_bytes)
        except Changed as error:
            results = {number: TransferResult("보류", str(error)) for number in range(len(group))}
        out = [(item.source_path, results.get(number) or TransferResult("실패", "묶음 전송 결과를 받지 못했습니다."))
               for number, item in enumerate(group)]
        try:
            with database:
                database.executemany("INSERT INTO transfer_log (source, status, reason) VALUES (?, ?, ?)",
                                     [(path, result.status, result.reason) for path, result in out])
        except sqlite3.Error:
            out = [(path, replace(result, reason=f"{result.reason} 전송 결과를 기록하지 못했습니다."))
                   for path, result in out]
        return out


def execute_download(exchange, db_path, endpoint, scope, destination, plan, allow_unknown=False,
                     cancel=None, *, peer=None, on_bytes=None):
    results = []
    with closing(baseline_db(db_path)) as database:
        for item in plan:
            result = item.result
            if result is None:
                pair = (peer_baseline_key(*peer, item.source_path) if peer is not None
                        else json.dumps([endpoint, scope, item.source_path,
                                         os.path.normcase(str(destination / item.relative))]))
                try:
                    if cancel is not None and cancel.is_set():
                        raise Changed("사용자가 전송을 중단했습니다.")
                    result = download_one(exchange, database, pair, destination, item, allow_unknown, cancel, peer, on_bytes)
                except (Changed, FileNotFoundError) as error:
                    result = TransferResult("보류", str(error))
                except Exception as error:
                    result = TransferResult("실패", str(error))
            try:
                with database:
                    database.execute("INSERT INTO transfer_log (source, status, reason) VALUES (?, ?, ?)",
                                     (item.source_path, result.status, result.reason))
            except sqlite3.Error:
                result = replace(result, reason=f"{result.reason} 전송 결과를 기록하지 못했습니다.")
            results.append((item.source_path, result))
    return results
