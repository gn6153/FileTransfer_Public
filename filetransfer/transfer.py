from dataclasses import dataclass, replace
from itertools import islice
import os
from pathlib import Path
import shutil
import stat
import tempfile
from threading import Event
import time


@dataclass(frozen=True)
class FileState:
    size: int
    modified_ns: int
    created_or_changed_ns: int
    device: int
    inode: int
    mode: int
    reparse: bool

    @classmethod
    def from_stat(cls, info):
        return cls(info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                   info.st_dev, info.st_ino, info.st_mode, is_reparse_point(info))

    @property
    def regular(self):
        return stat.S_ISREG(self.mode) and not self.reparse

    @property
    def directory(self):
        return stat.S_ISDIR(self.mode) and not self.reparse


@dataclass(frozen=True)
class TransferResult:
    status: str
    reason: str
    action: str | None = None


def comparable_to(expected, opened):
    """The state of an opened file in the terms of the path-based state it is compared with.

    On Windows lstat reports the creation time where fstat reports the change time, and lstat marks .exe, .bat, .cmd and
    .com files as executable from their names while an open handle has no such bit. Everything else (type, size,
    modification time, volume, file id, read-only bit, reparse point) is still compared.
    """
    if os.name != "nt":
        return opened
    return replace(opened, created_or_changed_ns=expected.created_or_changed_ns,
                   mode=opened.mode | (expected.mode & 0o111))


def is_reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def inspect_file(path: Path):
    try:
        return FileState.from_stat(path.lstat())
    except FileNotFoundError:
        return None


# 폴더 보기 상태를 저장하는 운영체제 파일. 작업 내용이 아니라서 목록에서도 전송에서도 뺀다.
JUNK_NAMES = {"thumbs.db", "ehthumbs.db", "ehthumbs_vista.db", "desktop.ini", ".ds_store"}


def is_junk_name(name):
    folded = name.casefold()
    return folded in JUNK_NAMES or folded.startswith("._")


def list_files(folder: Path, *, limit=None):
    entries = {}
    candidates = folder.iterdir()
    if limit is not None:
        candidates = list(islice(candidates, limit + 1))
        if len(candidates) > limit:
            raise ValueError("폴더의 항목 수가 조회 한도를 초과합니다.")
    for path in sorted(candidates, key=lambda item: item.name.casefold()):
        if is_junk_name(path.name):
            continue
        state = inspect_file(path)
        if state is not None and (state.regular or state.directory):
            entries[path.name] = state
    return entries


def require_local_folder(folder: Path):
    for path in (*reversed(folder.parents), folder):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
            raise OSError(f"일반 폴더에만 접근할 수 있습니다. {path}")


POLICIES = {
    "new": "신규 파일만",
    "all": "전체 덮어쓰기",
    "newer": "신규 + 더 최신이면 덮어쓰기",
}


def allows_copy(policy, source, target):
    return target is None or policy == "all" or (policy == "newer" and source.modified_ns > target.modified_ns)


SKIP_REASONS = {
    "new": "대상에 이미 파일이 있어 건너뛰었습니다. 신규 파일만 복사합니다.",
    "newer": "원본 수정 시각이 더 최신이 아니어서 대상 파일을 유지했습니다.",
}


def apply_policy(plan, policy):
    """Mark same-name files the chosen rule would not overwrite as skipped. Works on any plan item."""
    result = []
    for item in plan:
        if (item.result is None and item.source is not None and item.target is not None
                and item.source.regular and item.target.regular and not allows_copy(policy, item.source, item.target)):
            reason = ("수정 시각과 크기가 같아 대상 파일을 유지했습니다." if same_file_metadata(item.source, item.target)
                      else SKIP_REASONS[policy])
            item = replace(item, result=TransferResult("건너뜀", reason))
        result.append(item)
    return result


def nothing_to_receive(source, target):
    """For the lists only: same size, and this PC's file is not older. Pulling it would at most put an older date
    on the same-sized file, so "differences" views and selections leave it out. The transfer rules are unchanged."""
    return (source is not None and target is not None and source.regular and target.regular
            and source.size == target.size and target.modified_ns >= source.modified_ns)


def same_file_metadata(source, target):
    return (source is not None and target is not None and source.regular and target.regular
            and source.modified_ns == target.modified_ns and source.size == target.size)


def publish_staged(temporary, target, expected_target):
    require_local_folder(target.parent)
    if inspect_file(target) != expected_target:
        return TransferResult("보류", "최종 반영 전 대상이 변경되거나 사라졌습니다.")
    if expected_target is None:
        try:
            if os.name == "nt":
                temporary.rename(target)
            else:
                os.link(temporary, target)
        except FileExistsError:
            return TransferResult("보류", "최종 반영 시 같은 이름의 대상이 생겼습니다.")
    else:
        temporary.replace(target)
    if expected_target is None:
        return TransferResult("성공", f"새 파일을 복사했습니다. {target}", "신규 복사")
    return TransferResult("성공", f"기존 파일을 덮어썼습니다. {target}", "덮어쓰기")


@dataclass(frozen=True)
class BatchItem:
    relative: Path
    source: FileState | None = None
    target: FileState | None = None
    result: TransferResult | None = None


def check_target_folders(root, relative, create=False):
    require_local_folder(root)
    folder = root
    for part in relative.parts:
        folder /= part
        state = inspect_file(folder)
        if state is None:
            if not create:
                return
            folder.mkdir(exist_ok=True)
            state = inspect_file(folder)
        if state is None or not state.directory:
            raise OSError(f"대상 폴더 경로에 같은 이름의 파일이나 링크가 있습니다. {folder}")


def plan_batch(source, target, names, policy):
    require_local_folder(source)
    require_local_folder(target)
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("원본과 대상은 서로 포함되지 않는 폴더여야 합니다.")
    pending = [Path(name) for name in reversed(names)]
    if any(not path.parts or path.anchor or ".." in path.parts for path in pending):
        raise ValueError("전송 항목은 선택한 폴더 안의 상대 경로여야 합니다.")
    plan = []
    while pending:
        relative = pending.pop()
        path = source / relative
        try:
            require_local_folder(path.parent)
            state = inspect_file(path)
            if state is None:
                result = TransferResult("보류", "원본이 사라졌습니다.")
            elif state.directory:
                children = sorted((child for child in path.iterdir() if not is_junk_name(child.name)),
                                  key=lambda child: child.name.casefold(), reverse=True)
                if children:
                    pending.extend(relative / child.name for child in children)
                    continue
                check_target_folders(target, relative.parent)
                dest = inspect_file(target / relative)
                if dest is None:
                    plan.append(BatchItem(relative, state))
                    continue
                if dest.directory:
                    result = TransferResult("건너뜀", "대상에 같은 경로의 폴더가 있습니다.")
                else:
                    result = TransferResult("실패", "같은 경로의 대상 항목이 일반 폴더가 아닙니다.")
            elif not state.regular:
                result = TransferResult("건너뜀", "일반 파일이나 폴더에 해당하지 않습니다.")
            else:
                check_target_folders(target, relative.parent)
                dest = inspect_file(target / relative)
                if dest is not None and not dest.regular:
                    result = TransferResult("실패", "같은 경로의 대상 항목이 일반 파일이 아닙니다.")
                elif allows_copy(policy, state, dest):
                    plan.append(BatchItem(relative, state, dest))
                    continue
                else:
                    reason = {
                        "new": "대상에 이미 파일이 있어 건너뛰었습니다. 신규 파일만 복사합니다.",
                        "newer": "원본 수정 시각이 더 최신이 아니어서 대상 파일을 유지했습니다.",
                    }[policy]
                    if same_file_metadata(state, dest):
                        reason = "수정 시각과 크기가 같아 대상 파일을 유지했습니다."
                    plan.append(BatchItem(relative, state, dest, TransferResult("건너뜀", reason)))
                    continue
        except OSError as error:
            result = TransferResult("실패", str(error))
        plan.append(BatchItem(relative, result=result))
    return plan


STOPPED_REASON = "사용자가 중단했습니다."


class Stopped(Exception):
    """The user stopped the work at a safe point (between files, bundles or list pages)."""


class TransferControl:
    """Pause and stop, honoured only between whole files, bundles or list pages, never in the middle of one."""

    def __init__(self):
        self.paused = Event()
        self.stopped = Event()

    def reset(self):
        self.paused.clear()
        self.stopped.clear()

    def checkpoint(self):
        """Wait here while paused. False means stop now."""
        while self.paused.is_set() and not self.stopped.is_set():
            time.sleep(0.1)
        return not self.stopped.is_set()


def execute_batch(source, target, plan, *, progress=None, on_result=None, on_start=None, control=None):
    results = []
    count = sum(item.result is None for item in plan)
    current = 0
    total = sum(max(1, item.source.size) if item.source.regular else 1
                for item in plan if item.result is None)
    completed = 0
    for item in plan:
        result = item.result
        if result is None and control is not None and not control.checkpoint():
            result = TransferResult("보류", STOPPED_REASON)
        if result is None:
            current += 1
            if on_start is not None:
                on_start((item.relative, current, count))
            weight = max(1, item.source.size) if item.source.regular else 1
            try:
                source_path, target_path = source / item.relative, target / item.relative
                require_local_folder(source_path.parent)
                if inspect_file(source_path) != item.source:
                    result = TransferResult("보류", "확인 후 원본이 변경되거나 사라졌습니다.")
                else:
                    check_target_folders(target, item.relative.parent, create=True)
                    if item.source.directory:
                        try:
                            target_path.mkdir()
                        except FileExistsError:
                            result = TransferResult("보류", "확인 후 같은 경로의 대상 항목이 생겼습니다.")
                        else:
                            result = TransferResult("성공", "대상에 빈 폴더를 만들었습니다.", "폴더 생성")
                    else:
                        def report_file(copied, _):
                            progress(completed + min(copied, weight), total)

                        result = copy_file(source_path, target_path, item.source, item.target,
                                           progress=report_file if progress else None)
            except FileNotFoundError as error:
                result = TransferResult("보류", str(error))
            except (OSError, ValueError, OverflowError) as error:
                result = TransferResult("실패", str(error))
            completed += weight
            if progress:
                progress(completed, total)
        entry = (item.relative, result)
        results.append(entry)
        if on_result is not None:
            on_result(entry)
    return results


def copy_file(source: Path, target: Path, expected_source: FileState,
              expected_target: FileState | None, *, progress=None) -> TransferResult:
    temporary = None

    def stage_and_publish():
        nonlocal temporary
        require_local_folder(source.parent)
        require_local_folder(target.parent)
        if inspect_file(source) != expected_source:
            return TransferResult("보류", "확인 후 원본이 변경되거나 사라졌습니다.")
        if not expected_source.regular:
            return TransferResult("실패", "원본은 일반 파일이어야 합니다.")
        if expected_target is not None and not expected_target.regular:
            return TransferResult("실패", "같은 이름의 대상 항목이 일반 파일이 아닙니다.")
        if inspect_file(target) != expected_target:
            return TransferResult("보류", "확인 후 대상이 변경되었습니다.")

        with source.open("rb") as reader:
            opened_source = FileState.from_stat(os.fstat(reader.fileno()))
            # On Windows fstat reports change time where lstat reports creation time.
            comparable_source = comparable_to(expected_source, opened_source)
            if comparable_source != expected_source:
                return TransferResult("보류", "열린 원본이 확인한 파일과 다릅니다.")
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".transfer-", suffix=".tmp",
                delete=False,
            ) as writer:
                temporary = Path(writer.name)
                if progress is None:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                else:
                    copied = 0
                    while block := reader.read(1024 * 1024):
                        writer.write(block)
                        copied += len(block)
                        progress(copied, expected_source.size)
                writer.flush()
                os.fsync(writer.fileno())
            if FileState.from_stat(os.fstat(reader.fileno())) != opened_source:
                return TransferResult("보류", "복사 중 원본이 변경되었습니다.")

        os.utime(temporary, ns=(expected_source.modified_ns, expected_source.modified_ns))
        require_local_folder(source.parent)
        require_local_folder(target.parent)
        if inspect_file(source) != expected_source:
            return TransferResult("보류", "최종 반영 전 원본이 변경되거나 사라졌습니다.")
        return publish_staged(temporary, target, expected_target)

    result = TransferResult("실패", "전송을 완료하지 못했습니다.")
    try:
        result = stage_and_publish()
    except FileNotFoundError as error:
        result = TransferResult("보류", f"전송 중 파일 또는 폴더가 사라졌습니다. {error}")
    except OSError as error:
        result = TransferResult("실패", f"파일을 읽거나 쓸 수 없습니다. {error}")
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                result = replace(result, reason=f"{result.reason} 임시 파일 정리 실패. {error}")
    return result
