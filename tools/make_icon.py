"""Write assets/FileTransfer.ico (the logo as one 256x256 PNG icon) for the EXE file icon."""
from pathlib import Path
import struct
import sys
import tempfile
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from filetransfer.ui import theme


def make_icon(target):
    root = tk.Tk()
    root.withdraw()
    try:
        image = theme.logo_icon(root, 256)
        if image is None:
            raise SystemExit("assets/logo.png was not found.")
        with tempfile.TemporaryDirectory() as folder:
            png = Path(folder, "icon.png")
            image.write(str(png), format="png")
            data = png.read_bytes()
    finally:
        root.destroy()
    # ICO 파일: 머리글 6바이트 + 항목 16바이트 + PNG 데이터. 폭·높이 0은 256을 뜻한다.
    header = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(data), 22)
    Path(target).write_bytes(header + data)


if __name__ == "__main__":
    make_icon(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "assets" / "FileTransfer.ico")
