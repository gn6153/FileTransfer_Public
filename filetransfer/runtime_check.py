"""Packaged-runtime self check used by the release build."""
import sys
from pathlib import Path


def check_runtime():
    import sqlite3
    import ssl
    import tkinter

    from .ui import local

    interpreter = tkinter.Tcl()
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled is not None and not (Path(bundled) / "_tk_data" / "tk.tcl").is_file():
        raise RuntimeError("The release is missing its Tk interface.")
    if not callable(local.open_window):
        raise RuntimeError("The main window is missing.")
    if bundled is not None and not (Path(bundled) / "assets" / "app_40.png").is_file():
        raise RuntimeError("The release is missing its header icon.")
    if bundled is not None and not (Path(bundled) / "assets" / "FileTransfer.png").is_file():
        raise RuntimeError("The release is missing its app icon.")
    with sqlite3.connect(":memory:") as database:
        database.execute("SELECT 1").fetchone()
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    print(f"FileTransfer runtime OK (Tcl {interpreter.eval('info patchlevel')})")
