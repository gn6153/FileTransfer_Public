"""FTPS connection window: saved connections list (FileZilla style) and connection form."""
import ctypes
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from secrets import token_hex
import ssl
from tempfile import NamedTemporaryFile
import tkinter as tk
from tkinter import filedialog, ttk
from . import popup as messagebox
from types import SimpleNamespace

from ..relay import OFFICES, connect, run_session
from ..connection_check import STEPS, check_connection, list_failure_detail
from ..ftps_trust import CertificateRejected, check_validity, fingerprint, inspect_certificate
from ..security import state_path
from ..transfer import require_local_folder
from . import theme
from .keyboard import hover_rows


DEFAULT_REMOTE = "/example/_FileTransfer"
DEFAULT_PORT = "200"
PROFILE_FILE = "ftps-profiles.dpapi"
LEGACY_FILE = "ftps-login.dpapi"
FIELDS = ("name", "office", "host", "port", "user", "password", "remote", "root", "drive", "ca_file", "key")
LABELS = {
    "name": "연결 이름", "office": "내 사무실", "host": "FTPS 호스트", "port": "FTPS 포트",
    "user": "FTPS 계정", "password": "FTPS 비밀번호", "remote": "FTP 임시 전송 폴더",
    "root": "읽기/쓰기 가능 폴더", "drive": "작업 드라이브 (선택)", "ca_file": "CA PEM (선택)", "key": "공유 키",
}
MASKED = "●"


def protect(data, *, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(output.data)


def load_profiles(path, legacy=None):
    """Saved connections {name: values}. A first-generation single login is imported as one entry."""
    if path.exists():
        profiles = json.loads(protect(path.read_bytes(), decrypt=True))["profiles"]
        return {str(name): dict(values) for name, values in profiles.items()}
    if legacy is not None and legacy.exists():
        values = json.loads(protect(legacy.read_bytes(), decrypt=True))
        return {"저장된 연결": {**values, "name": "저장된 연결"}}
    return {}


def save_profiles(path, profiles):
    encrypted = protect(json.dumps({"profiles": profiles}, ensure_ascii=False).encode())
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_bytes(encrypted)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class FieldError(ValueError):
    """A value the user must correct. `field` names the entry to mark in red (the message says what is wrong)."""

    def __init__(self, message, field):
        super().__init__(message)
        self.field = field


def validate(values):
    if not re.fullmatch(r"[0-9a-fA-F]{64}", values["key"].strip()):
        raise FieldError("공유 키는 0–9와 A–F로 된 64글자입니다. 키 한 줄을 붙여넣으세요.", "key")
    for field in ("host", "user", "password"):
        if not (values[field].strip() if field != "password" else values[field]):
            raise FieldError("FTPS 호스트, 계정, 비밀번호를 입력하세요.", field)
    if not values["port"].isdigit() or not 1 <= int(values["port"]) <= 65535:
        raise FieldError("포트는 1–65535 사이 숫자를 입력하세요.", "port")
    remote = values["remote"].strip()
    if not remote or remote == "/" or ":" in remote or "\\" in remote:
        raise FieldError("FTP 임시 전송 폴더에는 FileZilla의 원격 사이트 경로를 입력하세요. 예 /example/_FileTransfer", "remote")
    root = Path(values["root"].strip())
    if not root.is_absolute() or root == Path(root.anchor):
        raise FieldError("읽기/쓰기 가능 폴더에는 드라이브 아래의 폴더를 지정하세요.", "root")
    drive = None
    drive_text = values.get("drive", "").strip()
    if drive_text:
        # 시퀀스 동기화용. 드라이브 전체가 열리는 것이 아니라 정해진 시퀀스 경로 규칙에 맞는 곳만 열린다.
        drive_path = Path(drive_text)
        if not drive_path.is_absolute():
            raise ValueError("작업 드라이브에는 S:\\ 처럼 드라이브 경로를 지정하세요.")
        require_local_folder(drive_path)
        drive = drive_path.resolve(strict=True)
    if values.get("pin") and values.get("pin_endpoint") != endpoint(values):
        raise ValueError("서버 주소나 포트가 바뀌었습니다. 해당 서버의 인증서를 다시 등록하세요.")
    return SimpleNamespace(
        mode="peer", office=values["office"], host=values["host"].strip(),
        port=int(values["port"]), user=values["user"].strip(), remote=remote,
        root=root, drive=drive, ca_file=values["ca_file"].strip() or None, pin=values.get("pin"),
    )


def endpoint(values):
    return [values["host"].strip(), int(values["port"])]


def login():
    theme.enable_dpi_awareness()
    window = tk.Tk()
    theme.install(window)
    window.title("FileTransfer · 연결 설정")
    outer = ttk.Frame(window, style="App.TFrame", padding=(24, 20))
    outer.grid(sticky="nsew")
    window.columnconfigure(0, weight=1)
    window.rowconfigure(0, weight=1)
    outer.columnconfigure(1, weight=1)
    outer.rowconfigure(1, weight=1)

    title = ttk.Label(outer, text="FileTransfer", style="Title.App.TLabel")
    title.grid(row=0, column=0, sticky="w", pady=(0, 14))
    ttk.Label(outer, text="연결 설정 · 두 PC에 같은 공유 키를 입력해야 합니다", style="Meta.App.TLabel").grid(
        row=0, column=1, sticky="sw", pady=(0, 16))

    variables = {name: tk.StringVar(window) for name in FIELDS}
    variables["port"].set(DEFAULT_PORT)
    variables["remote"].set(DEFAULT_REMOTE)
    variables["office"].set("seoul")
    remember = tk.BooleanVar(window, value=True)
    status = tk.StringVar(window)
    profiles = {}
    profile = None
    trust = {}

    # 저장된 연결 목록
    saved = ttk.Frame(outer, style="Card.TFrame", padding=theme.card_pad)
    saved.grid(row=1, column=0, sticky="nsw", padx=(0, 16))
    saved.rowconfigure(1, weight=1)
    ttk.Label(saved, text="저장된 연결", style="CardTitle.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
    listing = ttk.Treeview(saved, show="tree", selectmode="browse", height=9, style="Files.Treeview")
    listing.column("#0", width=210, stretch=True)
    listing.tag_configure("hint", foreground=theme.text_mute)
    listing.grid(row=1, column=0, sticky="nsew")
    hover_rows(listing, theme.surface_pick)
    ttk.Label(saved, text="더블클릭하면 바로 연결합니다.", style="Meta.TLabel").grid(row=2, column=0, sticky="w", pady=(8, 8))
    delete_button = ttk.Button(saved, text="선택한 연결 삭제", style="Ghost.TButton")
    delete_button.grid(row=3, column=0, sticky="ew")

    # 연결 정보: 연결·서버·폴더·보안 네 묶음을 두 열로 놓는다(칸 위에 이름, 선택 항목은 이름에 적는다)
    form = ttk.Frame(outer, style="Card.TFrame", padding=theme.card_pad)
    form.grid(row=1, column=1, sticky="nsew")
    form.columnconfigure((0, 1), weight=1, uniform="columns")
    left = ttk.Frame(form, style="Card.TFrame")
    left.grid(row=0, column=0, sticky="nsew", padx=(0, 20))
    right = ttk.Frame(form, style="Card.TFrame")
    right.grid(row=0, column=1, sticky="nsew")
    entries = {}

    def section(parent, text, first=False):
        ttk.Label(parent, text=text, style="Meta.TLabel").pack(anchor="w", pady=(0 if first else 8, 2))
        ttk.Separator(parent).pack(fill="x", pady=(0, 6))

    def field(parent, name, label=None, width=None, buttons=(), reveal=False):
        """One field: its name above, the entry below, buttons to its right. Returns the frame that holds the entry row."""
        box = ttk.Frame(parent, style="Card.TFrame")
        box.pack(fill="x", pady=(0, 5))
        ttk.Label(box, text=label or LABELS[name]).pack(anchor="w")
        row = ttk.Frame(box, style="Card.TFrame")
        row.pack(fill="x")
        entry = ttk.Entry(row, textvariable=variables[name], width=width or 22,
                          show=MASKED if name in ("password", "key") else "")
        entry.pack(side="left", fill="x", expand=True)
        entries[name] = entry
        if reveal:
            def flip(entry=entry, name=name):
                shown = entry.cget("show") == ""
                entry.configure(show=MASKED if shown else "")
                toggle.configure(text="보기" if shown else "가리기")
            toggle = ttk.Button(row, text="보기", style="Ghost.TButton", command=flip)
            toggle.pack(side="left", padx=(8, 0))
        for text, command in buttons:
            ttk.Button(row, text=text, command=command).pack(side="left", padx=(8, 0))
        return box

    def choose(field_name):
        picker = filedialog.askdirectory if field_name in ("root", "drive") else filedialog.askopenfilename
        if path := picker(parent=window):
            variables[field_name].set(path)

    section(left, "연결", first=True)
    field(left, "name")
    office_box = ttk.Frame(left, style="Card.TFrame")
    office_box.pack(fill="x", pady=(0, 5))
    ttk.Label(office_box, text=LABELS["office"]).pack(anchor="w")
    segment = ttk.Frame(office_box, style="Card.TFrame")
    segment.pack(anchor="w")
    for office, label in OFFICES.items():
        ttk.Radiobutton(segment, text=label, variable=variables["office"], value=office,
                        style="Segment.TRadiobutton").pack(side="left", padx=(0, 6))
    section(left, "서버")
    server = ttk.Frame(left, style="Card.TFrame")
    server.pack(fill="x", pady=(0, 5))
    host_box = ttk.Frame(server, style="Card.TFrame")
    host_box.pack(side="left", fill="x", expand=True)
    ttk.Label(host_box, text=LABELS["host"]).pack(anchor="w")
    entries["host"] = ttk.Entry(host_box, textvariable=variables["host"], width=18)
    entries["host"].pack(fill="x")
    port_box = ttk.Frame(server, style="Card.TFrame")
    port_box.pack(side="left", padx=(8, 0))
    ttk.Label(port_box, text=LABELS["port"]).pack(anchor="w")
    entries["port"] = ttk.Entry(port_box, textvariable=variables["port"], width=7)
    entries["port"].pack()
    field(left, "user")
    field(left, "password", reveal=True)

    section(right, "폴더", first=True)
    field(right, "remote")
    field(right, "root", buttons=(("찾아보기", lambda: choose("root")),))
    field(right, "drive", label="작업 드라이브 (선택 · 시퀀스·영상·어셋·애니데이터를 쓸 때만)",
          buttons=(("찾아보기", lambda: choose("drive")),))
    section(right, "보안")

    def generate(var=variables["key"]):
        if var.get() and not messagebox.askyesno("공유 키", "입력한 공유 키를 새 키로 바꿀까요?", parent=window):
            return
        var.set(token_hex(32))

    def copy_key(var=variables["key"]):
        window.clipboard_clear()
        window.clipboard_append(var.get())

    field(right, "key", reveal=True, buttons=(("생성", generate), ("복사", copy_key)))
    trust_label = tk.StringVar(window, value="Windows 기본 검증 사용")
    certificate = ttk.Frame(right, style="Card.TFrame")
    certificate.pack(fill="x", pady=(0, 4))
    ttk.Label(certificate, text="서버 인증서").pack(anchor="w")
    chip_row = tk.Frame(certificate, background=theme.surface_inset, highlightbackground=theme.ctl_border,
                        highlightthickness=1)
    chip_row.pack(fill="x")
    trust_chip = tk.Label(chip_row, font="font_bold", background=theme.surface_inset, borderwidth=0)
    trust_chip.pack(side="left", padx=theme.space_2, pady=theme.space_1)
    trust_button = ttk.Button(chip_row, text="서버 인증서 확인")
    trust_button.pack(side="right", padx=theme.space_1, pady=theme.space_1)

    def paint_trust(*_):
        text = trust_label.get()
        approved = text.startswith("승인")
        trust_chip.configure(text=("✓ " if approved else "● ") + text, foreground=theme.ok if approved else theme.text)

    trust_label.trace_add("write", paint_trust)
    paint_trust()
    advanced = ttk.Frame(right, style="Card.TFrame")
    advanced_open = tk.BooleanVar(window, value=False)
    advanced_button = ttk.Button(right, text="고급 ▸ CA PEM 파일 · 기본 검증으로 되돌리기", style="Ghost.TButton")
    advanced_button.pack(anchor="w")

    def clear_pin():
        trust.clear()
        trust_label.set("Windows 기본 검증 사용")

    field(advanced, "ca_file", buttons=(("찾아보기", lambda: choose("ca_file")),))
    ttk.Button(advanced, text="CA 검증 사용 (승인한 지문 지우기)", command=clear_pin).pack(anchor="w")

    def toggle_advanced():
        advanced_open.set(not advanced_open.get())
        if advanced_open.get():
            advanced.pack(fill="x", pady=(6, 0))
            advanced_button.configure(text="고급 ▾ CA PEM 파일 · 기본 검증으로 되돌리기")
        else:
            advanced.pack_forget()
            advanced_button.configure(text="고급 ▸ CA PEM 파일 · 기본 검증으로 되돌리기")

    advanced_button.configure(command=toggle_advanced)
    ttk.Checkbutton(form, text="이 연결 저장 (비밀번호·공유 키는 이 Windows 계정에서만 풀 수 있게 암호화)",
                    variable=remember).grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))

    # 상태와 버튼
    footer = ttk.Frame(outer, style="App.TFrame")
    footer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(14, 0))
    footer.columnconfigure(0, weight=1)
    status_label = ttk.Label(footer, textvariable=status, style="App.TLabel", wraplength=680, justify="left")
    status_label.grid(row=0, column=0, rowspan=2, sticky="w")
    action_row = ttk.Frame(footer, style="App.TFrame")
    action_row.grid(row=0, column=1, sticky="e", padx=(16, 0))
    check_button = ttk.Button(action_row, text="연결 검사")
    check_button.pack(side="left", padx=(0, 8))
    button = ttk.Button(action_row, text="연결", style="Primary.TButton")
    button.pack(side="left")
    ttk.Label(footer, text="연결 검사 = 설정만 확인 · 연결 = 확인 후 바로 시작", style="Meta.App.TLabel").grid(
        row=1, column=1, sticky="e", padx=(16, 0))

    marked = []

    def unmark(*_):
        while marked:
            marked.pop().configure(style="TEntry")

    def say(message, error=False, field=None):
        """Tell the result under the form. For an error that belongs to one field, that field gets a red border (and the
        words, so the color is not the only sign) until it is edited."""
        unmark()
        status.set(message)
        status_label.configure(style="Red.App.TLabel" if error else "App.TLabel")
        if error and field in entries:
            entries[field].configure(style="Error.TEntry")
            marked.append(entries[field])
            entries[field].focus_set()

    for variable in variables.values():
        variable.trace_add("write", unmark)

    def tint(*_):
        key = theme.offices.get(OFFICES.get(variables["office"].get(), ""), ("",))[0]
        if key:
            title.configure(style=f"{key}.Title.App.TLabel")
    variables["office"].trace_add("write", tint)
    tint()

    def refresh(select=None):
        listing.delete(*listing.get_children())
        for name in profiles:
            listing.insert("", "end", iid=name, text=name)
        if not profiles:
            listing.insert("", "end", iid="/empty", text="아직 저장된 연결이 없습니다", tags=("hint",))
        if select in profiles:
            listing.selection_set(select)
        delete_button.state(["!disabled"] if profiles else ["disabled"])

    def fill(_event=None):
        if not listing.selection() or listing.selection()[0] not in profiles:
            return
        values = profiles[listing.selection()[0]]
        for name, var in variables.items():
            var.set(values.get(name, DEFAULT_PORT if name == "port" else ""))
        clear_pin()
        if values.get("pin"):
            trust.update(pin=values["pin"], pin_endpoint=values.get("pin_endpoint"))
            trust_label.set("승인한 서버 인증서 지문 사용")
        remember.set(True)
        say("")

    def delete():
        if not listing.selection() or listing.selection()[0] not in profiles:
            say("삭제할 연결을 목록에서 선택하세요.", True)
            return
        name = listing.selection()[0]
        if not messagebox.askyesno("저장된 연결", f"'{name}' 연결을 삭제할까요?", parent=window):
            return
        profiles.pop(name, None)
        try:
            save_profiles(profile, profiles)
        except OSError:
            say("저장된 연결을 삭제하지 못했습니다.", True)
            return
        refresh()
        say(f"'{name}' 연결을 삭제했습니다.")

    worker = ThreadPoolExecutor(max_workers=1)
    session = None
    job = None

    def inspect():
        nonlocal job
        if job is not None:
            return
        try:
            selected_endpoint = endpoint({name: var.get() for name, var in variables.items()})
            if not selected_endpoint[0] or not 1 <= selected_endpoint[1] <= 65535:
                raise ValueError
        except ValueError:
            say("서버 주소와 올바른 포트를 입력하세요.", True)
            return
        say("로그인 정보를 보내지 않고 서버 인증서를 확인하는 중…")
        job = worker.submit(inspect_certificate, *selected_endpoint)

        def finish_inspection():
            nonlocal job
            if not job.done():
                window.after(100, finish_inspection)
                return
            try:
                details = job.result()
                def describe(field):
                    return ", ".join(value for group in details.get(field, ()) for _, value in group)
                shown = ":".join(re.findall("..", details["fingerprint"])).upper()
                facts = [("발급 대상", describe("subject")), ("발급자", describe("issuer")),
                         ("대체 이름", ", ".join(value for _, value in details.get("subjectAltName", ()))),
                         ("유효기간", f"{details['notBefore']} ~ {details['notAfter']}")]
                approved = messagebox.ask_fingerprint("서버 인증서 확인 및 등록", facts, shown, parent=window)
                if approved is None:
                    say("인증서 등록을 취소했습니다.")
                    return
                if fingerprint(approved) != details["fingerprint"]:
                    raise ValueError("서버 지문이 기준 지문과 다릅니다. 등록하지 않았습니다.")
                check_validity(details)
                trust.update(pin=details["fingerprint"], pin_endpoint=selected_endpoint)
                trust_label.set("승인한 서버 인증서 지문 사용")
                say("지문이 일치합니다. 연결 검사를 실행하세요. 이 연결을 저장하면 승인도 기억합니다.")
            except CertificateRejected as error:
                say(str(error.args[0]), True)
            except ValueError as error:
                say(str(error), True)
            except Exception:
                say("서버 인증서를 가져오지 못했습니다. 주소·포트와 명시적 FTPS 설정을 확인하세요.", True)
            finally:
                job = None

        window.after(100, finish_inspection)

    def submit(inspect_only=False):
        nonlocal session, job
        if job is not None:
            return
        values = {**{name: var.get() for name, var in variables.items()}, **trust}
        try:
            settings = validate(values)
        except (ValueError, OSError) as error:
            say(str(error), True, getattr(error, "field", None))
            return
        stages = SimpleQueue()
        reached = []
        key = bytes.fromhex(values["key"].strip())
        saved_values = profiles.get(values["name"].strip())
        full_check = inspect_only or saved_values != values
        save = remember.get()
        button.state(["disabled"])

        def check():
            if full_check:
                return check_connection(settings, values["password"], key, stages.put)
            with connect(settings, values["password"], stages.put):
                stages.put("local")
                require_local_folder(settings.root)
            return ""

        job = worker.submit(check)

        def finish():
            nonlocal session, job
            while True:
                try:
                    reached.append(stages.get_nowait())
                except Empty:
                    break
            stage, remedy = STEPS.get(reached[-1] if reached else "tls")
            completed = " · ".join(STEPS[item][0] for item in reached[:-1])
            if reached:
                say((f"통과  {completed}\n" if completed else "") + f"검사 중  {stage}")
            if not job.done():
                window.after(100, finish)
                return
            try:
                peer = job.result()
            except CertificateRejected as error:
                say(f"{stage} 실패 · {error.args[0]}", True)
            except ssl.SSLCertVerificationError as error:
                code = getattr(error, "verify_code", None)
                hints = {
                    9: "서버 인증서의 사용 시작일 전입니다. PC 날짜와 NAS 인증서 설정을 확인하세요.",
                    10: "서버 인증서가 만료됐습니다. PC 날짜와 NAS 인증서 만료일을 확인하세요.",
                    62: "입력한 서버 이름이 인증서와 다릅니다. NAS 인증서에 등록된 이름이 필요합니다.",
                    64: "입력한 IP가 인증서에 등록된 IP와 다릅니다. 인증서에 등록된 주소가 필요합니다.",
                }
                if code in (2, 18, 19, 20, 21, 27):
                    reason = "이 PC가 NAS의 인증서를 신뢰하지 못합니다. NAS 인증서 체인 또는 별도 CA 파일을 확인하세요."
                else:
                    reason = hints.get(code, "서버 인증서를 검증하지 못했습니다.")
                detail = getattr(error, "verify_message", "")
                say(f"{stage} 실패 · {reason}" + (f" ({code}: {detail})" if detail else ""), True)
            except Exception as error:
                detail = f"\n{list_failure_detail(error)}" if reached and reached[-1] == "list" else ""
                say((f"통과  {completed}\n" if completed else "") + f"{stage} 실패 · {remedy}" + detail, True)
            else:
                name = values["name"].strip() or f"{OFFICES[values['office']]} · {values['host'].strip()}"
                stored = False
                if save and profile is not None:
                    try:
                        saved_value = {**values, "name": name}
                        save_profiles(profile, {**profiles, name: saved_value})
                        profiles[name] = saved_value
                        stored = True
                    except OSError:
                        messagebox.showwarning("저장된 연결", "연결 정보를 저장하지 못했습니다.", parent=window)
                if inspect_only:
                    say(f"내 연결 검사 통과\n{peer}")
                    if stored:
                        refresh()
                        variables["name"].set(name)
                else:
                    if peer and "일치" not in peer:
                        messagebox.showinfo("상대 사무실 연결", peer, parent=window)
                    session = (settings, values["password"], key)
                    window.destroy()
                    return
            job = None
            button.state(["!disabled"])

        window.after(100, finish)

    button.configure(command=submit)
    trust_button.configure(command=inspect)
    check_button.configure(command=lambda: submit(True))
    delete_button.configure(command=delete)
    listing.bind("<<TreeviewSelect>>", fill)
    listing.bind("<Double-1>", lambda _event: listing.selection() and listing.selection()[0] in profiles
                 and window.after(50, submit))
    window.bind("<Return>", lambda _event: submit())

    try:
        profile = state_path(PROFILE_FILE)
        profiles.update(load_profiles(profile, state_path(LEGACY_FILE)))
    except (OSError, ValueError, KeyError, AttributeError):
        say("저장된 연결을 읽지 못했습니다. 새로 입력하면 새 목록으로 저장됩니다.", True)
    refresh()
    if profiles:
        first = next(iter(profiles))
        listing.selection_set(first)
    else:
        say("연결 정보를 입력하고 연결을 누르세요. 저장해 두면 다음부터 목록에서 바로 연결할 수 있어요.")

    theme.hand_cursor(window)
    window.update_idletasks()
    width, height = window.winfo_reqwidth(), window.winfo_reqheight()
    window.minsize(width, height)
    x = max(0, (window.winfo_screenwidth() - width) // 2)
    y = max(0, (window.winfo_screenheight() - height) // 3)
    window.geometry(f"+{x}+{y}")
    try:
        window.mainloop()
    finally:
        worker.shutdown(wait=False, cancel_futures=True)
    if session:
        try:
            run_session(*session)
        except (OSError, ValueError) as error:
            messagebox.showerror("FileTransfer", str(error))
