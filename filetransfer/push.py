"""Sending: ask the other office to pull exactly what the user here approved.

No new way of writing files exists. The receiving PC runs its ordinary pull (plan, temporary file, SHA-256,
publish, conflict baseline) against the sending PC, and the rules in this module decide whether it may start:

  - only when the person at the receiving PC allowed it for this run, and its app is not working;
  - only new files, or files whose source is newer than the receiving one - never over a newer file;
  - general transfer, videos and animation data only; render sequences and assets are refused;
  - only files that are still exactly what the sender saw when approving, on both sides.

Messages (signed, replay-checked like every request):
  sender -> receiver   push (offer), pushstatus, pushstop
  receiver -> sender   pushplan (the approved file list), then the usual manifest / fetch / verify / receipt
"""
from pathlib import Path, PurePosixPath
import re
from threading import Event, Lock
import time
from uuid import uuid4

from .remote_copy import (
    MAX_PLAN_ITEMS, Changed, DownloadItem, fetch_manifest, relative_path, source_manifest, state_from_values,
    state_values, wanted_range,
)
from .security import audit
from .sequence import SHOT_FOLDERS, allowed_file, drive_manifest, safe_name
from .path_help import name_reason, unusable_name
from .transfer import FileState, TransferResult, check_target_folders, same_file_metadata


PUSH_ACTIONS = ("push", "pushplan", "pushstatus", "pushstop")
PUSH_RULES = {"new": "신규 파일만", "newer": "신규 + 더 최신이면 덮어쓰기"}
PAGE = 500                  # 한 응답에 담는 파일 목록·결과 줄 수
STATUS_SECONDS = 5          # 보내는 쪽이 받는 쪽의 진행을 묻는 간격
ANSWER_SECONDS = 90         # 받는 쪽 화면이 이 시간 안에 시작하지 않으면 보내기를 거둔다
UNKNOWN_ANSWERS = 5         # "모른다"는 답이 연달아 이만큼 와야 놓친 것으로 본다(같은 사무실의 다른 PC가 대신 답했을 수 있다)
LOST_ANSWERS = 3            # 연달아 이만큼 응답이 없으면 연결이 끊긴 것으로 본다
TRIES, RETRY_SECONDS = 3, 2  # 읽기만 하는 요청은 한 번 끊겨도 전체를 버리지 않고 다시 묻는다
STATUSES = ("성공", "건너뜀", "보류", "실패")
REFUSALS = {
    "off": "{other}에서 받기를 허용하지 않았습니다. {other} PC에서 '{sender} 보내는 파일 받기'를 켜면 보낼 수 있습니다.",
    "busy": "{other} PC가 지금 사용 중입니다(전송 중이거나 확인 창이 열려 있습니다). 끝난 뒤 다시 보내세요.",
    "unsupported": "{other}의 FileTransfer가 보내기를 지원하지 않습니다. 새 버전으로 설치해 주세요.",
    "rules": "{other}의 FileTransfer가 규칙에 맞지 않는 요청이라 받지 않았습니다.",
}
SOURCE_CHANGED = "보낸 뒤 원본이 바뀌어 받지 않았습니다. 다시 비교해 보내세요."
TARGET_CHANGED = "보낸 뒤 받는 쪽 파일이 바뀌어 덮지 않았습니다. 다시 비교해 보내세요."
UNFINISHED = "받는 쪽에서 처리하기 전에 끝나 보내지 못했습니다."
LOST_TRACK = ("{other}가 이 보내기의 진행을 알려 주지 않았습니다. {other}의 다른 PC가 받았거나 앱이 다시 시작되었을 수 있습니다. "
              "{other}에서 결과를 확인하세요. 받지 못했다면 다시 비교해 보내세요.")


def subject(office):
    """서울이 / 광주가"""
    return office + ("이" if office == "서울" else "가")


class Refused(OSError):
    """The other office did not take the offer; nothing was written there."""

    def __init__(self, code, other="상대", mine="이 PC"):
        super().__init__(REFUSALS.get(code, REFUSALS["rules"]).format(other=other, sender=subject(mine)))
        self.code = code


def again(read, control=None):
    """Run a request that changes nothing, once more after a dropped connection. Never used for writing."""
    for attempt in range(1, TRIES + 1):
        try:
            return read()
        except OSError as error:
            if attempt == TRIES or (control is not None and control.stopped.is_set()) or unanswered(error):
                raise
            time.sleep(RETRY_SECONDS)


def unanswered(error):
    """The other app took no part at all (closed, or it dropped the request): asking again will not help."""
    return type(error).__name__ == "PeerUnavailable" or "요청 처리가 중단" in str(error)


class Incoming:
    def __init__(self, push_id, area, base, rule, count):
        self.id, self.area, self.base, self.rule, self.count = push_id, area, base, rule, count
        self.state = "waiting"      # waiting -> running -> done, or refused
        self.reason = ""
        self.results = []           # [path from base, status, reason, action]
        self.total = count
        self.current = ""
        self.offered = time.monotonic()
        self.stop_wanted = Event()
        self.control = None


class PushHub:
    """What the file-providing thread and the window share. Memory only."""

    def __init__(self):
        self.lock = Lock()
        self.allow = False          # 이 PC가 상대의 보내기를 받는지. 실행할 때마다 묻는다
        self.incoming = None
        self.outbox = {}            # 내가 보내는 중인 것: {id: [[path, source, target], ...]}

    # -- 받는 쪽 ------------------------------------------------------------
    def pending_offer(self):
        with self.lock:
            offer = self.incoming
            return offer if offer is not None and offer.state == "waiting" else None

    def start(self, offer, control):
        with self.lock:
            if offer.state != "waiting":
                return False
            offer.state, offer.control = "running", control
        audit("push_accepted")
        return True

    def refuse(self, offer, code):
        with self.lock:
            if offer.state in ("waiting", "running"):
                offer.state, offer.reason = "refused", code
        audit("push_rejected")

    def add_result(self, offer, path, result):
        with self.lock:
            offer.results.append([PurePosixPath(*Path(path).parts).as_posix(), result.status,
                                  result.reason[:600], result.action or ""])

    def finish(self, offer, reason=""):
        with self.lock:
            if offer.state != "refused":
                offer.state, offer.reason = "done", reason[:600]
            offer.control = None

    # -- 상대의 요청 --------------------------------------------------------
    def handle(self, request):
        """Answer one verified push request. Runs on the file-providing thread and touches no file."""
        action, push_id = request["action"], request.get("push")
        if not isinstance(push_id, str) or not re.fullmatch(r"[0-9a-f]{32}", push_id):
            raise ValueError("보내기 요청이 올바르지 않습니다.")
        after = request.get("offset", 0)   # 목록의 "after"(문자열 커서)와 다른 값이다
        if type(after) is not int or after < 0:
            raise ValueError("보내기 요청이 올바르지 않습니다.")
        with self.lock:
            if action == "push":
                return self._offer(push_id, request)
            if action == "pushplan":
                items = self.outbox.get(push_id)
                if items is None:
                    audit("push_plan_gone")   # 보낸 쪽이 이 보내기를 모른다(이미 끝났거나 다른 실행)
                    return {"refused": "gone"}
                following = after + PAGE
                return {"items": items[after:following], **({"next": following} if following < len(items) else {})}
            offer = self.incoming
            if offer is None or offer.id != push_id:
                return {"state": "unknown"}
            if action == "pushstop":
                offer.stop_wanted.set()
                if offer.state == "waiting":
                    offer.state, offer.reason = "refused", "stopped"
                elif offer.control is not None:
                    offer.control.paused.clear()
                    offer.control.stopped.set()
                return {}
            results = offer.results[after:after + PAGE]
            return {"state": offer.state, "reason": offer.reason, "done": len(offer.results), "total": offer.total,
                    "current": offer.current[:260], "results": results,
                    "more": after + len(results) < len(offer.results)}

    def _offer(self, push_id, request):
        area, rule, count = request.get("area"), request.get("rule"), request.get("count")
        if (area not in (None, "drive") or rule not in PUSH_RULES or type(count) is not int
                or not 0 < count <= MAX_PLAN_ITEMS or not isinstance(request.get("folder"), str)):
            raise ValueError("보내기 요청이 올바르지 않습니다.")
        if not self.allow:
            audit("push_rejected")
            return {"refused": "off"}
        if self.incoming is not None and self.incoming.id == push_id:
            return {"accepted": True}  # 답을 못 받아 다시 물었다. 같은 보내기를 두 번 하지 않는다
        if self.incoming is not None and self.incoming.state in ("waiting", "running"):
            audit("push_rejected")
            return {"refused": "busy"}
        self.incoming = Incoming(push_id, area, request["folder"], rule, count)
        return {"accepted": True}


# -- 받는 쪽 -----------------------------------------------------------------
def check_offer(area, base, items):
    """The sender's list as {path from the work root: (source state, target state or None)}, or ValueError when
    anything in it is outside what sending may touch."""
    base_parts = relative_path(base).parts
    shots = videos = False
    if area == "drive":
        videos = len(base_parts) == 3 and base_parts[1:] == ("editorial", "mov")
        shots = len(base_parts) == 3 and base_parts[1] == "shots"
        if not (videos or shots) or not all(safe_name(part) for part in base_parts):
            raise ValueError("보낼 수 없는 폴더입니다.")
    elif area is not None:
        raise ValueError("보낼 수 없는 폴더입니다.")
    approved = {}
    for entry in items:
        if not isinstance(entry, list) or len(entry) != 3 or not isinstance(entry[0], str):
            raise ValueError("보내기 목록이 올바르지 않습니다.")
        parts = PurePosixPath(entry[0]).parts
        if parts[:len(base_parts)] != base_parts or len(parts) <= len(base_parts) or ".." in parts \
                or PurePosixPath(entry[0]).is_absolute() or entry[0] != "/".join(parts):
            raise ValueError("보내기 목록에 폴더 밖의 경로가 있습니다.")
        # 보내는 쪽은 저장할 수 없는 이름을 목록에 넣지 않는다. 들어 있으면 경로를 만들기 전에 거절한다.
        relative_path(entry[0])
        if unusable_name(entry[0]) is not None:
            raise ValueError("보내기 목록에 저장할 수 없는 이름이 있습니다.")
        if area == "drive" and not (allowed_file(parts) and (
                videos or (len(parts) > 5 and parts[1] == "shots" and parts[4] in SHOT_FOLDERS))):
            raise ValueError("영상과 애니데이터만 보낼 수 있습니다.")
        if entry[0] in approved:
            raise ValueError("보내기 목록에 같은 파일이 두 번 있습니다.")
        approved[entry[0]] = (state_from_values(entry[1]),
                              None if entry[2] is None else state_from_values(entry[2]))
    return approved


def reconcile(plan, approved, rule):
    """Hold back everything that is no longer what the sender approved, and never go over a newer file."""
    checked = []
    for item in plan:
        if item.result is None:
            seen = approved.get(item.source_path)
            result = None
            if seen is None or (item.source.regular and item.source != seen[0]) \
                    or item.source.directory != seen[0].directory:
                result = TransferResult("보류", SOURCE_CHANGED)
            elif item.target != seen[1]:
                result = TransferResult("보류", TARGET_CHANGED)
            elif item.target is not None and not (
                    rule == "newer" and item.source.modified_ns > item.target.modified_ns):
                result = TransferResult("건너뜀", "받는 쪽 파일이 더 최신이거나 규칙에 해당하지 않아 그대로 두었습니다.")
            if result is not None:
                item = DownloadItem(item.source_path, item.relative, item.source, item.target, result)
        checked.append(item)
    return checked


def receive(hub, offer, remote, site, control, progress=None, on_result=None, on_start=None, on_plan=None):
    """Pull what the sender approved into this PC. Returns (target folder, [(path, TransferResult)])."""
    try:
        if site is None:
            raise Refused("rules")
        items, after = [], 0
        while after is not None:
            reply = again(lambda: remote.exchange("pushplan", folder=".", push=offer.id, offset=after), control)
            if reply.get("refused"):
                code = reply["refused"] if isinstance(reply["refused"], str) and reply["refused"].isalpha() else "?"
                raise ValueError(f"보내는 쪽에서 보내기를 거두었습니다. (사유 코드 {code[:12]})")
            items += reply["items"]
            after = reply.get("next")
            if len(items) > offer.count:
                raise ValueError("보내기 목록이 알린 것보다 많습니다.")
        try:
            approved = check_offer(offer.area, offer.base, items)
        except (ValueError, TypeError):
            hub.refuse(offer, "rules")
            raise
        base = relative_path(offer.base)
        target_root = site.local_root.joinpath(*base.parts)
        inside = [PurePosixPath(path).relative_to(base) for path in approved]
        if offer.area == "drive":
            # 컷·영상 폴더 이름으로 묻고 승인한 파일만 남긴다.
            names, only = list(dict.fromkeys(path.parts[0] for path in inside)), set(approved)
        else:
            names, only = [path.as_posix() for path in inside], None   # 승인한 파일만 폴더별로 묻는다
        plan = again(lambda: site.plan(target_root, names, "all", base.as_posix(), only=only, control=control), control)
        plan = reconcile(plan, approved, offer.rule)
        offer.total = len(plan)
        if on_plan is not None:
            on_plan(plan, target_root)
        if offer.area is None and any(item.result is None for item in plan):
            check_target_folders(site.local_root, Path(*base.parts), create=True)  # 없는 상위 폴더는 만든다

        def note_start(entry):
            offer.current = str(entry[0])
            if on_start is not None:
                on_start(entry)

        def note_result(entry):
            hub.add_result(offer, *entry)
            if on_result is not None:
                on_result(entry)

        results = site.execute(target_root, plan, progress=progress, on_result=note_result, on_start=note_start,
                               allow_unknown=offer.rule == "newer", control=control)
    except BaseException as error:
        hub.finish(offer, str(error) or type(error).__name__)
        raise
    hub.finish(offer)
    return target_root, results


# -- 보내는 쪽 ---------------------------------------------------------------
def local_exchange(root, area):
    """This PC's own files, listed with the same code that answers the other office."""
    def exchange(action, **fields):
        request = {"action": action, **fields}
        return drive_manifest(root, request) if area == "drive" else source_manifest(root, request)
    return exchange


def plan_send(local_root, area, remote_exchange, base, names, rule, only=None, progress=None):
    """What sending the chosen names of `base` would do, from both sides as they are now. Writes nothing."""
    old = bool(only) and any("_old" in path.casefold().split("/") for path in only)
    asked = wanted_range(base, only)
    # 펼친 목록에서 고른 항목은 "a/b.txt"처럼 아래 폴더에 있다. 폴더별로 나누어 묻는다.
    groups = {}
    for name in names:
        chosen = PurePosixPath(name)
        groups.setdefault(chosen.parent.as_posix(), []).append(chosen.name)
    mine, theirs = [], []
    for inner, tops in groups.items():
        folder = (PurePosixPath(base) / inner).as_posix()
        mine += fetch_manifest(local_exchange(Path(local_root), area), folder, tops, progress, old=old,
                               asset_range=asked)["entries"]
        try:
            theirs += again(lambda: fetch_manifest(remote_exchange, folder, tops, progress, old=old,
                                                   asset_range=asked))["entries"]
        except (Changed, FileNotFoundError):
            pass   # 상대에 그 폴더가 아직 없다
    targets = {path.casefold(): FileState(**state) for path, state in theirs if state}
    filled = {"/".join(path.split("/")[:count]) for path in targets for count in range(1, path.count("/") + 1)}
    origin = relative_path(base)
    plan, seen = [], set()
    for path, state in mine:
        if only is not None and path not in only:
            continue
        relative = Path(*PurePosixPath(path).relative_to(origin).parts)
        bad = unusable_name(path)
        if bad is not None:
            plan.append(DownloadItem(path, relative, result=TransferResult("보류", name_reason(bad))))
            continue
        if path.casefold() in seen:
            raise ValueError("받는 쪽에서 이름이 겹치는 파일은 함께 보낼 수 없습니다.")
        seen.add(path.casefold())
        source = FileState(**state) if state else None
        target = targets.get(path.casefold())
        result = None
        if source is None:
            result = TransferResult("보류", "원본이 사라졌습니다.")
        elif source.directory and ((target is not None and target.directory) or path.casefold() in filled):
            result = TransferResult("건너뜀", "받는 쪽에 같은 폴더가 있습니다.")
        elif not (source.directory or source.regular) or (
                target is not None and not (source.regular and target.regular)):
            result = TransferResult("보류", "같은 경로에 일반 파일 또는 폴더와 유형이 다른 항목이 있습니다.")
        elif target is not None and not (rule == "newer" and source.modified_ns > target.modified_ns):
            reason = ("수정 시각과 크기가 같아 대상 파일을 유지했습니다." if same_file_metadata(source, target)
                      else "대상에 이미 파일이 있어 건너뛰었습니다. 신규 파일만 보냅니다." if rule == "new"
                      else "원본 수정 시각이 더 최신이 아니어서 대상 파일을 유지했습니다.")
            result = TransferResult("건너뜀", reason)
        plan.append(DownloadItem(path, relative, source, target, result))
    if len(plan) > MAX_PLAN_ITEMS:
        raise ValueError(f"한 번에 {MAX_PLAN_ITEMS:,}개까지 보낼 수 있습니다. 나누어 보내세요.")
    return plan


def send(hub, remote, area, base, rule, plan, control, on_result=None, progress=None, wait=None):
    """Offer an approved plan and follow it until the other office is done. [(path, TransferResult)] in plan order."""
    wait = wait or control.stopped.wait
    pending = [item for item in plan if item.result is None]
    done = {}

    def keep(path, result):
        done[path] = result
        if on_result is not None:
            on_result((path, result))

    for item in plan:
        if item.result is not None:
            keep(item.relative, item.result)
    if pending:
        push_id = uuid4().hex
        hub.outbox[push_id] = [[item.source_path, state_values(item.source),
                                None if item.target is None else state_values(item.target)] for item in pending]
        try:
            follow(hub, remote, push_id, area, base, rule, pending, control, keep, progress, wait)
        finally:
            hub.outbox.pop(push_id, None)
    return [(item.relative, done[item.relative]) for item in plan]


def follow(hub, remote, push_id, area, base, rule, pending, control, keep, progress, wait):
    other, mine = remote.office, remote.my_office
    waiting = {item.relative.as_posix(): item.relative for item in pending}
    try:
        reply = again(lambda: remote.exchange("push", folder=base, push=push_id, area=area, rule=rule,
                                              count=len(pending)), control)
    except OSError as error:
        if "요청 처리가 중단" in str(error):  # 상대가 요청을 읽었지만 답하지 못했다: 예전 버전이다
            raise Refused("unsupported", other, mine) from error
        if unanswered(error):
            raise OSError(f"{other} 앱이 응답하지 않았습니다. {other}의 FileTransfer가 켜져 있고 새 버전인지 확인하세요.") from error
        raise
    if reply.get("refused"):
        raise Refused(reply["refused"], other, mine)
    seen, lost, unknown, stopped_sent, started = 0, 0, 0, False, time.monotonic()
    problem = ""
    while True:
        if control.stopped.is_set() and not stopped_sent:
            stopped_sent = True
            try:
                again(lambda: remote.exchange("pushstop", folder=".", push=push_id))
            except OSError:
                pass
        try:
            status = remote.exchange("pushstatus", folder=".", push=push_id, offset=seen)
            lost = 0
        except OSError:
            lost += 1
            if lost >= LOST_ANSWERS:
                problem = f"{other}의 응답이 끊겼습니다. 이미 받은 파일은 남습니다. 다시 비교해 보내세요."
                break
            time.sleep(1)
            continue
        for row in status.get("results", ()):
            seen += 1
            if (isinstance(row, list) and len(row) == 4 and row[0] in waiting and row[1] in STATUSES
                    and isinstance(row[2], str) and isinstance(row[3], str)):
                keep(waiting.pop(row[0]), TransferResult(row[1], row[2], row[3] or None))
        if progress is not None:
            progress(status.get("done", 0), status.get("total", len(pending)), status.get("current", ""),
                     status.get("state"))
        state = status.get("state")
        if state == "refused":
            if status.get("reason") == "stopped":
                problem = "사용자가 중단했습니다."
                break
            raise Refused(status.get("reason"), other, mine)
        if state == "unknown":
            # 같은 사무실의 다른 PC가 상태 질문을 먼저 집어 "모른다"고 답했을 수 있다. 몇 번 더 묻고 나서 놓친 것으로 본다.
            unknown += 1
            if unknown >= UNKNOWN_ANSWERS:
                problem = LOST_TRACK.format(other=other)
                break
            wait(STATUS_SECONDS)
            continue
        unknown = 0
        if state == "done" and not status.get("more"):
            problem = status.get("reason", "")
            break
        if state == "waiting" and time.monotonic() - started >= ANSWER_SECONDS:
            try:
                remote.exchange("pushstop", folder=".", push=push_id)
            except OSError:
                pass
            raise Refused("busy", other, mine)
        if not status.get("more"):
            # 중단을 눌렀으면 상대가 끝낼 때까지 간격을 두고 계속 묻는다.
            if control.stopped.is_set():
                time.sleep(1)
            else:
                wait(STATUS_SECONDS)
    for relative in waiting.values():
        keep(relative, TransferResult("보류", problem or UNFINISHED))
