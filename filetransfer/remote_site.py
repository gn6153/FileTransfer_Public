"""The other office as a data source for the main window.

The main window compares two work folders. Here the other office's folder is read through the
FTPS relay (list / manifest / verify / fetch / receipt), always pulling into this PC. Every
protection of the relay and download code is reused unchanged; this module only adapts it to the
folder-and-file-state interface the main window already uses.
"""
from dataclasses import replace
from ftplib import all_errors
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Event

from . import receiving
from .path_help import explain
from .relay import OFFICES, InvalidSignature, PeerUnavailable, RelayLink, exchange_request, other_office
from .remote_copy import (
    Changed, MAX_NAMES_PER_REQUEST, baseline_path, execute_bundle, execute_download, plan_download,
    sort_key, split_bundles,
)
from .timing import timed
from .transfer import STOPPED_REASON, FileState, Stopped, TransferResult


MAX_FOLDER_ENTRIES = 100_000  # 폴더 하나를 화면에 모두 불러올 수 있는 항목 수. 넘으면 일부만 보이지 않게 오류로 알린다.
MAX_TREE_ITEMS = 300_000     # 필터가 폴더 하위를 확인하려고 읽는 항목 한도. 넘으면 남은 폴더는 그대로 보여 준다
BUSY_PEER_WAIT = 900         # 전송 중 조회가 상대의 답을 기다리는 최대 시간(초)


class WaitCancelled(OSError):
    """The user pressed "조회 취소" while the other office had not answered yet."""


class PeerWaiting(OSError):
    """The other office's FileTransfer is not answering yet. A waiting state, not a failure."""


class RemoteError(OSError):
    pass


class RemotePath(PureWindowsPath):
    """Display path of the other office's work folder.

    It is a pure path on purpose: it has no file-system methods, so no local file code can touch it
    by accident. Only RemoteSite reads it.
    """


def state_from_row(row):
    # [name, directory, modified_ns, size, created_or_changed_ns, device, inode, mode]
    return FileState(size=row[3], modified_ns=row[2], created_or_changed_ns=row[4],
                     device=row[5], inode=row[6], mode=row[7], reparse=False)


class RemoteSite:
    def __init__(self, settings, password, key, cancel, area=None, link=None):
        self.settings = settings
        self.password = password
        self.key = key
        self.cancel = cancel
        self.area = area  # None: 일반 작업 폴더, "drive": 시퀀스 동기화용 작업 드라이브(규칙에 맞는 경로만)
        self.local_root = Path(settings.drive if area == "drive" else settings.root)
        self.my_office = OFFICES[settings.office]
        self.office = OFFICES[other_office(settings.office)]
        self.root = RemotePath(f"//{self.office}/{self.office} {'작업 드라이브' if area == 'drive' else '작업 폴더'}")
        self.scope = None
        self.listings = {}
        self.root_text = None
        self.note = None  # 화면에 진행을 알리는 함수(text). 오래 걸리는 조회·계획 중에 쓴다.
        self.activity = None  # 지금 받는 것의 단계와 받은 양. 화면이 읽어 멈춘 것처럼 보이지 않게 한다.
        self.patient = False  # 전송이 도는 동안의 조회: 상대가 큰 파일을 올리는 중이면 그 뒤에 답하므로 오래 기다린다
        # 내 요청용 FTPS 연결은 하나를 유지해 재사용한다. 파일 제공 쪽(serve)은 따로 자기 연결을 가진다.
        self.link = link or RelayLink(settings, password, "client")
        self.owns_link = link is None

    # -- 요청 ---------------------------------------------------------------
    def exchange(self, action, **fields):
        if self.area:
            fields["area"] = self.area
        if self.patient and action in ("list", "manifest"):
            fields["start_wait"] = BUSY_PEER_WAIT
        return exchange_request(self.settings, self.password, self.key, action, cancel=self.cancel,
                                link=self.link, **fields)

    def copy(self, link=None):
        """The same other office over a connection of its own, for what runs while the window keeps browsing."""
        return RemoteSite(self.settings, self.password, self.key, Event(), area=self.area, link=link)

    def close(self):
        if self.owns_link:
            self.link.close()

    def display(self, path):
        """Path text for the screen: the other office's real work folder when it has told us."""
        if self.root_text is None:
            return str(path)
        relative = PureWindowsPath(path).relative_to(self.root)
        return str(PureWindowsPath(self.root_text, *relative.parts))

    def posix(self, path):
        relative = PureWindowsPath(path).relative_to(self.root)
        return PurePosixPath(*relative.parts).as_posix()

    # -- 목록 ---------------------------------------------------------------
    def tell(self, text):
        if self.note is not None:
            self.note(text)

    def forget(self):
        self.listings.clear()

    def list_files(self, path, old=False):
        """Folder entries as {name: FileState}. Raises PeerWaiting while the other app is silent."""
        folder = self.posix(path)
        key = (folder, "old") if old else folder
        if key in self.listings:
            return self.listings[key]
        try:
            entries, after = {}, None
            while True:
                fields = {"folder": folder, "page": True}
                if after:
                    fields["after"] = after
                if old:
                    fields["old"] = True  # 동기화 화면에서 _old 폴더도 보기
                reply = self.exchange("list", **fields)
                text = reply.get("root")
                if isinstance(text, str) and 0 < len(text) <= 260 and text.isprintable():
                    self.root_text = text
                for row in reply["rows"]:
                    entries[row[0]] = state_from_row(row)
                if len(entries) > MAX_FOLDER_ENTRIES:
                    raise RemoteError(f"폴더 항목이 {MAX_FOLDER_ENTRIES:,}개를 넘어 모두 불러오지 못했습니다. 하위 폴더로 나누어 주세요.")
                following = reply.get("next")
                if not following:
                    break
                if following == after:
                    raise RemoteError("폴더 목록을 이어서 가져오지 못했습니다.")
                after = following
                self.tell(f"{self.office} 폴더 조회 중… {len(entries):,}개")
        except PeerUnavailable as error:
            raise PeerWaiting(str(error)) from error
        except RemoteError:
            raise
        except InvalidSignature as error:
            raise RemoteError("상대 응답의 서명이 맞지 않습니다. 공유 키와 PC 시간을 확인하세요.") from error
        except all_errors as error:
            # 서버가 돌려준 메시지는 화면에 옮기지 않는다. 예상 밖의 FTP 오류도 화면에서 처리할 수 있는 오류로 바꾼다.
            raise RemoteError(f"FTPS 요청에 실패했습니다. ({type(error).__name__}) 연결 설정과 NAS 폴더 권한을 확인하세요.") from error
        except (Changed, ValueError) as error:
            # 상대 폴더가 없거나 바뀐 경우(Changed)는 '없음'으로, 그 밖의 거부는 오류로 다룬다.
            if folder == "." or not isinstance(error, Changed):
                raise RemoteError(str(error)) from error
            raise FileNotFoundError(str(error)) from error
        self.listings[key] = entries
        return entries

    def entry(self, path):
        parent = path.parent
        try:
            return self.list_files(parent).get(path.name)
        except FileNotFoundError:
            return None

    def tree(self, base, names, stop=None):
        """Everything below the named folders of base: ({path from base: FileState}, names not fully read).

        Used to judge whether a folder holds anything a filter would show. It reads page by page, so a large
        folder takes long but does not time out. What was read stays valid when the user stops it, the other
        office stops answering, or the item limit is reached; the rest is reported unread and stays visible.
        """
        known, done, count = {}, set(), 0
        queue = [sorted(names, key=sort_key)[start:start + MAX_NAMES_PER_REQUEST]
                 for start in range(0, len(names), MAX_NAMES_PER_REQUEST)]
        halted = lambda: self.cancel.is_set() or (stop is not None and stop.is_set())
        while queue and not halted() and count <= MAX_TREE_ITEMS:
            group, after = queue.pop(0), None
            try:
                while not halted() and count <= MAX_TREE_ITEMS:
                    fields = {"folder": base, "names": group, "page": True}
                    if after:
                        fields["after"] = after
                    reply = self.exchange("manifest", **fields)
                    for path, state in reply["entries"]:
                        if state:
                            known[PurePosixPath(path).relative_to(base).as_posix()] = FileState(**state)
                    count += len(reply["entries"])
                    following = reply.get("next")
                    if not following:
                        done.update(group)
                        break
                    if following == after:
                        raise ValueError("폴더 목록을 이어서 가져오지 못했습니다.")
                    after = following
                    current = sort_key(PurePosixPath(following).relative_to(base).parts[0])
                    done.update(name for name in group if sort_key(name) < current)
                    self.tell(f"하위 항목 확인 중… 폴더 {len(done):,}/{len(names):,} · 항목 {count:,}개")
                self.tell(f"하위 항목 확인 중… 폴더 {len(done):,}/{len(names):,} · 항목 {count:,}개")
            except PeerUnavailable as error:
                if not known and not done:
                    raise PeerWaiting(str(error)) from error
                break
            except (Changed, ValueError, TypeError, KeyError):
                # 묶음 안의 한 폴더가 문제일 수 있다. 아직 못 읽은 폴더를 하나씩 확인한다.
                rest = [name for name in group if name not in done]
                if len(group) > 1:
                    queue[:0] = [[name] for name in rest]
        return known, set(names) - done

    # -- 전송 ---------------------------------------------------------------
    def plan(self, target_root, names, policy, base=".", only=None, control=None):
        plan = self._plan(target_root, names, policy, base, only, control)
        if self.area == "drive":
            from .sequence import allowed_file
            # 상대가 보낸 목록도 우리 쪽에서 규칙으로 다시 검사한다.
            if not all(allowed_file(PurePosixPath(item.source_path).parts) for item in plan if item.source is not None):
                raise ValueError("시퀀스 동기화 규칙 밖의 경로가 전송 계획에 들어 있어 중단했습니다.")
        return plan

    def prepare_target(self, target_root):
        """Create the receiving folders, only inside the sequence rules, only after the user approved the plan."""
        from .sequence import manifest_kind, safe_name
        from .transfer import check_target_folders
        relative = Path(target_root).relative_to(self.local_root)
        if (manifest_kind(relative.parts) is None or not all(safe_name(part) for part in relative.parts)):
            raise ValueError("시퀀스 동기화 규칙 밖의 폴더에는 받을 수 없습니다.")
        check_target_folders(self.local_root, relative, create=True)

    def _plan(self, target_root, names, policy, base=".", only=None, control=None):
        """Plan a pull of the selected names into target_root.

        names are relative to the folder being viewed (keys such as 'a/b.txt'). base is that viewed folder
        relative to the work root ('.' at the top). target_root is the same folder on this PC.
        """
        groups = {}
        for name in names:
            relative = PurePosixPath(name)
            groups.setdefault(relative.parent.as_posix(), []).append(relative.name)
        plan = []
        scope = None
        exchange = self.exchange
        for inner, tops in groups.items():
            prefix = Path(*PurePosixPath(inner).parts) if inner != "." else Path()
            folder = (PurePosixPath(base) / inner).as_posix()
            try:
                group_scope, items = plan_download(
                    exchange, folder, tops, target_root / prefix, policy,
                    only=only, progress=lambda count: self.planning(count, control),
                    missing_root_ok=True)  # 받는 쪽에 상위 폴더가 아직 없어도 계획할 수 있다(로컬 전송과 같다). 폴더는 승인 뒤 전송 때 만든다.
            except PeerUnavailable as error:
                raise PeerWaiting(str(error)) from error
            except all_errors as error:
                if isinstance(error, OSError):
                    raise
                raise RemoteError(f"FTPS 요청에 실패했습니다. ({type(error).__name__})") from error
            if scope is not None and group_scope != scope:
                raise ValueError("선택한 항목의 작업 범위가 서로 다릅니다.")
            scope = group_scope
            plan.extend(replace(item, relative=prefix / item.relative) for item in items)
        self.scope = scope
        return plan

    def planning(self, count, control):
        self.tell(f"전송 대상 확인 중… {count:,}개")
        if control is not None and not control.checkpoint():
            raise Stopped(STOPPED_REASON)

    def execute(self, target_root, plan, *, progress=None, on_result=None, on_start=None, allow_unknown=False,
                control=None):
        """Run an approved plan. Small files travel in bundles (one request for many files); big files,
        empty folders and lone files go one by one. Each file is still checked and published on its own."""
        pending = [item for item in plan if item.result is None]
        if pending and self.area == "drive":
            self.prepare_target(target_root)
        weight = lambda item: max(1, item.source.size) if item.source.regular else 1
        total = sum(weight(item) for item in pending)
        endpoint = [self.settings.host, self.settings.port, self.settings.user, self.settings.remote]
        exchange = self.exchange
        peer = (self.local_root, self.key)
        results = []
        state = {"completed": 0, "current": 0}

        def emit(item, result):
            if result.status in ("실패", "보류"):
                source = f"{self.root_text}\\{item.source_path}" if self.root_text else None
                result = replace(result, reason=explain(result.reason, target_root / item.relative, source))
            entry = (item.relative, result)
            results.append(entry)
            if on_result is not None:
                on_result(entry)

        def run(group):
            first = state["current"] + 1
            state["current"] += len(group)
            if on_start is not None:
                on_start((group[0].relative, first, len(pending)))
            group_weight = sum(weight(item) for item in group)
            received = [0]
            size = sum(item.source.size if item.source.regular else 0 for item in group)
            now = time.monotonic()
            # stage: send(상대가 NAS에 올리는 중) → receive(받는 중) → check(검사 중). 값은 통째로 바꿔 끼운다.
            info = {"stage": "send", "since": now, "started": now, "received": 0, "size": size,
                    "name": str(group[0].relative), "files": len(group), "number": first, "total": len(pending)}
            self.activity = info

            def on_bytes(count):
                received[0] += count
                current = self.activity
                stage = "check" if received[0] >= size else "receive"
                since = current["since"] if current["stage"] == stage else time.monotonic()
                self.activity = {**current, "stage": stage, "since": since, "received": received[0]}
                if progress is not None and received[0] < group_weight:  # 다 받은 시점은 아래에서 알린다
                    progress(state["completed"] + received[0], total)

            with timed("bundle" if len(group) > 1 else "download", files=len(group), size=size):
                if len(group) > 1:
                    outcome = execute_bundle(exchange, baseline_path(), endpoint, self.scope, target_root, group,
                                             allow_unknown, self.cancel, peer=peer, on_bytes=on_bytes)
                else:
                    outcome = execute_download(exchange, baseline_path(), endpoint, self.scope, target_root,
                                               group, allow_unknown, self.cancel, peer=peer, on_bytes=on_bytes)
            self.activity = None
            state["completed"] += group_weight
            if progress is not None:
                progress(state["completed"], total)
            for item, (_, result) in zip(group, outcome):
                emit(item, result)

        buffer = []

        def flush():
            for group in split_bundles(buffer):
                # 묶음(또는 파일)과 묶음 사이에서만 멈춘다. 받는 중인 것은 끝까지 마쳐 반영이 어긋나지 않게 한다.
                if control is not None and control.paused.is_set():
                    self.activity = {"stage": "paused"}
                if control is not None and not control.checkpoint():
                    self.activity = None
                    for item in group:
                        emit(item, TransferResult("보류", STOPPED_REASON))
                    continue
                run(group)
            buffer.clear()

        # 받는 동안에는 이 파일들을 상대에게 내주지 않는다. 일시 정지 중에도 아직 받는 중이다.
        files = [item.source_path for item in pending if not item.source.directory]
        receiving.hold(self.local_root, files)
        try:
            for item in plan:
                if item.result is None:
                    buffer.append(item)
                else:
                    flush()
                    emit(item, item.result)
            flush()
        finally:
            self.activity = None
            receiving.release(self.local_root, files)
        return results
