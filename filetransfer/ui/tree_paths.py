from pathlib import Path, PurePosixPath, PureWindowsPath


def relative_file_path(key):
    value = key.as_posix() if isinstance(key, Path) else key
    if not isinstance(value, str) or "\\" in value or ":" in value:
        raise ValueError("선택한 폴더 안의 상대 경로만 사용할 수 있습니다.")
    relative = PurePosixPath(value)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ValueError("선택한 폴더 안의 상대 경로만 사용할 수 있습니다.")
    return Path(*relative.parts)


def file_key(path):
    return relative_file_path(path).as_posix()


def parent_key(key):
    return key.rpartition("/")[0]


def unique_selection(keys):
    paths = [(file_key(key), PureWindowsPath(relative_file_path(key))) for key in keys]
    selected = {path for _, path in paths}
    kept = {}
    for key, path in paths:
        if not any(parent in selected for parent in path.parents):
            kept.setdefault(path, key)
    return tuple(kept.values())


def restore_open_paths(keys, is_folder, load):
    restored = set()
    folded = set()
    for key in sorted(keys, key=lambda item: (item.count("/"), item)):
        parent = parent_key(key)
        if (not parent or parent.casefold() in folded) and is_folder(key):
            load(key)
            restored.add(key)
            folded.add(key.casefold())
    return restored
