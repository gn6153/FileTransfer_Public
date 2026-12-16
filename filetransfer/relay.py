"""Browse and copy approved office files through an explicit FTPS share."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from ftplib import FTP_TLS, all_errors, error_perm, error_proto, error_reply, error_temp
from getpass import getpass
import hmac
from io import BytesIO
import json
import math
from pathlib import Path
import re
from secrets import token_hex
import ssl
import sqlite3
from threading import Event, Lock
import time
from uuid import uuid4

from . import receiving
from .push import PUSH_ACTIONS, PushHub
from .remote_copy import (
    Changed, MAX_CURSOR, PathDenied, baseline_path, folder_identity, folder_page, record_peer_receipt,
    record_peer_receipts, relative_path, remote_entries, respond, verify_folder_identity,
)
from .security import ReplayWindow, audit, configure_audit, state_path
from .sequence import check_drive_request, drive_manifest, drive_page
from .transfer import require_local_folder
from .ftps_trust import PinnedFTP, tls_context
from .timing import configure_timing, record


LIMIT = 4 * 1024 * 1024
REQUEST_LIMIT = 64 * 1024
REQUESTS_PER_POLL = 8
MAX_SELECTIONS = 256
MAX_RELAY_ENTRIES = 8192
TTL = 120
OFFICES = {"seoul": "서울", "gwangju": "광주"}
REQUEST_NAME = re.compile(r"request-((seoul|gwangju)-[0-9a-f]{32})\.json")
RELAY_ARTIFACT = re.compile(
    r"(?:(?:request|working|reply)-(?:seoul-|gwangju-)?[0-9a-f]{32}\.json"
    r"|data-(?:seoul-|gwangju-)?[0-9a-f]{32}\.bin|pending-[0-9a-f]{32}\.tmp)"
)
RETENTION = 24 * 60 * 60
IDLE_POLL = 4          # 평상시 요청 확인 간격(초)
ACTIVE_POLL = 1        # 요청을 처리한 직후의 확인 간격(초)
ACTIVE_WINDOW = 60     # 마지막 요청 뒤 이 시간(초) 동안만 빠르게 확인한다
CLIENT_POLL = 1        # 내가 보낸 요청의 응답을 기다리는 동안의 확인 간격(초)
LIVENESS_AFTER = 15    # 이 시간(초) 넘게 쉰 연결은 쓰기 전에 NOOP으로 살아 있는지 확인한다
LINK_IDLE_CLOSE = 600  # 이 시간(초) 넘게 안 쓴 연결은 닫고 새로 연다(서버 쪽에서 반쯤 끊긴 세션 방지)
NETWORK_ERRORS = (OSError, EOFError, error_temp, error_reply, error_proto)


class InvalidSignature(ValueError):
    pass


class OversizedRequest(ValueError):
    pass


class InterruptedResponse(Exception):
    def __init__(self, *artifacts):
        super().__init__("FTPS data session interrupted")
        self.artifacts = artifacts


class RelayDisconnected(Exception):
    pass


class RelayDirectoryLimit(ValueError):
    pass


def other_office(office):
    return "gwangju" if office == "seoul" else "seoul"


def encode(message, key):
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    signature = hmac.digest(key, payload.encode(), "sha256").hex()
    data = json.dumps([payload, signature], ensure_ascii=False).encode()
    if len(data) > LIMIT:
        raise ValueError("폴더 목록이 전송 한도를 초과했습니다.")
    return data


def decode(data, key):
    payload, signature = json.loads(data)
    if not isinstance(payload, str) or not isinstance(signature, str):
        raise ValueError("잘못된 메시지 형식입니다.")
    expected = hmac.digest(key, payload.encode(), "sha256").hex()
    if not re.fullmatch(r"[0-9a-f]{64}", signature) or not hmac.compare_digest(signature, expected):
        raise InvalidSignature("메시지 인증에 실패했습니다.")
    message = json.loads(payload)
    if not isinstance(message, dict):
        raise ValueError("잘못된 메시지 형식입니다.")
    return message


@contextmanager
def connect(settings, password, progress=None):
    pin = getattr(settings, "pin", None)
    client = (PinnedFTP(pin, timeout=12) if pin else
              FTP_TLS(context=tls_context(settings.ca_file), timeout=12))
    report = progress or (lambda _stage: None)
    with client as ftp:
        report("server")
        ftp.connect(settings.host, settings.port)
        report("tls")
        ftp.auth()
        report("login")
        ftp.login(settings.user, password)
        ftp.prot_p()
        report("folder")
        ftp.cwd(settings.remote)
        yield ftp


class CleanFailure(Exception):
    """An error found while the FTPS connection is still in sync. The connection can be kept."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


class RelayLink:
    """One FTPS control connection kept open between uses.

    One user at a time: the lock serializes every use, so a control connection is never used by two
    threads together. Give each role (file providing, own requests) its own link. The connection is
    opened (TLS, certificate check, login) only when there is none or the old one is dead. After any
    error while it is in use it is closed, because a half-finished transfer leaves it out of sync.
    """

    def __init__(self, settings, password, name):
        self.settings = settings
        self.password = password
        self.name = name
        self.lock = Lock()
        self.ftp = None
        self.manager = None
        self.last_used = 0.0
        self.opened = 0

    def _open(self, reason):
        stamps = {}
        started = last = time.perf_counter()

        def stage(name):
            nonlocal last
            now = time.perf_counter()
            stamps[name] = now - last
            last = now

        manager = connect(self.settings, self.password, stage)
        try:
            ftp = manager.__enter__()
        except BaseException:
            record("connect_failed", link=self.name, reason=reason, seconds=time.perf_counter() - started)
            raise
        self.manager, self.ftp = manager, ftp
        self.opened += 1
        total = time.perf_counter() - started
        # connect()는 각 단계를 "시작할 때" 알린다. 그래서 단계 신호 사이의 시간이 앞 단계의 소요 시간이다.
        tcp, handshake, login = stamps.get("tls", 0.0), stamps.get("login", 0.0), stamps.get("folder", 0.0)
        record("connect", link=self.name, reason=reason, seconds=total, tcp=tcp, tls=handshake, login=login,
               cwd=max(0.0, total - sum(stamps.values())))

    def _drop(self):
        manager, self.manager, self.ftp = self.manager, None, None
        if manager is not None:
            with suppress(*all_errors, ssl.SSLError):
                manager.__exit__(None, None, None)

    def _live(self):
        now = time.monotonic()
        if self.ftp is not None and now - self.last_used > LINK_IDLE_CLOSE:
            self._drop()
        if self.ftp is not None and now - self.last_used > LIVENESS_AFTER:
            started = time.perf_counter()
            try:
                self.ftp.voidcmd("NOOP")
            except (*all_errors, ssl.SSLError):
                record("link_dead", link=self.name, idle=now - self.last_used)
                self._drop()
            else:
                record("liveness", link=self.name, seconds=time.perf_counter() - started)
        if self.ftp is None:
            self._open("reconnect" if self.opened else "first")
        return self.ftp

    @contextmanager
    def session(self):
        with self.lock:
            ftp = self._live()
            try:
                yield ftp
            except CleanFailure as clean:
                self.last_used = time.monotonic()
                raise clean.error from None
            except BaseException:
                self._drop()
                raise
            self.last_used = time.monotonic()

    def close(self):
        with self.lock:
            self._drop()


@contextmanager
def open_session(link, settings, password):
    """The FTPS connection for one step: the kept link if there is one, otherwise a one-time connection."""
    if link is not None:
        with link.session() as ftp:
            yield ftp
        return
    try:
        with connect(settings, password) as ftp:
            yield ftp
    except CleanFailure as clean:
        raise clean.error from None


def next_poll(now, active_until):
    """Seconds to wait before the next check for requests: quick while in use, slow when idle."""
    return ACTIVE_POLL if now < active_until else IDLE_POLL


def download(ftp, name, limit=LIMIT):
    buffer = BytesIO()

    def receive(block):
        if buffer.tell() + len(block) > limit:
            raise OversizedRequest("메시지 크기가 허용 범위를 초과했습니다.")
        buffer.write(block)

    ftp.retrbinary(f"RETR {name}", receive)
    return buffer.getvalue()


def request_size(ftp, name):
    if not hasattr(ftp, "size"):
        return None
    ftp.voidcmd("TYPE I")
    try:
        return ftp.size(name)
    except error_perm as error:
        if str(error)[:3] in ("500", "502", "504", "550"):
            return None
        raise


def publish(ftp, name, data):
    publish_stream(ftp, name, BytesIO(data))


def publish_stream(ftp, name, reader, on_block=None):
    temporary = f"pending-{uuid4().hex}.tmp"
    try:
        if on_block is None:
            ftp.storbinary(f"STOR {temporary}", reader)
        else:
            ftp.storbinary(f"STOR {temporary}", reader, blocksize=1024 * 1024, callback=on_block)
        ftp.rename(temporary, name)
    except Changed as error:
        raise InterruptedResponse(temporary) from error
    except NETWORK_ERRORS as error:
        if isinstance(error, error_temp) and str(error)[:3] in ("450", "451", "452"):
            delete_artifacts(ftp, (temporary,))
            audit("relay_capacity_or_request_failed")
            raise
        raise RelayDisconnected(temporary) from error
    except all_errors:
        delete_artifacts(ftp, (temporary,))
        raise


def relay_entries(ftp, facts):
    if not isinstance(ftp, FTP_TLS):
        return list(ftp.mlsd(facts=facts))
    entries = []

    def collect(line):
        if len(entries) >= MAX_RELAY_ENTRIES:
            raise RelayDirectoryLimit("중계 폴더의 항목 수가 한도를 초과했습니다.")
        fields, separator, name = line.partition(" ")
        if not separator:
            raise error_proto("Invalid MLSD response")
        attributes = dict(part.split("=", 1) for part in fields.lower().split(";") if "=" in part)
        entries.append((name, attributes))

    try:
        ftp.sendcmd(f"OPTS MLST {';'.join(facts)};")
    except (error_perm, *NETWORK_ERRORS) as error:
        # Some NAS servers implement MLSD with fixed facts and reject OPTS MLST.
        if not isinstance(error, error_perm) or str(error)[:3] not in {"500", "501", "502", "504"}:
            error.list_command = "OPTS MLST"
            raise
    # 앱의 중계 파일명은 영문·숫자뿐이다. 서버가 UTF-8이 아닌 한글 이름(예: CP949)을 목록에 보내도
    # 목록 읽기가 멈추지 않도록 목록만 latin-1로 읽는다. 앱 파일명 패턴에 맞지 않는 항목은 모두 무시된다.
    encoding = ftp.encoding
    ftp.encoding = "latin-1"
    try:
        ftp.retrlines("MLSD", collect)
        if entries and "type" in facts and any(not fields.get("type") for _, fields in entries):
            raise error_proto("MLSD 응답에 파일 종류 정보가 없습니다.")
    except UnicodeError as error:
        failure = error_proto("Invalid MLSD encoding")
        failure.list_command = "MLSD"
        raise failure from error
    except (error_perm, *NETWORK_ERRORS) as error:
        error.list_command = "MLSD"
        raise
    finally:
        ftp.encoding = encoding
    return entries


def names_in(ftp):
    return {name for name, facts in relay_entries(ftp, ["type"]) if facts.get("type") == "file"}


def delete_artifacts(ftp, names):
    existing = None
    for name in names:
        if RELAY_ARTIFACT.fullmatch(name):
            try:
                ftp.delete(name)
            except error_perm as error:
                # A missing artifact is routine, but some servers also use 550 for denied deletion.
                if str(error).startswith("550"):
                    try:
                        if existing is None:
                            existing = names_in(ftp)
                        if name not in existing:
                            continue
                    except (*all_errors, RelayDirectoryLimit):
                        pass
                audit("relay_cleanup_failed")
            except all_errors:
                audit("relay_cleanup_failed")


def expire_artifacts(ftp, now):
    for name, facts in relay_entries(ftp, ["type", "modify"]):
        if facts.get("type") != "file" or not RELAY_ARTIFACT.fullmatch(name):
            continue
        with suppress(KeyError, ValueError):
            modified = datetime.strptime(facts["modify"][:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            if now - modified.timestamp() > RETENTION:
                delete_artifacts(ftp, (name,))


def folder_rows(root, relative):
    path = relative_path(relative)
    folder = root.joinpath(*path.parts)
    identity = folder_identity(folder)
    rows = [
        [name, state.directory, state.modified_ns, state.size,
         state.created_or_changed_ns, state.device, state.inode, state.mode]
        for name, state in remote_entries(folder).items()
    ]
    verify_folder_identity(folder, identity)
    return rows


def mark_busy(root, manifest):
    """Tell the other office which of the listed files this PC is receiving right now."""
    busy = receiving.held(root, [path for path, _ in manifest["entries"]])
    return {**manifest, "busy": busy} if busy else manifest


def make_reply(root, request_id, data, key, upload=None, receipt=None, replay=None, drive=None, push=None):
    try:
        request = decode(data, key)
        now = time.time()
        stamp = request["time"]
        if request["id"] != request_id:
            audit("request_id_mismatch")
            return None
        if type(stamp) not in (float, int) or not math.isfinite(stamp):
            raise ValueError("invalid request time")
        if abs(now - stamp) > TTL:
            audit("request_expired")
            return None
        action = request.get("action", "list")
        relative = "." if action == "probe" else request["folder"]
        if action not in ("probe", "list", "manifest", "fetch", "verify", "receipt", "fetchmany", "receiptmany",
                          *PUSH_ACTIONS):
            raise ValueError("invalid request action")
        if action == "manifest" and (
            not isinstance(request.get("names"), list) or not 0 < len(request["names"]) <= MAX_SELECTIONS
        ):
            raise ValueError("invalid selection size")
        if request.get("area") not in (None, "drive"):
            raise ValueError("invalid area")
        after = request.get("after")
        if request.get("page") not in (None, True) or (
            after is not None and (not isinstance(after, str) or len(after) > MAX_CURSOR)
        ):
            raise ValueError("invalid page request")
    except InvalidSignature:
        audit("signature_mismatch")
        return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        audit("malformed_request")
        return None
    if replay is not None:
        try:
            rejected = replay.claim(request_id, stamp + TTL, now)
        except (OSError, sqlite3.Error):
            audit("replay_store_unavailable")
            return None
        if rejected:
            audit(rejected)
            return None
    try:
        relative_path(relative)
        if action in PUSH_ACTIONS:
            # 보내기 요청은 파일을 읽거나 쓰지 않는다. 받을지는 push.py의 규칙과 이 PC의 창이 정한다.
            return encode({"id": request_id, **(push(request) if push is not None else
                                                {"refused": "unsupported"})}, key)
        area_root = root
        if request.get("area") == "drive" and action != "probe":
            # 시퀀스 동기화: 작업 드라이브는 규칙에 맞는 경로만 열린다. 규칙은 요청마다 이곳에서 강제한다.
            if drive is None:
                audit("drive_unavailable")
                raise PathDenied("작업 드라이브가 설정되지 않았습니다.")
            area_root = drive
            if action == "manifest":
                return encode({"id": request_id, **mark_busy(drive, drive_manifest(drive, request))}, key)
            if action == "list":
                if request.get("page") is not True:
                    raise PathDenied("시퀀스 동기화에서 열 수 없는 경로입니다.")
                rows, following = drive_page(drive, relative, request.get("after"), old=request.get("old") is True)
                return encode({"id": request_id, "rows": rows, "root": str(drive),
                               **({"next": following} if following else {})}, key)
            check_drive_request(request)
        if action == "probe":
            fields = {}
        elif action == "fetch" and receiving.held(area_root, (relative,)):
            fields = {"busy": True}  # 내가 지금 받고 있는 파일은 상대에게 주지 않는다
        elif action in ("receipt", "receiptmany") and receipt is not None:
            fields = receipt(request) or {}
        else:
            # 목록 응답에는 제공하는 쪽 작업 폴더 경로를 함께 보낸다. 상대 화면에 경로를 보여 주기 위한 표시용이다.
            if action == "list" and request.get("page") is True:
                rows, following = folder_page(area_root, relative, request.get("after"))
                fields = {"rows": rows, "root": str(area_root), **({"next": following} if following else {})}
            else:
                fields = ({"rows": folder_rows(area_root, relative), "root": str(area_root)} if action == "list"
                      else respond(area_root, request, upload))
                if action == "manifest":
                    fields = mark_busy(area_root, fields)
        return encode({"id": request_id, **fields}, key)
    except (Changed, FileNotFoundError) as error:
        audit(f"request_changed_{action}_{type(error).__name__}")   # 어느 요청이 왜 "변경됨"으로 답했는지(진단용, 경로는 남기지 않는다)
        return encode({"id": request_id, "changed": "원본 항목이 변경되거나 사라졌습니다."}, key)
    except PathDenied:
        audit("path_denied")
        error = "허용된 작업 경로 안에서만 접근할 수 있습니다."
    except (*all_errors, KeyError, TypeError, ValueError, sqlite3.Error, RecursionError, OverflowError):
        audit("request_processing_failed")
        error = "원본 항목을 조회하거나 중계 폴더에 올릴 수 없습니다."
    return encode({"id": request_id, "error": error}, key)


def process_request(ftp, root, key, name, request_id, receipt=None, replay=None, drive=None, push=None):
    working = f"working-{request_id}.json"
    reply_name = f"reply-{request_id}.json"
    payload = f"data-{request_id}.bin"
    try:
        ftp.rename(name, working)
    except error_perm as error:
        if str(error).startswith("550"):
            return
        raise
    cleanup = True
    try:
        declared_size = request_size(ftp, working)
        if declared_size is not None and declared_size > REQUEST_LIMIT:
            audit("oversized_request")
            return
        try:
            data = download(ftp, working, REQUEST_LIMIT)
        except OversizedRequest as error:
            audit("oversized_request")
            raise InterruptedResponse() from error

        def upload(reader, callback):
            office = request_id.partition("-")[0]
            if sum(name.startswith(f"data-{office}-") for name in names_in(ftp)) >= 2:
                audit("relay_pending_payload_limit")
                raise ValueError("중계 대기 파일 한도를 초과했습니다.")
            publish_stream(ftp, payload, reader, callback)

        reply = make_reply(root, request_id, data, key,
                           upload, receipt, replay, drive, push)
        if reply is not None and working in names_in(ftp):
            publish(ftp, reply_name, reply)
        else:
            delete_artifacts(ftp, (payload,))
    except InterruptedResponse as error:
        cleanup = False
        raise InterruptedResponse(working, payload, *error.artifacts) from error
    except RelayDisconnected as error:
        cleanup = False
        raise RelayDisconnected(working, payload, *error.args) from error
    except NETWORK_ERRORS as error:
        if not isinstance(error, error_temp) or str(error)[:3] not in ("450", "451", "452"):
            cleanup = False
            raise RelayDisconnected(working, payload) from error
        raise
    finally:
        if cleanup:
            delete_artifacts(ftp, (working,))


def process_office_requests(ftp, root, key, office, stop=None, receipt=None, replay=None, cursor="", drive=None,
                            push=None):
    names = names_in(ftp)
    candidates = sorted(name for name in names if name.startswith(f"request-{office}-"))
    candidates.sort(key=lambda name: name <= cursor)
    for name in candidates[:REQUESTS_PER_POLL]:
        if stop is not None and stop.is_set():
            break
        cursor = name
        match = REQUEST_NAME.fullmatch(name)
        if not match:
            audit("malformed_request_name")
        elif f"reply-{match[1]}.json" in names or f"working-{match[1]}.json" in names:
            audit("duplicate_request")
            delete_artifacts(ftp, (name,))
        else:
            try:
                process_request(ftp, root, key, name, match[1], receipt, replay, drive, push)
            except error_perm:
                audit("request_permission_failed")
            except error_temp as error:
                if str(error)[:3] not in ("450", "451", "452"):
                    raise
                audit("relay_capacity_or_request_failed")
            except (InterruptedResponse, RelayDisconnected, RelayDirectoryLimit, *NETWORK_ERRORS):
                raise
            except Exception:
                audit("request_unexpected_failure")
    return cursor


def serve(settings, password, key, stop=None, status=None, hub=None):
    root = Path(settings.root).absolute()
    require_local_folder(root)
    root = root.resolve(strict=True)
    if root == Path(root.anchor):
        raise ValueError("드라이브 전체 대신 작업 폴더를 지정하세요.")
    root_identity = folder_identity(root)
    office = settings.office
    stop = stop if stop is not None else Event()
    receipt = None
    replay = ReplayWindow(state_path("relay-replay.sqlite3"))
    drive = None
    if getattr(settings, "drive", None):
        # 시퀀스 동기화용 작업 드라이브(예: S:\). 드라이브 전체가 열리는 것이 아니라 sequence.py의 경로 규칙에 맞는 곳만 열린다.
        drive = Path(settings.drive).absolute()
        require_local_folder(drive)
        drive = drive.resolve(strict=True)
    if settings.mode == "peer":
        receipt = lambda request: (record_peer_receipts if request["action"] == "receiptmany"
                                   else record_peer_receipt)(drive if request.get("area") == "drive" and drive else root,
                                                             key, request, baseline_path())
    print(f"{OFFICES[office]} 폴더 조회·전송 요청 대기 중. 종료하려면 Ctrl+C")
    link = RelayLink(settings, password, "serve")
    try:
        push = hub.handle if hub is not None and settings.mode == "peer" else None
        return _serve_loop(settings, link, root, root_identity, key, office, stop, status, receipt, replay, drive,
                           push)
    finally:
        link.close()


def _serve_loop(settings, link, root, root_identity, key, office, stop, status, receipt, replay, drive=None,
                push=None):
    next_cleanup = 0
    cursor = ""
    backoff = 3
    reconnecting = False
    interrupted = ()
    active_until = 0.0
    polls = 0
    poll_seconds = 0.0
    next_summary = time.monotonic() + 300
    while not stop.is_set():
        try:
            verify_folder_identity(root, root_identity)
            checked = time.perf_counter()
            with link.session() as ftp:
                if interrupted:
                    delete_artifacts(ftp, interrupted)
                    interrupted = ()
                if time.monotonic() >= next_cleanup:
                    expire_artifacts(ftp, time.time())
                    next_cleanup = time.monotonic() + 300
                handled = process_office_requests(ftp, root, key, office, stop, receipt, replay, cursor, drive, push)
            elapsed = time.perf_counter() - checked
            if handled != cursor:
                # 요청을 처리했다. 이어지는 요청에 빨리 답하도록 잠시 자주 확인한다.
                active_until = time.monotonic() + ACTIVE_WINDOW
                record("served", seconds=elapsed)
            else:
                polls += 1
                poll_seconds += elapsed
                if time.monotonic() >= next_summary:
                    # 요청 확인(대기 중 조회) 비용은 5분마다 건수와 평균만 남긴다.
                    record("idle_polls", count=polls, average=poll_seconds / polls)
                    polls, poll_seconds, next_summary = 0, 0.0, time.monotonic() + 300
            cursor = handled
        except InterruptedResponse as error:
            interrupted = error.artifacts
            if status:
                status("중단된 요청 정리 중 · 다시 연결")
            stop.wait(1)
            continue
        except (ssl.SSLCertVerificationError, error_perm):
            audit("relay_connection_rejected")
            raise
        except (*NETWORK_ERRORS, RelayDisconnected, RelayDirectoryLimit) as error:
            if isinstance(error, RelayDisconnected):
                interrupted = error.args
            too_many = isinstance(error, RelayDirectoryLimit)
            audit("relay_entry_limit" if too_many else "relay_connection_failed")
            notice = "중계 폴더 한도 초과" if too_many else "FTPS 연결 끊김"
            if status:
                status(f"{notice} · {backoff}초 뒤 재연결")
            else:
                print(f"{notice} · {backoff}초 뒤 재연결")
            reconnecting = True
            stop.wait(backoff)
            backoff = min(60, backoff * 2)
            continue
        except (Changed, PathDenied):
            # 작업 폴더(네트워크 드라이브 포함)가 없어졌거나 바뀌었다. 요청은 처리하지 않고 기다린다.
            # 원래 폴더가 돌아오면 다시 제공한다. 다른 폴더로 바뀐 경우에는 계속 거부한다(앱을 다시 실행해 확인).
            audit("work_root_unavailable")
            if status:
                status(f"작업 폴더에 접근할 수 없거나 바뀌었습니다 · {backoff}초 뒤 다시 확인")
            reconnecting = True
            stop.wait(backoff)
            backoff = min(60, backoff * 2)
            continue
        except Exception:
            # 예상하지 못한 오류 한 번으로 파일 제공이 영구히 멈추지 않게 한다. 연결은 닫혔으므로 새로 연다.
            audit("serve_unexpected_failure")
            if status:
                status(f"파일 제공 중 오류 · {backoff}초 뒤 다시 시도")
            reconnecting = True
            stop.wait(backoff)
            backoff = min(60, backoff * 2)
            continue
        if reconnecting:
            audit("relay_reconnected")
            if not status:
                print("FTPS에 다시 연결했습니다.")
        if status:
            status("FTPS 연결됨 · 파일 제공 대기 중")
        reconnecting = False
        backoff = 3
        stop.wait(next_poll(time.monotonic(), active_until))


def request_rows(settings, password, key, relative):
    return exchange_request(settings, password, key, "list", folder=relative)["rows"]


class PeerUnavailable(TimeoutError):
    pass


class PeerProbeRejected(ValueError):
    pass


def exchange_request(settings, password, key, action, *, receive=None, cancel=None, wait=None, link=None,
                     on_reply=None, start_wait=40, **fields):
    remote_office = other_office(getattr(settings, "office", "seoul"))
    remote_name = OFFICES[remote_office]
    request_id = f"{remote_office}-{uuid4().hex}"
    request_name = f"request-{request_id}.json"
    reply_name = f"reply-{request_id}.json"
    payload = f"data-{request_id}.bin"
    request = {"id": request_id, "time": time.time(), "action": action, **fields}
    deadline = time.monotonic() + (wait if wait is not None else
                                   3600 if action in ("fetch", "verify", "receipt", "fetchmany", "receiptmany")
                                   else start_wait)
    working = f"working-{request_id}.json"
    artifacts = [request_name, reply_name, working]
    start_deadline = time.monotonic() + start_wait
    started = False
    missing_polls = 0
    cleanup_needed = False
    if action in ("fetch", "fetchmany"):
        artifacts.append(payload)
    began = time.perf_counter()
    times = {"upload": 0.0, "wait": 0.0, "reply": 0.0, "payload": 0.0, "cleanup": 0.0}
    polls = 0
    outcome = "ok"
    try:
        if cancel is not None and cancel.is_set():
            raise Changed("사용자가 전송을 중단했습니다.")
        step = time.perf_counter()
        with open_session(link, settings, password) as ftp:
            request_data = encode(request, key)
            if len(request_data) > REQUEST_LIMIT:
                raise CleanFailure(ValueError("요청 크기 한도를 초과했습니다."))
            cleanup_needed = True
            publish(ftp, request_name, request_data)
        times["upload"] = time.perf_counter() - step
        waiting_since = time.perf_counter()
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise Changed("사용자가 전송을 중단했습니다.")
            polls += 1
            with open_session(link, settings, password) as ftp:
                names = names_in(ftp)
                started = started or working in names
                if reply_name in names:
                    times["wait"] = time.perf_counter() - waiting_since
                    step = time.perf_counter()
                    try:
                        reply = decode(download(ftp, reply_name), key)
                    except InvalidSignature as error:
                        audit("signature_mismatch")
                        raise CleanFailure(error) from error
                    except (ValueError, TypeError, OverflowError, RecursionError) as error:
                        audit("malformed_reply")
                        raise CleanFailure(error) from error
                    times["reply"] = time.perf_counter() - step
                    if reply.get("id") != request_id:
                        audit("reply_id_mismatch")
                        raise CleanFailure(ValueError("요청과 응답이 일치하지 않습니다."))
                    if "changed" in reply:
                        raise CleanFailure(Changed(reply["changed"]))
                    if "error" in reply:
                        raise CleanFailure(ValueError(reply["error"]))
                    if on_reply is not None:
                        on_reply(reply)
                    if receive is not None and reply.get("busy") is not True:  # 거절한 응답에는 본문이 없다
                        def receive_block(block):
                            if cancel is not None and cancel.is_set():
                                raise Changed("사용자가 전송을 중단했습니다.")
                            receive(block)

                        step = time.perf_counter()
                        ftp.retrbinary(f"RETR {payload}", receive_block, blocksize=1024 * 1024)
                        times["payload"] = time.perf_counter() - step
                    if cancel is not None and cancel.is_set():
                        raise CleanFailure(Changed("사용자가 전송을 중단했습니다."))
                    return reply
                if not started and time.monotonic() >= start_deadline:
                    break
                if (started or action == "probe") and not ({request_name, working} & names):
                    missing_polls += 1
                    if missing_polls >= 3:
                        if action == "probe":
                            raise CleanFailure(PeerProbeRejected("상대가 요청을 처리했지만 인증된 응답이 없습니다."))
                        raise CleanFailure(TimeoutError(f"{remote_name} 앱에서 요청 처리가 중단되었습니다. 다시 시도하세요."))
                else:
                    missing_polls = 0
            time.sleep(CLIENT_POLL)
        times["wait"] = time.perf_counter() - waiting_since
        outcome = "no_answer"
        raise PeerUnavailable(f"{remote_name} 앱이 응답하지 않았습니다.")
    except RelayDisconnected as error:
        outcome = "disconnected"
        audit("relay_client_connection_failed")
        artifacts.extend(error.args)
        raise OSError("FTPS 연결이 끊겼습니다. 다시 시도하세요.") from error
    except RelayDirectoryLimit:
        outcome = "entry_limit"
        audit("relay_entry_limit")
        raise
    except (*NETWORK_ERRORS, error_perm):
        outcome = "network_error"
        audit("relay_client_connection_failed")
        raise
    except BaseException:
        if outcome == "ok":
            outcome = "error"
        raise
    finally:
        if cleanup_needed:
            step = time.perf_counter()
            try:
                with open_session(link, settings, password) as ftp:
                    delete_artifacts(ftp, artifacts)
            except (*all_errors, RelayDirectoryLimit):
                audit("relay_cleanup_failed")
            times["cleanup"] = time.perf_counter() - step
        record("exchange", action=action, result=outcome, polls=polls,
               total=time.perf_counter() - began, **times)


def run_session(settings, password, key):
    """serve: headless file providing. peer: main comparison window plus file providing."""
    configure_audit()
    configure_timing()
    if settings.mode == "serve":
        serve(settings, password, key)
        return
    from .remote_site import RemoteSite
    from .ui.local import open_window

    stop = Event()
    service_updates = deque(maxlen=1)
    hub = PushHub()
    with ThreadPoolExecutor(max_workers=1) as worker:
        service = worker.submit(serve, settings, password, key, stop, service_updates.append, hub)
        remote = RemoteSite(settings, password, key, Event())
        drive = (RemoteSite(settings, password, key, remote.cancel, area="drive", link=remote.link)
                 if getattr(settings, "drive", None) else None)
        try:
            open_window(remote=remote, service=service, service_updates=service_updates, drive=drive, hub=hub)
        finally:
            stop.set()
            remote.close()


def main(argv=None):
    if argv is None:
        import sys

        argv = sys.argv[1:]
    if argv == ["--generate-key"]:
        print(token_hex(32))
        return
    parser = argparse.ArgumentParser(description=__doc__,
                                     epilog="Use --generate-key on its own to create a shared relay key.")
    parser.add_argument("mode", choices=("peer", "serve"))
    parser.add_argument("--office", choices=tuple(OFFICES), help="현재 PC의 사무실")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=200)
    parser.add_argument("--user", required=True)
    parser.add_argument("--remote", required=True, help="앱 전용 원격 중계 폴더")
    parser.add_argument("--root", help="전송에 사용할 현재 PC의 작업 폴더")
    parser.add_argument("--ca-file", help="서버 인증서 검증용 CA PEM 파일")
    settings = parser.parse_args(argv)
    if settings.mode in ("serve", "peer") and not settings.root:
        parser.error("serve와 peer에는 --root가 필요합니다.")
    if settings.mode == "peer" and not settings.office:
        parser.error("peer에는 --office가 필요합니다.")
    settings.office = settings.office or ("gwangju" if settings.mode == "serve" else "seoul")
    if settings.root:
        configured_root = Path(settings.root).absolute()
        if configured_root == Path(configured_root.anchor):
            parser.error("드라이브 전체 대신 작업 폴더를 지정하세요.")
        try:
            require_local_folder(configured_root)
        except OSError as error:
            parser.error(str(error))
        settings.root = configured_root.resolve(strict=True)
    password = getpass("FTPS password: ")
    try:
        key = bytes.fromhex(getpass("Relay key (64 hex characters): "))
        if len(key) != 32:
            raise ValueError("중계 키는 64자리 16진수여야 합니다.")
        run_session(settings, password, key)
    except KeyboardInterrupt:
        pass
    except (*all_errors, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
