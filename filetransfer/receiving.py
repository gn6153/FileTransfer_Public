"""Files this PC is receiving right now, so the other office cannot pull them back at the same moment.

The providing service and the receiving job run in one process, so this lives in memory only: nothing is
written to the NAS and nothing survives the program. Paths are this PC's own files, which makes the normal
work folder and the work drive agree when they reach the same file.
"""
import os
from pathlib import PurePosixPath
from threading import Lock


BUSY_REASON = "상대 사무실에서 지금 이 파일을 받는 중이라 보류했습니다. 그쪽 전송이 끝난 뒤 다시 시도하세요."

_lock = Lock()
_paths = set()


def _keys(root, relatives):
    base = os.path.realpath(root)
    return {relative: os.path.normcase(os.path.join(base, *PurePosixPath(relative).parts)) for relative in relatives}


def hold(root, relatives):
    keys = _keys(root, relatives)
    with _lock:
        _paths.update(keys.values())


def release(root, relatives):
    keys = _keys(root, relatives)
    with _lock:
        _paths.difference_update(keys.values())


def held(root, relatives):
    """Which of these paths below root are being received."""
    with _lock:
        if not _paths:
            return []
        current = set(_paths)
    return [relative for relative, key in _keys(root, relatives).items() if key in current]
