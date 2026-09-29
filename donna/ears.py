"""Donna Ears: the small helper app that listens for Donna during calls.

Why a separate app: macOS (TCC) grants microphone access per signed app
bundle, and the permission prompt needs an NSMicrophoneUsageDescription.
Donna runs under Homebrew's Python.app, which has none, so asking from
Donna itself either fails silently (zeros) or pins the permission on the
wrong program. "Donna Ears.app" (donna/ears/main.swift) is a proper bundle
with that description, runs as its own LaunchAgent so TCC attributes the
permission to it, and streams audio from one named input device (the
"BlackHole 2ch" virtual device FaceTime plays into) to Donna over a unix
socket.

The app is built into a STABLE place (~/Library/Application Support/Donna)
and only rebuilt when its source changes: an ad-hoc signed app gets a new
identity on every build, and with it TCC forgets the permission.

    install()               build if needed, (re)load the LaunchAgent
    status()                {"ok", "mic", "devices", "pid"} from the helper
    request_permission()    ask macOS for microphone access (shows a prompt)
    Stream(device, rate)    ~32 ms float32 mono chunks via .read()

Protocol (one JSON line in, see main.swift): status / request / capture;
capture answers one JSON line, then raw little-endian float32 samples until
the client hangs up (which stops the capture and the mic indicator).
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import queue
import socket
import subprocess
import threading
import time

LABEL = "com.donna.ears"
SRC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ears")
SOURCES = ("main.swift", "Info.plist", "build.sh")
APP_DIR = os.path.expanduser("~/Library/Application Support/Donna")
APP = os.path.join(APP_DIR, "Donna Ears.app")
BINARY = os.path.join(APP, "Contents", "MacOS", "donna-ears")
HASH_FILE = os.path.join(APP_DIR, "Donna Ears.sha256")
SOCKET = os.path.join(APP_DIR, "ears.sock")
PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
LOG = os.path.expanduser("~/Library/Logs/donna-ears.log")
# The helper, its socket and app are one per Mac user (shared by every
# install). OWNER names the repo that manages it, so a second clone never
# rebuilds or restarts another install's helper.
OWNER = os.path.join(APP_DIR, "owner")

CHUNK_SECONDS = 0.032           # 512 samples at 16 kHz (Silero's frame)


# ------------------------------------------------------------ build + launchd
def source_hash(src_dir: str = SRC_DIR) -> str:
    h = hashlib.sha256()
    for name in SOURCES:
        with open(os.path.join(src_dir, name), "rb") as fh:
            h.update(name.encode() + b"\0" + fh.read() + b"\0")
    return h.hexdigest()


def needs_build(binary: str = BINARY, hash_file: str = HASH_FILE,
                src_dir: str = SRC_DIR) -> bool:
    try:
        with open(hash_file) as fh:
            built = fh.read().strip()
    except OSError:
        return True
    return not os.path.exists(binary) or built != source_hash(src_dir)


def build(force: bool = False) -> bool:
    """Build the app if its source changed. True if it was (re)built."""
    if not force and not needs_build():
        return False
    os.makedirs(APP_DIR, exist_ok=True)
    done = subprocess.run(["/bin/bash", os.path.join(SRC_DIR, "build.sh"),
                           APP_DIR], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("building Donna Ears failed: "
                           + (done.stderr or done.stdout).strip()[-800:])
    with open(HASH_FILE, "w") as fh:
        fh.write(source_hash() + "\n")
    return True


def plist(binary: str = BINARY, sock: str = SOCKET, log: str = LOG) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [binary, "--socket", sock],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "ProcessType": "Interactive",     # low-latency audio
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _launchctl(*args) -> tuple:
    done = subprocess.run(["launchctl", *args], capture_output=True, text=True)
    return done.returncode, (done.stdout + done.stderr).strip()


def _wait_for_socket(timeout: float) -> dict:
    deadline = time.time() + timeout
    st = status(timeout=1)
    while not st.get("ok") and time.time() < deadline:
        time.sleep(0.2)
        st = status(timeout=1)
    return st


def _repo() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def owner() -> str:
    try:
        with open(OWNER, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _helper_plists(agents_dir: str) -> list:
    """Every *.ears.plist (any label prefix) that runs the shared binary."""
    out = []
    try:
        names = os.listdir(agents_dir)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".plist"):
            continue
        p = os.path.join(agents_dir, fn)
        try:
            with open(p, "rb") as fh:
                args = plistlib.load(fh).get("ProgramArguments") or []
        except Exception:
            continue
        if args and args[0] == BINARY:
            out.append(p)
    return out


def held_by_other(plist_path: str) -> str:
    """Why another install holds the helper, or "" if this repo may manage
    it. OWNER names the managing repo; without it (a fresh Mac, or an install
    older than OWNER) an already-built app, its hash or any ears plist for
    the shared binary means someone else set it up."""
    me, cur = _repo(), owner()
    if cur:
        return f"managed by {cur}" if cur != me and os.path.isdir(cur) else ""
    seen = [p for p in (APP, HASH_FILE) if os.path.exists(p)]
    seen += _helper_plists(os.path.dirname(plist_path))
    if os.path.exists(plist_path):
        seen.append(plist_path)
    return f"already set up ({sorted(set(seen))[0]})" if seen else ""


def refusal(why: str) -> str:
    return (f"the Donna Ears helper is {why}; there is one per Mac user, "
            "shared by every Donna install. To take it over from this repo: "
            "python -m donna agents install --only ears --force")


def claim(plist_path: str, take_over: bool = False) -> None:
    """Make this repo the helper's owner, or raise if another install holds
    it (see held_by_other)."""
    why = held_by_other(plist_path)
    if why and not take_over:
        raise RuntimeError(refusal(why))
    me = _repo()
    os.makedirs(APP_DIR, exist_ok=True)
    with open(OWNER, "w", encoding="utf-8") as fh:
        fh.write(me)


def install(force: bool = False, take_over: bool = False) -> str:
    """Build (only if the source changed), write the LaunchAgent and
    (re)load it. Safe to call repeatedly. Returns a short status line.
    The label and folder follow launchagents.py (<prefix>.ears in
    ~/Library/LaunchAgents or DONNA_LAUNCHAGENTS_DIR; only the real
    folder is ever loaded)."""
    from . import launchagents
    path = launchagents.plist_path("ears")
    label = launchagents.label("ears")
    claim(path, take_over)                 # before building or loading
    rebuilt = build(force)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    data = plist()
    data["Label"] = label
    with open(path, "wb") as fh:
        plistlib.dump(data, fh)
    what = "rebuilt, " if rebuilt else ""
    if not launchagents.may_load(os.path.dirname(path)):
        return f"Donna Ears {what}written to {path} (not loaded)"
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{label}")
    for _ in range(10):     # bootout finishes asynchronously
        code, out = _launchctl("bootstrap", domain, path)
        if code == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError(f"launchctl bootstrap failed: {out}")
    st = _wait_for_socket(5)
    if not st.get("ok"):
        return f"Donna Ears {what}loaded but not answering ({st.get('error')})"
    return f"Donna Ears {what}running (pid {st.get('pid')}, mic {st.get('mic')})"


def uninstall(take_over: bool = False) -> None:
    from . import launchagents
    path = launchagents.plist_path("ears")
    why = held_by_other(path)
    if why and not take_over:
        raise RuntimeError(f"the Donna Ears helper is {why}; not removing it")
    if launchagents.may_load(os.path.dirname(path)):
        _launchctl("bootout", f"gui/{os.getuid()}/{launchagents.label('ears')}")
    if os.path.exists(path):
        os.remove(path)


# ------------------------------------------------------------ protocol
def encode(cmd: str, **args) -> bytes:
    return (json.dumps({"cmd": cmd, **args}) + "\n").encode()


def split_reply(buf: bytes):
    """(reply dict, bytes after the reply line) or (None, buf) if the line
    isn't complete yet."""
    line, sep, rest = buf.partition(b"\n")
    if not sep:
        return None, buf
    return json.loads(line.decode()), rest


def _connect(timeout: float, path: str = None) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path or SOCKET)
    except OSError:
        s.close()
        raise
    return s


def _read_reply(s: socket.socket):
    buf = b""
    while True:
        reply, rest = split_reply(buf)
        if reply is not None:
            return reply, rest
        data = s.recv(4096)
        if not data:
            raise ConnectionError("Donna Ears closed the connection")
        buf += data


def _ask(cmd: str, timeout: float, path: str = None, **args) -> dict:
    with _connect(timeout, path) as s:
        s.sendall(encode(cmd, **args))
        return _read_reply(s)[0]


def status(timeout: float = 3, path: str = None) -> dict:
    """The helper's view: {"ok": True, "mic": "authorized|denied|
    undetermined|restricted", "devices": [...], "pid": N}, or
    {"ok": False, "error": ...} if it isn't running."""
    try:
        return _ask("status", timeout, path)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": str(e) or type(e).__name__}


def request_permission(timeout: float = 300, path: str = None) -> str:
    """Ask macOS for microphone access for Donna Ears. Pops the system
    prompt on screen if undecided; returns the resulting mic state, or
    "error: ..." if the helper isn't reachable."""
    try:
        reply = _ask("request", timeout, path)
    except (OSError, ValueError) as e:
        return f"error: {e or type(e).__name__}"
    return reply.get("mic") or f"error: {reply.get('error')}"


# ------------------------------------------------------------ streaming
class Stream:
    """Live audio from one input device via the helper: read() returns
    ~32 ms numpy float32 mono chunks (or None on timeout). Closing the
    stream stops the capture in the helper."""

    def __init__(self, device: str = "BlackHole 2ch", rate: int = 16000,
                 path: str = None, timeout: float = 5):
        self.rate = rate
        self.chunk = max(1, int(round(rate * CHUNK_SECONDS)))
        self.q = queue.Queue(maxsize=2000)
        self.closed = threading.Event()     # set when the stream ends
        self.error = None
        try:
            self.sock = _connect(timeout, path)
        except OSError as e:
            raise RuntimeError(f"Donna Ears is not running ({e})") from e
        try:
            self.sock.sendall(encode("capture", device=device, rate=rate))
            reply, rest = _read_reply(self.sock)
        except (OSError, ValueError) as e:
            self.sock.close()
            raise RuntimeError(f"Donna Ears: {e}") from e
        if not reply.get("ok"):
            self.sock.close()
            raise RuntimeError(f"Donna Ears: {reply.get('error')}")
        self.device = reply.get("device", device)
        self.sock.settimeout(None)
        self.thread = threading.Thread(target=self._reader, args=(rest,),
                                       name="donna-ears", daemon=True)
        self.thread.start()

    def _reader(self, buf: bytes) -> None:
        import numpy as np
        need = self.chunk * 4
        try:
            while True:
                while len(buf) >= need:
                    x = np.frombuffer(buf[:need], dtype="<f4").astype(np.float32)
                    buf = buf[need:]
                    try:
                        self.q.put_nowait(x)
                    except queue.Full:      # nobody reading: drop, stay live
                        pass
                data = self.sock.recv(65536)
                if not data:
                    break
                buf += data
        except OSError as e:
            if not self.closed.is_set():
                self.error = str(e)
        finally:
            self.closed.set()

    def read(self, timeout: float = 0.5):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        if self.thread is not threading.current_thread():
            self.thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
