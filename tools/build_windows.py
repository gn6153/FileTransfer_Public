"""Build the Windows distribution from the development checkout."""
import os
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collect_licenses import collect as collect_licenses  # noqa: E402


def build_environment(work):
    environment = os.environ.copy()
    libraries = Path(sys.base_prefix) / "tcl"
    for prefix, variable, entry in (("tcl", "TCL_LIBRARY", "init.tcl"), ("tk", "TK_LIBRARY", "tk.tcl")):
        archives = sorted(libraries.glob(f"lib{prefix}9*.zip"))
        if archives:
            output = work / "tcl-tk"
            with ZipFile(archives[-1]) as archive:
                archive.extractall(output)
            library = output / f"{prefix}_library"
            if not (library / entry).is_file():
                raise RuntimeError(f"{entry} was not found in the Python Tcl/Tk archive.")
            environment[variable] = str(library)
    return environment


def write_sha256(path):
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    report = path.with_suffix(path.suffix + ".sha256")
    report.write_text(f"{checksum}  {path.name}\n", encoding="ascii")
    return report


def main():
    if os.name != "nt":
        raise SystemExit("Build this distribution with Windows Python.")
    root = Path(__file__).resolve().parents[1]
    work = root / "build" / "packaging"
    release = root / "dist" / "FileTransfer"
    work.mkdir(parents=True, exist_ok=True)
    icon = root / "assets" / "FileTransfer.ico"  # 여러 크기(16~256px)가 들어 있는 EXE 파일 아이콘
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--onefile", "--console", "--noupx",
        "--hide-console", "hide-early", "--noconfirm", "--name", "FileTransfer",
        "--add-data", f"{root / 'assets'}{os.pathsep}assets",
        "--icon", str(icon),
        "--paths", str(root), "--workpath", str(work), "--specpath", str(work),
        "--distpath", str(release), str(root / "tools" / "app_entry.py"),
    ], cwd=root, env=build_environment(work), check=True)
    executable = release / "FileTransfer.exe"
    subprocess.run([str(executable), "--check"], cwd=release, check=True)
    executable_checksum = write_sha256(executable)
    manual = release / "설치안내.txt"
    shutil.copyfile(root / manual.name, manual)
    # License notices and texts go into the ZIP next to the EXE. The key file is never part of the ZIP.
    notices = release / "THIRD_PARTY_NOTICES.txt"
    shutil.copyfile(root / notices.name, notices)
    if not collect_licenses(release, executable).is_file():
        raise RuntimeError("The license inventory could not be created.")
    packaged = [executable, executable_checksum, manual, notices] + sorted(p for p in (release / "licenses").rglob("*") if p.is_file())
    archive_path = release.with_suffix(".zip")
    temporary_archive = archive_path.with_suffix(".zip.tmp")
    with ZipFile(temporary_archive, "w", compression=ZIP_DEFLATED) as archive:
        for path in packaged:
            archive.write(path, arcname=f"{release.name}/{path.relative_to(release).as_posix()}")
    temporary_archive.replace(archive_path)
    write_sha256(archive_path)
    print(archive_path)


if __name__ == "__main__":
    main()
