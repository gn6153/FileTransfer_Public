"""Only one FileTransfer runs on a PC.

A second window would start a second file-providing service for the same office; the other office's requests
would then be answered by whichever took them first, possibly from a different work folder.
"""
import ctypes


MUTEX_NAME = "Global\\FileTransfer-single-instance"
ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
MESSAGE = ("FileTransfer가 이미 실행 중입니다.\n\n작업 표시줄에서 열려 있는 창을 사용해 주세요.\n"
           "한 PC에서는 하나만 실행할 수 있습니다.")


def acquire(name=MUTEX_NAME):
    """A handle that keeps this PC's single slot until the process ends, or None if another one holds it."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, 0, name)
    error = ctypes.get_last_error()
    if handle and error != ERROR_ALREADY_EXISTS:
        return handle
    if handle:
        kernel.CloseHandle(handle)
        return None
    if error == ERROR_ACCESS_DENIED:  # 다른 Windows 계정이 이미 실행 중이다
        return None
    raise ctypes.WinError(error)


def release(handle):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle(handle)


def show_already_running():
    import tkinter as tk

    from .ui import popup, theme

    theme.enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    theme.install(root)
    popup.showinfo("FileTransfer", MESSAGE, parent=root)
    root.destroy()
