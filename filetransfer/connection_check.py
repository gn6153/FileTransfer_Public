"""Readiness checks scoped to app-owned dummy files and the configured roots."""
from ftplib import all_errors, error_perm, error_proto, error_reply, error_temp
from io import BytesIO
import ssl
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .relay import (
    InvalidSignature, PeerProbeRejected, PeerUnavailable, RelayDirectoryLimit, connect, exchange_request,
    names_in,
)
from .transfer import require_local_folder
from .security import audit


STEPS = {
    "server": ("서버 도달", "호스트·포트와 네트워크 연결을 확인하세요."),
    "tls": ("TLS 및 인증서", "서버의 명시적 FTPS와 인증서 신뢰 설정을 확인하세요."),
    "login": ("FTPS 로그인", "계정과 비밀번호, NAS의 FTPS 사용 권한을 확인하세요."),
    "folder": ("NAS 폴더 진입", "FileZilla 오른쪽 원격 경로와 진입 권한을 확인하세요."),
    "list": ("NAS 폴더 목록", "목록 권한과 수동형 FTPS 데이터 포트를 확인하세요."),
    "write": ("NAS 임시 파일 생성", "중계 폴더 쓰기 권한과 NAS 여유 공간을 확인하세요."),
    "read": ("NAS 임시 파일 읽기", "중계 폴더 읽기 권한과 데이터 연결을 확인하세요."),
    "rename": ("NAS 임시 파일 이름 변경", "중계 폴더에서 이름 변경 권한을 확인하세요."),
    "delete": ("NAS 임시 파일 삭제", "중계 폴더에서 삭제 권한을 확인하세요."),
    "local": ("내 작업 폴더 읽기·쓰기", "이 Windows 계정의 폴더 권한과 여유 공간을 확인하세요."),
    "peer": ("상대 앱 응답·공유 키", "상대 사무실, 같은 NAS 폴더, 공유 키와 PC 시간을 확인하세요."),
}


def list_failure_detail(error):
    command = getattr(error, "list_command", "MLSD")
    if isinstance(error, (error_perm, error_proto, error_reply, error_temp)):
        reply = " ".join(str(error).split())[:220]
        return f"{command} · 서버 응답 {reply}"
    if isinstance(error, TimeoutError):
        return f"{command} · 데이터 연결 또는 서버 응답 시간 초과"
    if isinstance(error, ssl.SSLError):
        return f"{command} · 데이터 연결 TLS 오류 ({error.reason or type(error).__name__})"
    if isinstance(error, RelayDirectoryLimit):
        return f"{command} · 중계 폴더의 항목 수가 한도를 초과했습니다."
    code = getattr(error, "winerror", None) or getattr(error, "errno", None)
    return f"{command} · {type(error).__name__}" + (f" (오류 {code})" if code else "")


def check_connection(settings, password, key, progress, *, peer=True):
    with connect(settings, password, progress) as ftp:
        progress("list")
        existing = names_in(ftp)
        first, second = (f"pending-{uuid4().hex}.tmp" for _ in range(2))
        if first == second or first in existing or second in existing:
            raise ValueError("검사용 임시 이름을 확보하지 못했습니다.")
        content = b"FileTransfer connection test\n"
        cleanup_names = (first,)
        try:
            progress("write")
            ftp.storbinary(f"STOR {first}", BytesIO(content))
            progress("read")
            received = bytearray()

            def receive(block):
                if len(received) + len(block) > len(content):
                    raise ValueError("검사용 파일의 크기가 달라졌습니다.")
                received.extend(block)

            ftp.retrbinary(f"RETR {first}", receive)
            if received != content:
                raise ValueError("검사용 파일의 내용이 달라졌습니다.")
            progress("rename")
            cleanup_names = (first, second)
            ftp.rename(first, second)
            cleanup_names = (second,)
            progress("delete")
            ftp.delete(second)
            cleanup_names = ()
        finally:
            if cleanup_names:
                # Use a fresh verified session after a failed data transfer.
                try:
                    with connect(settings, password) as cleanup:
                        present = names_in(cleanup)
                        for name in cleanup_names:
                            if name in present:
                                cleanup.delete(name)
                except (*all_errors, RelayDirectoryLimit):
                    audit("connection_check_cleanup_failed")
    progress("local")
    require_local_folder(settings.root)
    with NamedTemporaryFile(dir=settings.root, prefix=".filetransfer-check-") as test:
        test.write(content)
        test.seek(0)
        if test.read() != content:
            raise OSError("검사용 파일을 다시 읽지 못했습니다.")
    if not peer:
        return ""
    progress("peer")
    try:
        exchange_request(settings, password, key, "probe", wait=10)
    except PeerUnavailable:
        return "상대 연결 대기 · 응답이 없어 공유 키는 미확인입니다. 상대 앱을 켠 뒤 다시 검사하세요."
    except InvalidSignature:
        return "상대 응답 인증 실패 · 두 PC의 공유 키를 확인하세요."
    except PeerProbeRejected:
        return "상대 요청 확인 필요 · 인증된 응답이 없습니다. 양쪽 버전, 공유 키와 PC 시간을 확인하세요."
    return "상대 응답 확인 · 공유 키 일치"
