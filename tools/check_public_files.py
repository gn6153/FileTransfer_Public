"""Check publishable files, the Git index, or reachable local history for common leaks."""

import argparse
import hashlib
from ipaddress import ip_address, ip_network
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
UNC = re.compile(r"(?<![\\:/\w])(?:\\{2,}|//)([a-z0-9][a-z0-9_.-]*)(?=[\\/])", re.IGNORECASE)
USER_PATH = re.compile(r"\b[a-z]:[\\/]+(?:Users|Documents and Settings)[\\/]+", re.IGNORECASE)
PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
SECRET = re.compile(r"""^\s*["']?(?:password|client_secret|api_key|access_token|secret_key)["']?\s*[:=]\s*(?:"([^"]+)"|'([^']+)'|([^\s,#]+))""", re.IGNORECASE)
TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|"
    r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b"
)
EMAIL = re.compile(r"(?<![\w@])[^\W_][\w.%+-]*@([\w.-]+\.[a-z]{2,})\b", re.IGNORECASE)
DEMO_NETWORKS = tuple(ip_network(value) for value in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))
SAFE_HOSTS = {"example.invalid", "localhost", "127.0.0.1"}
SAFE_EMAIL_DOMAINS = {"example.com", "example.net", "example.org", "users.noreply.github.com"}


def git(*args, data=None, allowed=(0,)):
    result = subprocess.run(["git", *args], cwd=ROOT, input=data, capture_output=True)
    if result.returncode not in allowed:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.decode('utf-8', errors='replace').strip()}")
    return result.stdout


def records(data):
    return [item.decode("utf-8", errors="surrogateescape") for item in data.split(b"\0") if item]


def files(mode):
    if mode == "staged":
        for path in records(git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")):
            yield f"index:{path}", path, f":{path}"
    elif mode == "history":
        seen = set()
        for commit in git("rev-list", "--all").decode("ascii").splitlines():
            for entry in records(git("ls-tree", "-rz", "--full-tree", commit)):
                header, path = entry.split("\t", 1)
                _, kind, object_id = header.split()
                if kind == "blob" and (object_id, path) not in seen:
                    seen.add((object_id, path))
                    yield f"{commit[:12]}:{path}", path, object_id
    else:
        paths = dict.fromkeys(records(git("ls-files", "-z", "--cached", "--others", "--exclude-standard")))
        for path in paths:
            item = ROOT / path
            if item.is_symlink() or item.is_file():
                yield path, path, None


def read_file(path, object_id):
    if object_id is not None:
        return git("cat-file", "blob", object_id)
    item = ROOT / path
    if item.is_symlink():
        return str(item.readlink()).encode("utf-8", errors="surrogateescape")
    return item.read_bytes()


def reviewed_binaries():
    """SHA-256 values of binary files a person approved in tools/reviewed-binaries.txt."""
    listing = ROOT / "tools" / "reviewed-binaries.txt"
    if not listing.is_file():
        return frozenset()
    lines = (line.split() for line in listing.read_text(encoding="utf-8-sig").splitlines()
             if line.strip() and not line.lstrip().startswith("#"))
    return frozenset(parts[0].casefold() for parts in lines)


def normalized(text):
    return re.sub(r"[\\/]+", "/", text).casefold()


def local_markers():
    local_file = ROOT / "public-check.local.txt"
    if not local_file.is_file():
        return ()
    return tuple(normalized(line.strip()) for line in local_file.read_text(encoding="utf-8-sig").splitlines()
                 if line.strip() and not line.lstrip().startswith("#"))


def unsafe_address(text):
    for match in IPV4.finditer(text):
        try:
            address = ip_address(match[0])
        except ValueError:
            continue
        if not address.is_loopback and not any(address in network for network in DEMO_NETWORKS):
            return True
    return False


def content_findings(path, data, markers):
    if any(marker in normalized(path) for marker in markers):
        yield "0: local identifier in filename"
    if hashlib.sha256(data).hexdigest() in reviewed_binaries():
        return  # a person reviewed this exact content (binary, or a confirmed false positive); any change blocks it again
    if b"\0" in data:
        yield "0: binary file requires review before tracking"
        return
    try:
        contents = data.decode("utf-8-sig")
    except UnicodeError:
        yield "0: non-UTF-8 file requires review before tracking"
        return
    for number, line in enumerate(contents.splitlines(), 1):
        if any(marker in normalized(line) for marker in markers):
            yield f"{number}: local identifier"
        if unsafe_address(line) or any(match[1].casefold() not in SAFE_HOSTS for match in UNC.finditer(line)):
            yield f"{number}: non-demo IP address or UNC host"
        if USER_PATH.search(line):
            yield f"{number}: absolute user profile path"
        if PRIVATE_KEY.search(line) or SECRET.match(line) or TOKEN.search(line):
            yield f"{number}: possible private key, token or credential"
        if any(match[1].casefold() not in SAFE_EMAIL_DOMAINS and not match[1].casefold().endswith(".invalid")
               for match in EMAIL.finditer(line)):
            yield f"{number}: non-demo email address"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--staged", action="store_true", help="check the exact files in the Git index")
    scope.add_argument("--history", action="store_true", help="check blobs reachable from local refs")
    args = parser.parse_args()
    mode = "history" if args.history else "staged" if args.staged else "workspace"
    try:
        markers = local_markers()
        candidates = list(files(mode))
        path_bytes = ("\0".join(dict.fromkeys(path for _, path, _ in candidates)) + "\0").encode("utf-8", errors="surrogateescape")
        ignored = set(records(git("check-ignore", "--no-index", "-z", "--stdin", data=path_bytes, allowed=(0, 1)))) if candidates else set()
        count = 0
        for label, path, object_id in candidates:
            findings = (("0: ignored file must stay local",) if path in ignored
                        else content_findings(path, read_file(path, object_id), markers))
            for finding in findings:
                print(f"{label!r} — {finding}", file=sys.stderr)
                count += 1
    except (OSError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 2
    if count:
        print(f"{mode}: {count} possible disclosure(s).", file=sys.stderr)
        return 1
    print(f"{mode}: {len(candidates)} files checked; no matching disclosure patterns.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
