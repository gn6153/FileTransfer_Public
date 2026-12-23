"""ZIP에 넣을 라이선스 자료를 모으고 EXE 안의 실제 구성과 대조한다(빌드 스크립트가 호출).
- 파이썬 표준 라이브러리만 쓰는 프로젝트라 서드파티 파이썬 패키지는 없다. EXE(PyInstaller onefile) 안의 바이너리 목록을
  규칙표와 대조해, 규칙에 없는 바이너리와 전문이 없는 구성 요소를 INVENTORY.txt에 '확인 필요'로 적는다.
- 정확한 버전과 대조하지 않은 전문은 '검증 완료'로 적지 않는다."""
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKER = ".generated-by-collect_licenses"
# licenses/third_party/<폴더>: (종류, 수집 기준, 배포본의 정확한 버전과 대조했는가, 비고)
THIRD_PARTY = {
    "OpenSSL": ("원문", "3.0.0 Apache-2.0", False, "배포 EXE는 OpenSSL 3.5.9. 3.5.9 시점 LICENSE와 대조 못함"),
    "libffi": ("원문", "v3.4.6 태그", False, "배포 EXE의 libffi-8.dll 정확한 버전 대조 못함"),
    "Tcl-Tk": ("원문", "core-9-0-4 태그", True, "배포 EXE의 Tcl/Tk 9.0.4(tkinter patchlevel로 확인)와 같은 버전"),
    "SQLite": ("안내문", "-", False, "원문 아님(퍼블릭 도메인 고지문). 배포 EXE의 SQLite 버전은 3.50.4(개발 PC Python 기준)"),
    "libtommath": ("안내문", "-", False, "원문 아님"),
    "VC-runtime": ("안내문", "-", False, "원문 아님. Microsoft 재배포 조건 원문 대조 못함"),
}
UNCOLLECTED = (
    "zlib1.dll(zlib) 라이선스 전문",
    "bzip2·xz(lzma)·zstd 등 Python 확장 모듈에 정적으로 들어간 라이브러리의 개별 전문(Python 배포본 문서 기준 확인 필요)",
    "SQLite 퍼블릭 도메인 고지문 원문(현재 안내문만 있음)",
    "expat(pyexpat.pyd에 포함)의 라이선스 전문",
    "VC 런타임 재배포 조건 원문, libtommath 원문",
    "OpenSSL 3.5.9, libffi 정확한 버전 대조",
)
# EXE 안 바이너리 이름 규칙 → (구성 요소, 전문 위치)
RULES = (
    (r"^(_tcl_data|_tk_data)[\\/]", "Tcl/Tk 데이터", "third_party/Tcl-Tk"),
    (r"^(tcl|tk|tcl9tk)\d*\.dll$", "Tcl/Tk", "third_party/Tcl-Tk"),
    (r"^python\d*\.dll$", "Python 런타임", "python"),
    (r"^(_[a-z0-9_]+|select|unicodedata|pyexpat)\.pyd$", "Python 표준 확장 모듈", "python"),
    (r"^sqlite3\.dll$", "SQLite", "third_party/SQLite"),
    (r"^(libcrypto|libssl)-\d+", "OpenSSL", "third_party/OpenSSL"),
    (r"^libffi-", "libffi", "third_party/libffi"),
    (r"^libtommath", "libtommath", "third_party/libtommath"),
    (r"^(vcruntime|msvcp|vcomp|concrt)", "Visual C++ 런타임", "third_party/VC-runtime"),
    (r"^zlib1\.dll$", "zlib", None),
    (r"^base_library\.zip$", "Python 표준 라이브러리 묶음", "python"),
    (r"^assets[\\/]", "앱 리소스(아이콘·이미지, 출처 사용자 확인 필요)", "THIRD_PARTY_NOTICES.txt 3절"),
    (r"^(struct|pyimod\d+_\w+|pyiboot\d+_\w+|pyi_rth\w*|app_entry|PYZ\.pyz)$", "PyInstaller 부트스트랩·앱 코드", "PyInstaller"),
)


def _prepare_target(dest: Path) -> Path:
    """dest/licenses 를 새로 만든다. 소스(저장소의 licenses/)나 사용자 파일을 지우지 않도록 막는다."""
    target = (dest / "licenses").resolve()
    source = (ROOT / "licenses").resolve()
    if target == source or source in target.parents or target in source.parents or target == ROOT or target in ROOT.parents:
        raise SystemExit(f"라이선스 출력 위치가 저장소 소스와 겹칩니다: {target}")
    if not any(base.resolve() in target.parents for base in (ROOT / "build", ROOT / "dist")):
        raise SystemExit(f"라이선스 출력은 build/ 또는 dist/ 아래에만 만들 수 있습니다: {target}")
    if target.exists():
        if not (target / MARKER).is_file():
            raise SystemExit(f"이 도구가 만들지 않은 licenses 폴더라 지우지 않습니다. 직접 확인하세요: {target}")
        shutil.rmtree(target)
    (target / "python").mkdir(parents=True)
    (target / MARKER).write_text("collect_licenses.py가 만든 폴더입니다. 이 표시가 있어야 다시 만들 때 지웁니다.\n", encoding="utf-8")
    return target


def exe_members(exe: Path) -> list[str]:
    from PyInstaller.archive.readers import CArchiveReader
    return sorted(CArchiveReader(str(exe)).toc)


def audit(members: list[str], third_party: set[str]) -> list[str]:
    lines = []
    seen = {}
    for name in members:
        for pattern, component, where in RULES:
            if re.search(pattern, name, re.IGNORECASE):
                break
        else:
            lines.append(f"[확인 필요] 규칙표에 없는 EXE 내부 파일: {name}")
            continue
        seen.setdefault((component, where), []).append(name)
    for (component, where), names in sorted(seen.items(), key=lambda kv: kv[0][0]):
        if where is None:
            lines.append(f"[확인 필요] {component} — 개별 전문 미수집: {', '.join(names)}")
        elif where.startswith("third_party/") and where.split("/", 1)[1] not in third_party:
            lines.append(f"[확인 필요] {component} 전문 폴더가 없음: {where}")
    return lines


def collect(dest: Path, exe: Path) -> Path:
    """dest/licenses/ 를 만들고 INVENTORY.txt 경로를 돌려준다. exe는 PyInstaller onefile 실행 파일."""
    target = _prepare_target(dest)
    lines = ["배포본(PyInstaller onefile EXE)에 포함된 구성 요소와 라이선스 자료 위치(빌드할 때 자동 생성).",
             "서드파티 파이썬 패키지 없음(표준 라이브러리, Tkinter, SQLite만 사용). 법적 판단이 아니다.", ""]
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        shutil.copyfile(python_license, target / "python" / "Python-LICENSE.txt")
        lines.append("- Python (PSF License) → python/Python-LICENSE.txt")
    else:
        lines.append("[확인 필요] Python LICENSE.txt를 찾지 못함")
    shared = ROOT / "licenses" / "third_party"
    folders: list[str] = []
    if shared.is_dir():
        shutil.copytree(shared, target / "third_party")
        folders = sorted(p.name for p in shared.iterdir() if p.is_dir())
    lines += ["", "licenses/third_party/ 상태 (대조=배포본의 정확한 버전과 대조했는지):"]
    for name in folders:
        kind, version, exact, note = THIRD_PARTY.get(name, ("(미등록)", "-", False, "THIRD_PARTY 표에 상태가 없음 — 확인 필요"))
        lines.append(f"- {name} | {kind} | 수집 기준: {version} | 정확한 버전 대조: {'완료' if exact else '미완료(검증 완료 아님)'} | {note}")
    for name in sorted(set(THIRD_PARTY) - set(folders)):
        lines.append(f"- {name} | 상태표에는 있으나 폴더가 없음 — 확인 필요")
    lines += ["", "아직 수집하지 못했거나 확인하지 못한 것:"] + [f"- {item}" for item in UNCOLLECTED]
    findings = audit(exe_members(exe), set(folders)) if exe.is_file() else [f"[확인 필요] EXE를 찾지 못해 목록을 대조하지 못함: {exe}"]
    lines += ["", f"EXE 내부 구성과 규칙표 대조 (확인 필요 {len(findings)}건):"] + ([f"- {x}" for x in findings] or ["- 불일치 없음"])
    inventory = target / "INVENTORY.txt"
    inventory.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"라이선스 목록: 확인 필요 {len(findings)}건 → {inventory}")
    return inventory


if __name__ == "__main__":
    print(collect(Path(sys.argv[1]), Path(sys.argv[2])))
