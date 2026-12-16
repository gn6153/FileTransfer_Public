"""What to tell the user when a file could not be moved because of its path or name."""
import ntpath
from pathlib import PurePosixPath


HINT = "경로를 확인한 뒤 재시도해 주세요."
LONG_PATH = 248  # 긴 경로 지원이 꺼진 Windows에서 폴더를 만들 수 있는 한계


def unusable_name(path):
    """A name Windows cannot save (ends with a dot or space, reserved word or character), or None.

    A path that tries to leave the folder (absolute, "..", drive or backslash) is not a naming problem; the
    caller keeps refusing such a request as a whole.
    """
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part == ".." or ":" in part or "\\" in part for part in pure.parts):
        return None
    return next((part for part in pure.parts if ntpath.isreserved(part)), None)


def name_reason(name):
    return (f"Windows에서 저장할 수 없는 이름입니다: '{name}' (끝의 점·공백, CON 같은 예약어, 특수문자 \\ / : * ? \" < > |). "
            f"상대 쪽에서 이름을 바꾸고 {HINT}")


def explain(reason, target, source=None):
    """Add what to check to a failure that comes from the file system. Other reasons are left as they are."""
    if HINT in reason:
        return reason
    system = "[WinError" in reason or "[Errno" in reason or "사라졌" in reason or "작업 폴더" in reason
    if not system:
        return reason
    longest = max((str(path) for path in (target, source) if path), key=len, default="")
    if len(longest) >= LONG_PATH:
        return (f"{reason} 경로가 {len(longest)}자로 깁니다. 폴더·파일 이름을 줄이거나 두 PC의 Windows 긴 경로 지원을 켠 뒤 "
                f"재시도해 주세요. {HINT} {longest}")
    return f"{reason} {HINT} {target}"
