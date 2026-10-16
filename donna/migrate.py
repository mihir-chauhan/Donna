"""Move Donna to another machine: one encrypted .donna file.

    python -m donna export [--out FILE] [--workspace light|full|none]
                           [--no-secrets] [--no-claude] [--include-browsers]
                           [--include-models] [--max-file-mb N] [--person ID ...]
                           [--dry-run] [--notify PERSON]
    python -m donna import FILE [--inspect] [--force] [--no-agents] [--no-load]
                           [--repo-data DIR] [--workspace-root DIR] [--home DIR]

The passphrase comes from $DONNA_PASSPHRASE, --passphrase-file, or a prompt.
It is never written anywhere; lose it and the file can't be opened.

What goes in (the sections, all relative to where they live):

    data/        <repo>/data: AJAP (profile, saved answers, applications, people),
                 data/donna (conversations + memory per person, tasks.db, task
                 history and logs, budget, proactive state, settings, tokens)
    asset/       <repo>/asset (AJAP resume, profile.json, applied ledger)
    env/.env     <repo>/.env (API keys)
    workspace/   ~/Donna: each person's reminders, notes, inbox and projects
    claude/      ~/.claude: CLAUDE.md, SKILLS-ROUTING.md, settings.json, skills/,
                 agents/, and each project's memory/ (not the session logs)
    launchagents/  ~/Library/LaunchAgents com.donna.* / com.ajap.* plists

Left out by default (manifest "skipped" lists what and why): rebuildable
folders (.venv, node_modules, __pycache__, caches), logs, the simulator's
runs, downloaded voice/speech models (--include-models), browser profiles
(--include-browsers: their cookies are tied to this Mac's keychain, so sites
need a new sign-in anyway), locks/sockets/pids, earlier .donna files, and in
--workspace light (the default) workspace media (audio/video), model weights
and arrays, build/dist/cache/logs folders and any file over --max-file-mb
(default 50); --workspace full keeps all of those. --no-secrets also
drops tokens, cookies, secrets/, .env and password fields in JSON settings.

The file: b"DONNAPKG" + u32 header length + JSON header (format, scrypt
salt/params, AES-256-GCM nonce prefix, chunk size), then frames of
u32 length + AES-GCM ciphertext of 1 MiB of a .tar.gz stream. Every frame is
bound to the header, its index and a last-frame flag, so a cut-off or
reordered file fails to open. Inside the tar: manifest.json first, then the
files, then checksums.json (sha256 of every file as exported).

Import checks the format version, extracts with path checks (nothing outside
the targets, no links), verifies every checksum, rewrites the old home / repo
/ workspace paths to the new ones in text files and SQLite text columns,
writes data/donna/people.json if the old install had none, puts the launch
agents back with new paths (and loads them unless --no-load), then checks
every database (PRAGMA integrity_check) and writes data/donna/import-report.json.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import getpass
import hashlib
import io
import json
import os
import platform
import plistlib
import secrets as _secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import time

FORMAT = 1
MAGIC = b"DONNAPKG"
CHUNK = 1 << 20
SCRYPT = {"n": 1 << 17, "r": 8, "p": 1}
MAX_SCRYPT = {"n": 1 << 20, "r": 16, "p": 4}
EXT = ".donna"
# "donna-1": this repo (people.json, secrets/<id>/sso.json, <prefix>.daemon
# agents). Packages without it come from the original single-repo install.
LAYOUT = "donna-1"
# Donna's own launch agents in a package: replaced by this install's
# templates (launchd/*.plist.template) instead of being copied.
LEGACY_CORE_LABELS = {"com.ajap.donna", "com.donna.proactive",
                      "com.donna.proactive-brief", "com.donna.task-watch",
                      "com.donna.ears"}

REBUILDABLE = {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
               ".mypy_cache", ".ruff_cache", ".cache", ".tox", ".gradle",
               ".next", ".parcel-cache"}
# --workspace light also leaves out media, model weights and build output
# (in a real workspace that is most of the bytes: stems, renders, datasets).
LIGHT_SKIP_EXT = {".flac", ".wav", ".aif", ".aiff", ".mp3", ".m4a", ".ogg",
                  ".mp4", ".mov", ".mkv", ".webm", ".avi", ".npy", ".npz",
                  ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".gguf",
                  ".tmp"}
LIGHT_SKIP_DIRS = {"build", "dist", "target", "cache", "logs", "tmp"}
BROWSER_DIRS = {"browser", "browser-profile", "browser_profile", "chrome-profile"}
SKIP_FILES = {".DS_Store", "donna.lock", "export.pid"}
SKIP_SUFFIXES = (".lock", ".pid", ".sock", "-wal", "-shm", "-journal", EXT,
                 EXT + ".part")
# data/donna children that are machine state, not memory.
DATA_DONNA_SKIP = {"logs": "logs", "sim": "simulator runs", "deploy": "deploy state",
                   "watch": "watcher state", "models": "downloadable models"}
SECRET_NAMES = {"tokens", "secrets", "cookies.txt", "cookies.json", ".env",
                "msgraph.json", "google.json", "credentials.json", "token.json"}
SECRET_KEYS = ("password", "secret", "token", "api_key", "apikey", "cookie")
TEXT_EXT = {".json", ".jsonl", ".md", ".txt", ".plist", ".yaml", ".yml", ".toml",
            ".ini", ".cfg", ".conf", ".sh", ".zsh", ".py", ".env", ".csv", ".tsv",
            ".html", ".xml", ".ics", ".log", ".mmd", ".tex", ""}
LABEL_PREFIXES = ("com.donna.", "com.ajap.")
MAX_REWRITE_BYTES = 50 << 20


class MigrateError(Exception):
    pass


# ---------------------------------------------------------------- crypto
def _key(passphrase: str, salt: bytes, kdf: dict) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=kdf["n"], r=kdf["r"],
                  p=kdf["p"]).derive(passphrase.encode("utf-8"))


def _aad(hdr_hash: bytes, index: int, last: bool) -> bytes:
    return hdr_hash + struct.pack(">QB", index, 1 if last else 0)


class EncryptedWriter(io.RawIOBase):
    """File-like: plaintext in, .donna frames out (to `raw`)."""

    def __init__(self, raw, passphrase: str, kdf: dict | None = None):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        kdf = dict(kdf or SCRYPT)
        salt, prefix = os.urandom(16), os.urandom(8)
        self.header = json.dumps({
            "format": FORMAT, "cipher": "AES-256-GCM", "chunk": CHUNK,
            "kdf": {"name": "scrypt", **kdf,
                    "salt": base64.b64encode(salt).decode()},
            "nonce_prefix": base64.b64encode(prefix).decode()},
            sort_keys=True).encode()
        self._gcm = AESGCM(_key(passphrase, salt, kdf))
        self._hh = hashlib.sha256(self.header).digest()[:16]
        self._prefix, self._raw, self._buf, self._i = prefix, raw, bytearray(), 0
        raw.write(MAGIC + struct.pack(">I", len(self.header)) + self.header)

    def writable(self):
        return True

    def write(self, b):
        self._buf += b
        while len(self._buf) > CHUNK:      # keep >0 bytes for the last frame
            self._frame(bytes(self._buf[:CHUNK]), False)
            del self._buf[:CHUNK]
        return len(b)

    def _frame(self, data: bytes, last: bool):
        nonce = self._prefix + struct.pack(">I", self._i)
        ct = self._gcm.encrypt(nonce, data, _aad(self._hh, self._i, last))
        self._raw.write(struct.pack(">I", len(ct)) + ct)
        self._i += 1

    def close(self):
        if not self.closed:
            self._frame(bytes(self._buf), True)
            self._buf.clear()
            self._raw.flush()
        super().close()


class EncryptedReader(io.RawIOBase):
    """File-like: reads and authenticates .donna frames from `raw`."""

    def __init__(self, raw, passphrase: str):
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self._InvalidTag = InvalidTag
        if raw.read(len(MAGIC)) != MAGIC:
            raise MigrateError("not a .donna file")
        (n,) = struct.unpack(">I", _exact(raw, 4))
        if n > 65536:
            raise MigrateError("not a .donna file (bad header)")
        self.header_bytes = _exact(raw, n)
        try:
            h = json.loads(self.header_bytes)
            fmt = h.get("format", 0)
        except (ValueError, AttributeError):
            raise MigrateError("the file's header is damaged") from None
        if not isinstance(fmt, int) or fmt > FORMAT:
            raise MigrateError(f"made by a newer Donna (format {fmt});"
                               f" this one reads up to {FORMAT}. Update Donna first.")
        try:
            kdf = {k: int(h["kdf"][k]) for k in ("n", "r", "p")}
            salt = base64.b64decode(h["kdf"]["salt"], validate=True)
            self._prefix = base64.b64decode(h["nonce_prefix"], validate=True)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise MigrateError("the file's header is damaged") from None
        # The cost comes from the file: cap it (a hostile header could ask
        # for hours of work and gigabytes of memory).
        if not (2 <= kdf["n"] <= MAX_SCRYPT["n"] and kdf["n"] & (kdf["n"] - 1) == 0
                and 1 <= kdf["r"] <= MAX_SCRYPT["r"]
                and 1 <= kdf["p"] <= MAX_SCRYPT["p"]) or len(self._prefix) != 8:
            raise MigrateError("the file's header asks for unsupported settings")
        self._gcm = AESGCM(_key(passphrase, salt, kdf))
        self._hh = hashlib.sha256(self.header_bytes).digest()[:16]
        self._raw, self._buf, self._i, self._done = raw, b"", 0, False

    def readable(self):
        return True

    def _next(self) -> bytes:
        head = self._raw.read(4)
        if len(head) < 4:
            raise MigrateError("the file is cut off (no final frame)")
        (n,) = struct.unpack(">I", head)
        ct = _exact(self._raw, n)
        nonce = self._prefix + struct.pack(">I", self._i)
        for last in (False, True):
            try:
                pt = self._gcm.decrypt(nonce, ct, _aad(self._hh, self._i, last))
            except self._InvalidTag:
                continue
            self._i += 1
            self._done = last
            if last and self._raw.read(1):
                raise MigrateError("extra data after the final frame")
            return pt
        if self._i == 0:
            raise MigrateError("wrong passphrase (or the file is damaged)")
        raise MigrateError(f"the file is damaged (frame {self._i})")

    def readinto(self, b):
        while not self._buf and not self._done:
            self._buf = self._next()
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n


def _exact(f, n: int) -> bytes:
    out = f.read(n)
    if len(out) != n:
        raise MigrateError("the file is cut off")
    return out


def new_passphrase() -> str:
    """Six groups of four letters/digits, e.g. k7m2-q9x4-...: ~124 bits."""
    abc = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(_secrets.choice(abc) for _ in range(4))
                    for _ in range(6))


def _passphrase(args, confirm: bool) -> str:
    if os.environ.get("DONNA_PASSPHRASE"):
        return os.environ["DONNA_PASSPHRASE"]
    if getattr(args, "passphrase_file", None):
        with open(os.path.expanduser(args.passphrase_file)) as f:
            return f.read().strip()
    if not sys.stdin.isatty():
        raise MigrateError("no passphrase: set DONNA_PASSPHRASE or "
                           "--passphrase-file")
    p = getpass.getpass("Passphrase: ")
    if confirm and getpass.getpass("Again: ") != p:
        raise MigrateError("the passphrases don't match")
    if len(p) < 8:
        raise MigrateError("use at least 8 characters")
    return p


# ---------------------------------------------------------------- places
def places(repo_data: str | None = None, workspace: str | None = None,
           home: str | None = None, repo: str | None = None) -> dict:
    """Where this install keeps things (the defaults follow env overrides)."""
    from . import persons, settings
    repo = os.path.abspath(repo or settings.REPO)
    home = os.path.abspath(home or os.path.expanduser("~"))
    data = os.path.abspath(repo_data or (os.path.join(repo, "data") if repo !=
                                         os.path.abspath(settings.REPO) else
                                         os.path.dirname(settings.data_root())))
    return {"repo": repo, "home": home, "data": data,
            "donna_data": os.path.join(data, "donna") if repo_data or
            data != os.path.dirname(os.path.abspath(settings.data_root()))
            else os.path.abspath(settings.data_root()),
            "asset": os.path.join(repo, "asset"),
            "env": os.path.join(repo, ".env"),
            "workspace": os.path.abspath(workspace or persons.workspace_root()),
            "claude": os.path.join(home, ".claude"),
            "launchagents": os.environ.get("DONNA_LAUNCHAGENTS_DIR")
            or os.path.join(home, "Library", "LaunchAgents")}


def people_config(data_dir: str) -> dict:
    """data/donna/people.json, or one built from this install's people."""
    p = os.path.join(data_dir, "donna", "people.json")
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    from . import persons
    try:
        cfg = persons.load()
        return {"version": cfg.get("version", 1), "owner": cfg["owner"],
                "people": [dict(p) for p in cfg["people"]]}
    except Exception:
        return {"version": 1, "owner": "", "people": []}


# ---------------------------------------------------------------- export
class Plan:
    def __init__(self):
        self.files = []          # (abs path, arcname, size, kind)
        self.skipped = []        # {"path", "why", "bytes"}
        self.skipped_bytes = 0
        self.reasons = {}        # why -> {"count", "bytes"}

    def skip(self, path, why, size=0):
        self.skipped_bytes += size
        r = self.reasons.setdefault(why, {"count": 0, "bytes": 0})
        r["count"] += 1
        r["bytes"] += size
        if len(self.skipped) < 2000:
            self.skipped.append({"path": path, "why": why, "bytes": size})


def _du(path: str) -> int:
    """Bytes under a skipped folder (so the manifest says what was left)."""
    total = 0
    for dp, _dn, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                pass
    return total


def _is_secret_path(rel_parts) -> bool:
    return any(p in SECRET_NAMES or p.startswith("cookies") for p in rel_parts)


def _walk(plan: Plan, root: str, arc: str, opts: dict, section: str,
          skip_top: dict | None = None, only_top: set | None = None):
    if not os.path.isdir(root):
        return
    out = os.path.abspath(opts.get("out") or "")
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        parts_dir = [] if rel_dir == "." else rel_dir.split(os.sep)
        keep = []
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                plan.skip(full, "symlink")
                continue
            if not parts_dir and only_top is not None and d not in only_top:
                continue
            if not parts_dir and skip_top and d in skip_top and \
                    not (d == "models" and opts.get("include_models")):
                plan.skip(full, skip_top[d], _du(full))
                continue
            if d in REBUILDABLE:
                plan.skip(full, "rebuildable", _du(full))
                continue
            if section == "workspace" and opts.get("workspace") == "light" \
                    and d in LIGHT_SKIP_DIRS:
                plan.skip(full, "build output/cache/logs (--workspace full "
                          "keeps it)", _du(full))
                continue
            if d in BROWSER_DIRS and not opts.get("include_browsers"):
                plan.skip(full, "browser profile (sign in again)", _du(full))
                continue
            if opts.get("no_secrets") and _is_secret_path([d]):
                plan.skip(full, "secret (--no-secrets)", _du(full))
                continue
            keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            if not parts_dir and only_top is not None and fn not in only_top:
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            import stat as _st
            if not _st.S_ISREG(st.st_mode):
                if _st.S_ISLNK(st.st_mode):
                    plan.skip(full, "symlink")
                continue
            if os.path.abspath(full) == out or fn in SKIP_FILES or \
                    fn.endswith(SKIP_SUFFIXES) or ".donna.part" in fn:
                continue
            if opts.get("no_secrets") and _is_secret_path([fn]):
                plan.skip(full, "secret (--no-secrets)", st.st_size)
                continue
            if section == "workspace" and opts.get("workspace") == "light" and \
                    os.path.splitext(fn)[1].lower() in LIGHT_SKIP_EXT:
                plan.skip(full, "media/model file (--workspace full keeps it)",
                          st.st_size)
                continue
            if section == "workspace" and opts.get("workspace") == "light" and \
                    st.st_size > opts.get("max_file_mb", 50) * (1 << 20):
                plan.skip(full, f"over {opts.get('max_file_mb', 50)} MB "
                          "(--workspace full keeps it)", st.st_size)
                continue
            rel = os.path.relpath(full, root)
            plan.files.append((full, f"{arc}/{rel}".replace(os.sep, "/"),
                               st.st_size, section))


def build_plan(opts: dict, where: dict) -> Plan:
    plan = Plan()
    people = opts.get("person") or []
    data = where["data"]
    if os.path.isdir(data):
        donna_rel = os.path.relpath(where["donna_data"], data)
        for name in sorted(os.listdir(data)):
            full = os.path.join(data, name)
            if name == donna_rel and os.path.isdir(full):
                skip = dict(DATA_DONNA_SKIP)
                only = None
                if people:
                    entries = set(os.listdir(full))
                    pdirs = {e for e in entries
                             if os.path.isdir(os.path.join(full, e))
                             and os.path.exists(os.path.join(full, e, "donna.db"))}
                    only = (entries - pdirs) | (pdirs & set(people))
                _walk(plan, full, f"data/{name}", opts, "data", skip, only)
            elif os.path.isdir(full):
                if name in REBUILDABLE or (name in BROWSER_DIRS and
                                           not opts.get("include_browsers")):
                    plan.skip(full, "rebuildable" if name in REBUILDABLE
                              else "browser profile (sign in again)")
                    continue
                if name == "people" and people:
                    _walk(plan, full, f"data/{name}", opts, "data", None,
                          set(people))
                else:
                    _walk(plan, full, f"data/{name}", opts, "data")
            else:
                _walk(plan, data, "data", opts, "data", None, {name})
    _walk(plan, where["asset"], "asset", opts, "asset")
    if os.path.isfile(where["env"]) and not opts.get("no_secrets"):
        plan.files.append((where["env"], "env/.env",
                           os.path.getsize(where["env"]), "env"))
    if opts.get("workspace", "light") != "none":
        ws = where["workspace"]
        only = None
        if people:
            from . import persons
            names = set()
            for pid in people:
                try:
                    names.add(os.path.basename(persons.get(pid).workspace))
                except Exception:
                    names.add(pid)
            only = names
        _walk(plan, ws, "workspace", opts, "workspace", None, only)
    if not opts.get("no_claude"):
        c = where["claude"]
        top = {"CLAUDE.md", "SKILLS-ROUTING.md", "settings.json", "skills",
               "agents", "commands", "flowcharts"}
        _walk(plan, c, "claude", opts, "claude", None, top)
        proj = os.path.join(c, "projects")
        if os.path.isdir(proj):
            for p in sorted(os.listdir(proj)):
                mem = os.path.join(proj, p, "memory")
                if os.path.isdir(mem):
                    _walk(plan, mem, f"claude/projects/{p}/memory", opts,
                          "claude")
    la = where["launchagents"]
    if os.path.isdir(la):
        for fn in sorted(os.listdir(la)):
            if fn.startswith(LABEL_PREFIXES) and fn.endswith(".plist"):
                full = os.path.join(la, fn)
                plan.files.append((full, f"launchagents/{fn}",
                                   os.path.getsize(full), "launchagents"))
    return plan


def _is_sqlite(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _sqlite_snapshot(path: str, tmpdir: str) -> str:
    """A consistent copy of a live (WAL) database."""
    dst = os.path.join(tmpdir, hashlib.sha1(path.encode()).hexdigest() + ".db")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        out = sqlite3.connect(dst)
        with out:
            src.backup(out)
        out.close()
    finally:
        src.close()
    return dst


def _scrub_json(raw: bytes) -> bytes:
    """--no-secrets: blank password/token/key fields in a JSON settings file."""
    try:
        obj = json.loads(raw)
    except ValueError:
        return raw

    def walk(o):
        if isinstance(o, dict):
            return {k: ("" if isinstance(v, str) and v and
                        any(s in k.lower() for s in SECRET_KEYS) else walk(v))
                    for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v) for v in o]
        return o
    return json.dumps(walk(obj), indent=1).encode()


class _Hashing(io.RawIOBase):
    """Exactly `size` bytes of f, hashed on the way. It never raises and
    never comes up short (that would leave a half-written tar member and a
    corrupt archive): a live file that grew is cut at `size`; one that
    shrank or failed to read is padded with zeros and flagged `short`."""

    def __init__(self, f, size: int):
        self.f, self.h, self.left, self.short = f, hashlib.sha256(), size, False

    def readable(self):
        return True

    def readinto(self, b):
        if self.left <= 0:
            return 0
        mv = memoryview(b)[:min(len(b), self.left)]
        got = 0
        while got < len(mv) and not self.short:
            try:
                n = self.f.readinto(mv[got:]) or 0
            except OSError:
                n = 0
            if n == 0:
                self.short = True
            got += n
        if got < len(mv):                 # shrank / failed: pad, never short
            mv[got:] = bytes(len(mv) - got)
        n = len(mv)
        self.h.update(mv)
        self.left -= n
        return n


def _version() -> str:
    from . import settings
    try:
        r = subprocess.run(["git", "-C", settings.REPO, "describe", "--always",
                            "--dirty", "--tags"], capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def default_out(owner: str = "") -> str:
    from . import persons
    try:
        base = persons.get(owner).workspace if owner else persons.workspace_root()
    except Exception:
        base = persons.workspace_root()
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    return os.path.join(base, "exports", f"donna-{stamp}{EXT}")


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _pack(part, passphrase, kdf, manifest, plan, opts, total, log) -> dict:
    sums, changed, late = {}, [], []
    t0, done = time.time(), 0
    with tempfile.TemporaryDirectory(prefix="donna-export-") as tmp, \
            open(part, "wb") as raw:
        os.chmod(part, 0o600)
        enc = EncryptedWriter(raw, passphrase, kdf)
        with tarfile.open(fileobj=enc, mode="w|gz", compresslevel=6) as tar:
            mb = json.dumps(manifest, indent=1).encode()
            ti = tarfile.TarInfo("manifest.json")
            ti.size, ti.mtime = len(mb), int(time.time())
            tar.addfile(ti, io.BytesIO(mb))
            for full, arc, size, kind in plan.files:
                src = full
                try:
                    if kind != "launchagents" and full.endswith(
                            (".db", ".sqlite", ".sqlite3")) and _is_sqlite(full):
                        src = _sqlite_snapshot(full, tmp)
                    mtime = int(os.path.getmtime(full))
                    mode = os.stat(full).st_mode & 0o777
                    if opts.get("no_secrets") and full.endswith(".json") and \
                            kind in ("data", "asset"):
                        with open(src, "rb") as f:
                            blob = _scrub_json(f.read())
                        ti = tarfile.TarInfo(arc)
                        ti.size, ti.mtime, ti.mode = len(blob), mtime, 0o600
                        tar.addfile(ti, io.BytesIO(blob))
                        sums[arc] = hashlib.sha256(blob).hexdigest()
                    else:
                        # Open first, size from the open file: a file
                        # replaced after this keeps the inode we read.
                        f = open(src, "rb", buffering=0)
                        try:
                            ti = tarfile.TarInfo(arc)
                            ti.size = os.fstat(f.fileno()).st_size
                            ti.mtime, ti.mode = mtime, mode
                            hf = _Hashing(f, ti.size)
                            tar.addfile(ti, hf)        # never raises mid-member
                        finally:
                            f.close()
                        sums[arc] = hf.h.hexdigest()
                        if hf.short:
                            changed.append(arc)
                except (OSError, sqlite3.Error) as e:
                    late.append({"path": full, "why": f"unreadable: {e}"})
                    continue
                finally:
                    if src != full:
                        try:
                            os.remove(src)
                        except OSError:
                            pass
                done += size
                if time.time() - t0 > 30:
                    log(f"  {_human(done)} of {_human(total)}")
                    t0 = time.time()
            cb = json.dumps({"files": sums, "changed_while_packing": changed,
                             "skipped_late": late}, indent=1).encode()
            ti = tarfile.TarInfo("checksums.json")
            ti.size, ti.mtime = len(cb), int(time.time())
            tar.addfile(ti, io.BytesIO(cb))
        enc.close()
    if changed:
        log(f"  {len(changed)} files changed while packing (kept as read): "
            + ", ".join(changed[:5]))
    return {"changed": changed, "skipped": late}


def verify(path: str, passphrase: str) -> int:
    """Decrypt the whole file and check every checksum; returns the count."""
    got = {}
    sums = None
    with open(path, "rb") as raw:
        rd = EncryptedReader(raw, passphrase)
        with tarfile.open(fileobj=io.BufferedReader(rd), mode="r|gz") as tar:
            for m in tar:
                if not m.isfile():
                    continue
                with tar.extractfile(m) as f:
                    if m.name == "checksums.json":
                        sums = json.loads(f.read())["files"]
                        continue
                    h = hashlib.sha256()
                    for block in iter(lambda: f.read(1 << 20), b""):
                        h.update(block)
                    got[m.name] = h.hexdigest()
    if sums is None:
        raise MigrateError("the package is incomplete (no checksums)")
    bad = [a for a, sha in sums.items() if got.get(a) != sha]
    if bad:
        raise MigrateError(f"{len(bad)} files don't match their checksum: "
                           + ", ".join(bad[:5]))
    return len(sums)


def export(out: str, passphrase: str, opts: dict | None = None,
           where: dict | None = None, log=print, kdf: dict | None = None) -> dict:
    """Write the .donna file; returns the manifest (with "out", "bytes")."""
    opts = dict(opts or {})
    out = os.path.abspath(os.path.expanduser(out))
    opts["out"] = out
    where = where or places()
    plan = build_plan(opts, where)
    sections: dict = {}
    for _full, _arc, size, kind in plan.files:
        s = sections.setdefault(kind, {"files": 0, "bytes": 0})
        s["files"] += 1
        s["bytes"] += size
    agents = []
    for full, _arc, _s, kind in plan.files:
        if kind == "launchagents":
            try:
                with open(full, "rb") as f:
                    pl = plistlib.load(f)
                agents.append({"label": pl.get("Label", ""),
                               "file": os.path.basename(full),
                               "program": pl.get("ProgramArguments") or
                               [pl.get("Program", "")]})
            except Exception:
                pass
    manifest = {
        "kind": "donna-export", "format": FORMAT, "layout": LAYOUT,
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "donna_version": _version(),
        "source": {"host": socket.gethostname(), "platform": platform.platform(),
                   "python": platform.python_version(),
                   "home": where["home"], "repo": where["repo"],
                   "data": where["data"], "donna_data": where["donna_data"],
                   "workspace": where["workspace"]},
        "people": people_config(where["data"]),
        "options": {k: v for k, v in opts.items() if k != "out"},
        "sections": sections, "launch_agents": agents,
        "skipped": list(plan.skipped), "skipped_bytes": plan.skipped_bytes,
        "skipped_reasons": plan.reasons,
    }
    total = sum(s["bytes"] for s in sections.values())
    log(f"Packing {len(plan.files)} files ({_human(total)}); skipping "
        f"{_human(plan.skipped_bytes)} (rebuildable, logs, browser profiles"
        + (", media, build output, big files" if opts.get("workspace") ==
           "light" else "") + ").")
    if opts.get("dry_run"):
        manifest["out"], manifest["bytes"] = None, 0
        return manifest
    os.makedirs(os.path.dirname(out), exist_ok=True)
    part = out + ".part"
    try:
        late = _pack(part, passphrase, kdf, manifest, plan, opts, total, log)
        log("Checking the file...")
        verify(part, passphrase)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    os.chmod(part, 0o600)
    os.replace(part, out)
    manifest["out"], manifest["bytes"] = out, os.path.getsize(out)
    manifest["changed_while_packing"] = late["changed"]
    manifest["skipped_late"] = late["skipped"]
    log(f"Wrote {out} ({_human(manifest['bytes'])}).")
    return manifest


# ---------------------------------------------------------------- import
def _target(arc: str, where: dict) -> str | None:
    """Archive name -> absolute destination (None: not restored here)."""
    parts = arc.split("/")
    if not parts or any(p in ("", ".", "..") for p in parts) or \
            arc.startswith("/") or "\\" in arc:
        raise MigrateError(f"unsafe path in the archive: {arc!r}")
    head, rest = parts[0], parts[1:]
    base = {"data": where["data"], "asset": where["asset"],
            "workspace": where["workspace"], "claude": where["claude"],
            "launchagents": None}.get(head, "")
    if head == "env" and rest == [".env"]:
        return where["env"]
    if head == "claude" and len(rest) >= 2 and rest[0] == "projects" and \
            where.get("_remaps"):
        rest = ["projects", _claude_project(rest[1], where["_remaps"])] + rest[2:]
    if base is None or base == "" or not rest:
        return None
    dst = os.path.abspath(os.path.join(base, *rest))
    if os.path.commonpath([dst, os.path.abspath(base)]) != os.path.abspath(base):
        raise MigrateError(f"unsafe path in the archive: {arc!r}")
    return dst


def _claude_key(path: str) -> str:
    """How Claude Code names a project folder: the path, non-alphanumerics -> '-'."""
    import re
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _claude_project(name: str, remaps) -> str:
    """~/.claude/projects/<old path key> -> the key of the remapped path."""
    for old, new in remaps:
        k = _claude_key(old)
        if name == k or name.startswith(k + "-"):
            return _claude_key(new) + name[len(k):]
    return name


def _remaps(src: dict, where: dict) -> list[tuple[str, str]]:
    """(old, new) prefixes, longest first; identical ones dropped."""
    pairs = [(src.get("donna_data"), where["donna_data"]),
             (src.get("data"), where["data"]),
             (src.get("repo"), where["repo"]),
             (src.get("workspace"), where["workspace"]),
             (src.get("home"), where["home"])]
    out = [(o.rstrip("/"), n.rstrip("/")) for o, n in pairs
           if o and n and o.rstrip("/") != n.rstrip("/")]
    return sorted(dict(out).items(), key=lambda p: -len(p[0]))


def _rewrite(s: str, remaps) -> str:
    """Replace old path prefixes (longest first, each spot once). A prefix
    only matches whole: /Users/a never rewrites /Users/ab or /Users/a-dev."""
    if not remaps:
        return s
    return _pattern(tuple(remaps)).sub(lambda m: dict(remaps)[m.group(0)], s)


_PATTERNS: dict = {}


def _pattern(remaps: tuple):
    import re
    if remaps not in _PATTERNS:
        alt = "|".join(re.escape(o) for o, _ in remaps)
        # Whole prefixes only: not inside a longer path (/Volumes/x/Users/a)
        # and not a longer name (/Users/ab, /Users/a-dev, /Users/a.bak); a
        # sentence-ending "." is fine.
        _PATTERNS[remaps] = re.compile(
            f"(?<![A-Za-z0-9_.-])(?:{alt})(?![A-Za-z0-9_-]|\\.[A-Za-z0-9])")
    return _PATTERNS[remaps]


def _rewrite_file(path: str, remaps) -> bool:
    ext = os.path.splitext(path)[1].lower()
    if ext not in TEXT_EXT:
        return False
    try:
        if os.path.getsize(path) > MAX_REWRITE_BYTES:
            return False
        with open(path, "rb") as f:
            raw = f.read()
        if b"\x00" in raw[:8192]:
            return False
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if not any(o in text for o, _ in remaps):
        return False
    new = _rewrite(text, remaps)
    if new == text:
        return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
    return True


_FTS_SHADOW = ("_data", "_idx", "_content", "_docsize", "_config",
               "_segments", "_segdir", "_stat")


def _rewrite_sqlite(path: str, remaps) -> int:
    """Rewrite old paths in the TEXT columns of ordinary tables."""
    con = sqlite3.connect(path)
    changed = 0
    try:
        con.create_function("donna_remap", 1,
                            lambda v: _rewrite(v, remaps)
                            if isinstance(v, str) else v, deterministic=True)
        rows = con.execute("SELECT name, sql FROM sqlite_master "
                           "WHERE type='table'").fetchall()
        virtual = {n for n, sql in rows if (sql or "").upper().startswith(
            "CREATE VIRTUAL")}
        for name, sql in rows:
            if name in virtual or name.startswith("sqlite_") or \
                    any(name.startswith(v) and name[len(v):] in _FTS_SHADOW
                        for v in virtual):
                continue
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')
                    if (r[2] or "").upper() in ("", "TEXT") or "CHAR" in
                    (r[2] or "").upper() or "CLOB" in (r[2] or "").upper()]
            for c in cols:
                like = " OR ".join(f'"{c}" LIKE ?' for _ in remaps)
                params = [f"%{o}%" for o, _ in remaps]
                try:
                    cur = con.execute(
                        f'UPDATE "{name}" SET "{c}" = donna_remap("{c}") '
                        f"WHERE typeof(\"{c}\")='text' AND ({like})", params)
                    changed += cur.rowcount
                except sqlite3.Error:
                    continue
        # Search indexes over the rewritten text: external-content fts5
        # tables are rebuilt from their table; Donna's file index (docs_fts +
        # docs_seen, keyed by absolute path) is cleared, refresh_docs
        # rebuilds it under the new paths on first use.
        for name, sql in rows:
            if name not in virtual or "fts5" not in (sql or "").lower():
                continue
            try:
                if "content=" in (sql or "").lower().replace(" ", ""):
                    con.execute(f'INSERT INTO "{name}"("{name}") VALUES (?)',
                                ("rebuild",))
                elif name == "docs_fts":
                    con.execute('DELETE FROM "docs_fts"')
                    if any(n == "docs_seen" for n, _ in rows):
                        con.execute('DELETE FROM "docs_seen"')
            except sqlite3.Error:
                continue
        con.commit()
    finally:
        con.close()
    return changed


# Positions in this Mac's Messages database (chat.db ROWIDs). The new Mac's
# chat.db numbers its rows differently, so these start fresh there ("from
# now on"): kept, they would make Donna answer old history or skip new texts.
CHAT_STATE_KEYS = ("chat_cursor", "strangers_cursor", "inflight")
CHAT_META_KEYS = ("imessage_last_rowid",)


def _reset_chat_positions(path: str) -> int:
    con = sqlite3.connect(path)
    n = 0
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        marks = ",".join("?" * len(CHAT_STATE_KEYS))
        if "state" in tables:
            n += con.execute(f"DELETE FROM state WHERE key IN ({marks})",
                             CHAT_STATE_KEYS).rowcount
        if "meta" in tables:
            marks = ",".join("?" * len(CHAT_META_KEYS))
            n += con.execute(f"DELETE FROM meta WHERE key IN ({marks})",
                             CHAT_META_KEYS).rowcount
        con.commit()
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return n


def read_manifest(path: str, passphrase: str) -> dict:
    with open(path, "rb") as raw:
        rd = EncryptedReader(raw, passphrase)
        with tarfile.open(fileobj=io.BufferedReader(rd), mode="r|gz") as tar:
            first = tar.next()
            if first is None or first.name != "manifest.json":
                raise MigrateError("no manifest in the file")
            return json.loads(tar.extractfile(first).read())


def _has_existing(where: dict) -> list[str]:
    found = []
    dd = where["donna_data"]
    if os.path.isdir(dd):
        for e in os.listdir(dd):
            if os.path.exists(os.path.join(dd, e, "donna.db")):
                found.append(os.path.join(dd, e, "donna.db"))
    if os.path.exists(os.path.join(where["data"], "ajap.db")):
        found.append(os.path.join(where["data"], "ajap.db"))
    return found


def import_(path: str, passphrase: str, where: dict | None = None,
            force: bool = False, agents: bool = True, load: bool = True,
            log=print) -> dict:
    """Restore a .donna file into this install. Returns the report."""
    where = where or places()
    existing = _has_existing(where)
    backup = None
    if existing and not force:
        raise MigrateError("this install already has Donna data ("
                           + ", ".join(existing[:3]) + "). Re-run with --force "
                           "to move it aside (kept as a backup) and import.")
    report = {"file": os.path.abspath(path), "started":
              dt.datetime.now().astimezone().isoformat(timespec="seconds"),
              "restored": 0, "bytes": 0, "rewritten_files": 0,
              "rewritten_rows": 0, "checksum_failures": [], "databases": {},
              "launch_agents": [], "problems": []}
    parent = os.path.dirname(os.path.abspath(where["data"]))
    os.makedirs(parent, exist_ok=True)
    staged = tempfile.mkdtemp(prefix=".donna-import-", dir=parent)
    try:
        written = {}            # arcname -> (staged path, sha)
        manifest = sums = None
        with open(path, "rb") as raw:
            rd = EncryptedReader(raw, passphrase)
            with tarfile.open(fileobj=io.BufferedReader(rd), mode="r|gz") as tar:
                for m in tar:
                    if manifest is None:
                        if m.name != "manifest.json":
                            raise MigrateError("no manifest in the file")
                        manifest = json.loads(tar.extractfile(m).read())
                        if manifest.get("format", 0) > FORMAT:
                            raise MigrateError("made by a newer Donna; update first")
                        log(f"Package from {manifest['source'].get('host')} "
                            f"made {manifest.get('created')} (Donna "
                            f"{manifest.get('donna_version')}).")
                        continue
                    if m.name == "checksums.json":
                        sums = json.loads(tar.extractfile(m).read())["files"]
                        continue
                    if not m.isfile():
                        report["problems"].append(f"skipped non-file {m.name}")
                        continue
                    _target(m.name, where)          # validates the path
                    dst = os.path.join(staged, *m.name.split("/"))
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    h = hashlib.sha256()
                    with tar.extractfile(m) as src, open(dst, "wb") as f:
                        for block in iter(lambda: src.read(1 << 20), b""):
                            h.update(block)
                            f.write(block)
                    os.chmod(dst, (m.mode & 0o777) or 0o600)
                    os.utime(dst, (m.mtime, m.mtime))
                    written[m.name] = (dst, h.hexdigest(), m.size)
        if manifest is None or sums is None:
            raise MigrateError("the package is incomplete")
        for arc, sha in sums.items():
            got = written.get(arc)
            if not got or got[1] != sha:
                report["checksum_failures"].append(arc)
        if report["checksum_failures"]:
            raise MigrateError(f"{len(report['checksum_failures'])} files failed"
                               " their checksum; nothing was changed")
        if existing:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = where["data"].rstrip("/") + f".before-import-{stamp}"
            shutil.move(where["data"], backup)
            report["backup"] = backup
            log(f"Moved the existing data aside to {backup}.")
            carried = {a.split("/", 1)[1] for a in written if a.startswith("data/")}
            report["kept_from_backup"] = _keep_unpackaged(backup, where["data"],
                                                          carried)
        remaps = _remaps(manifest["source"], where)
        report["remaps"] = remaps
        where = {**where, "_remaps": remaps}
        la_files = []
        for arc, (tmp, _sha, size) in sorted(written.items()):
            if arc.startswith("launchagents/"):
                la_files.append(tmp)
                continue
            dst = _target(arc, where)
            if not dst:
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                keep = dst + ".before-import"
                if not os.path.exists(keep):
                    shutil.copy2(dst, keep)
            shutil.move(tmp, dst)
            report["restored"] += 1
            report["bytes"] += size
            if arc.startswith("data/") and _is_sqlite(dst):    # Donna/AJAP's own
                report["chat_positions_reset"] = report.get(
                    "chat_positions_reset", 0) + _reset_chat_positions(dst)
            if remaps:
                if _is_sqlite(dst):
                    try:
                        report["rewritten_rows"] += _rewrite_sqlite(dst, remaps)
                    except sqlite3.Error as e:
                        report["problems"].append(f"{arc}: {e}")
                elif _rewrite_file(dst, remaps):
                    report["rewritten_files"] += 1
        pj = os.path.join(where["donna_data"], "people.json")
        if not os.path.exists(pj) and manifest.get("people"):
            os.makedirs(os.path.dirname(pj), exist_ok=True)
            with open(pj, "w") as f:
                json.dump(manifest["people"], f, indent=1)
            report["people_json"] = "written from the manifest"
        if manifest.get("layout") != LAYOUT:
            report["legacy_fixups"] = _legacy_fixups(where)
        if agents:
            report["launch_agents"] = install_agents(la_files, remaps, where,
                                                     load=load, log=log)
            report["launch_agents"] += _install_core_agents(where, load, log)
        for root in (where["data"], where["asset"]):
            for dp, _dn, fns in os.walk(root):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    if fn.endswith((".db", ".sqlite", ".sqlite3")) and _is_sqlite(p):
                        try:
                            con = sqlite3.connect(p)
                            ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                            con.close()
                        except sqlite3.Error as e:
                            ok = str(e)
                        report["databases"][os.path.relpath(p, where["data"])] = ok
        bad = {k: v for k, v in report["databases"].items() if v != "ok"}
        if bad:
            report["problems"].append(f"databases not ok: {bad}")
        report["people"] = [p.get("id") for p in
                            (manifest.get("people") or {}).get("people", [])]
        report["manifest"] = {k: manifest.get(k) for k in
                              ("created", "donna_version", "sections", "source")}
        report["ok"] = not report["problems"]
        report["finished"] = dt.datetime.now().astimezone().isoformat(
            timespec="seconds")
        os.makedirs(where["donna_data"], exist_ok=True)
        with open(os.path.join(where["donna_data"], "import-report.json"), "w") as f:
            json.dump(report, f, indent=1)
        log(f"Restored {report['restored']} files ({_human(report['bytes'])}), "
            f"remapped paths in {report['rewritten_files']} files and "
            f"{report['rewritten_rows']} database rows; "
            f"{len(report['databases'])} databases checked"
            + ("" if report["ok"] else f"; PROBLEMS: {report['problems']}") + ".")
        return report
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def _keep_unpackaged(backup: str, data: str, carried=frozenset()) -> list[str]:
    """--force: what a package never carries (downloaded models, logs, browser
    sign-ins) comes back from the moved-aside data instead of being lost."""
    kept = []
    for dp, dirnames, _fns in os.walk(backup):
        rel = os.path.relpath(dp, backup)
        for d in list(dirnames):
            r = os.path.normpath(os.path.join(rel, d))
            top = r.split(os.sep)
            if (len(top) == 2 and top[0] == "donna" and top[1] in DATA_DONNA_SKIP) \
                    or d in BROWSER_DIRS:
                dirnames.remove(d)
                dst = os.path.join(data, r)
                pre = r.replace(os.sep, "/") + "/"
                if any(c.startswith(pre) for c in carried):
                    continue                 # the package brings this one
                if not os.path.exists(dst):
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.move(os.path.join(dp, d), dst)
                    kept.append(r)
    return kept


def _legacy_fixups(where: dict) -> list[str]:
    """A package from the original install: move its files to where this
    repo looks for them."""
    done = []
    sec = os.path.join(where["donna_data"], "secrets")
    if os.path.isdir(sec):
        for pid in os.listdir(sec):
            d = os.path.join(sec, pid)
            new = os.path.join(d, "sso.json")
            if not os.path.isdir(d) or os.path.exists(new):
                continue
            # The old install named the school sign-in file after the school.
            old = [f for f in os.listdir(d) if f.endswith(".json")]
            if len(old) == 1:
                shutil.copy2(os.path.join(d, old[0]), new)
                os.chmod(new, 0o600)
                done.append(f"secrets/{pid}/{old[0]} -> sso.json")
    return done


def _is_core_agent(pl: dict) -> bool:
    args = [str(a) for a in (pl.get("ProgramArguments") or [])]
    return pl.get("Label") in LEGACY_CORE_LABELS or \
        (len(args) >= 3 and args[1:3] == ["-m", "donna"]) or \
        any(a.endswith(("donna/watch/watch.sh", "/donna-ears")) for a in args)


def _install_core_agents(where: dict, load: bool, log=print) -> list[dict]:
    """This install's own agents from launchd/*.plist.template (the ears
    helper only if it is built: `python -m donna agents install --with-ears`)."""
    from . import launchagents as la
    try:
        paths = la.install(la.CORE, load=load, directory=where["launchagents"])
    except Exception as e:
        log(f"  Donna's own agents: not installed ({e}); run "
            "`python -m donna agents install`")
        return [{"label": "core", "error": str(e)}]
    out = []
    for p in paths:
        lab = os.path.basename(p)[:-6]
        loaded = load and la.may_load(where["launchagents"])
        out.append({"label": lab, "plist": p, "ready": True, "loaded": loaded})
        log(f"  agent {lab}: " + ("loaded" if loaded else "installed"))
    return out


def install_agents(files: list[str], remaps, where: dict, load: bool = True,
                   log=print) -> list[dict]:
    """Old plists -> new paths. Donna's own (python -m donna ...) run on this
    install's Python; others keep theirs if it exists here. Loaded with
    launchctl only when load and the program exists."""
    out = []
    la = where["launchagents"]
    os.makedirs(la, exist_ok=True)
    names = {os.path.basename(t) for t in files}
    have = {}                     # "-m donna run" etc. -> label already here
    for fn in os.listdir(la):
        if fn.endswith(".plist") and fn not in names:
            try:
                with open(os.path.join(la, fn), "rb") as f:
                    a = list(plistlib.load(f).get("ProgramArguments") or [])
                if len(a) >= 3 and a[1:3] == ["-m", "donna"]:
                    have[tuple(a[1:])] = fn[:-6]
            except Exception:
                continue
    for tmp in files:
        try:
            with open(tmp, "rb") as f:
                pl = plistlib.load(f)
        except Exception as e:
            out.append({"file": os.path.basename(tmp), "error": str(e)})
            continue
        if _is_core_agent(pl):
            continue                 # _install_core_agents writes fresh ones
        pl = _remap_obj(pl, remaps)
        args = list(pl.get("ProgramArguments") or [])
        if len(args) >= 3 and args[1] == "-m" and args[2] == "donna":
            if tuple(args[1:]) in have:
                out.append({"label": pl.get("Label", ""), "ready": False,
                            "loaded": False, "why": "already installed as "
                            + have[tuple(args[1:])]})
                log(f"  agent {pl.get('Label')}: skipped (already installed "
                    f"as {have[tuple(args[1:])]})")
                continue
            args[0] = sys.executable
            pl["ProgramArguments"] = args
            pl["WorkingDirectory"] = where["repo"]
        prog = args[0] if args else pl.get("Program", "")
        ready = bool(prog) and os.path.exists(prog)
        label = pl.get("Label") or os.path.basename(tmp)[:-6]
        dst = os.path.join(la, os.path.basename(tmp))
        for k in ("StandardOutPath", "StandardErrorPath"):
            if pl.get(k):
                os.makedirs(os.path.dirname(pl[k]), exist_ok=True)
        if os.path.exists(dst):
            bdir = os.path.join(where["donna_data"], "launchagents-before-import")
            os.makedirs(bdir, exist_ok=True)
            keep = os.path.join(bdir, os.path.basename(dst))
            if not os.path.exists(keep):            # the first original wins
                shutil.copy2(dst, keep)
        with open(dst, "wb") as f:
            plistlib.dump(pl, f)
        item = {"label": label, "plist": dst, "ready": ready,
                "loaded": False}
        if not ready:
            item["why"] = f"{prog} isn't on this machine yet (set up that project, then load it)"
        elif load and sys.platform == "darwin" and _may_load(la):
            uid = os.getuid()
            subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"],
                           capture_output=True)
            r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", dst],
                               capture_output=True, text=True)
            item["loaded"] = r.returncode == 0
            if r.returncode:
                item["why"] = (r.stderr or r.stdout).strip()[:200]
        out.append(item)
        log(f"  agent {label}: " + ("loaded" if item["loaded"] else
                                     "installed" + (f" ({item.get('why')})"
                                                    if item.get("why") else "")))
    return out


def _may_load(directory: str) -> bool:
    """launchctl only for plists in the real ~/Library/LaunchAgents."""
    try:
        from . import launchagents
        return launchagents.may_load(directory)
    except Exception:
        return False


def _remap_obj(o, remaps):
    if isinstance(o, str):
        return _rewrite(o, remaps)
    if isinstance(o, list):
        return [_remap_obj(v, remaps) for v in o]
    if isinstance(o, dict):
        return {k: _remap_obj(v, remaps) for k, v in o.items()}
    return o


# ---------------------------------------------------- "package yourself"
def _pidfile() -> str:
    from . import settings
    return os.path.join(settings.data_root(), "export.pid")


_CHILDREN: list = []       # exports this process started (reaped in running())


def running() -> int | None:
    for p in list(_CHILDREN):          # a finished child is no zombie "alive"
        if p.poll() is not None:
            _CHILDREN.remove(p)
    try:
        with open(_pidfile()) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start_background(person_id: str, out: str = "", workspace: str = "light",
                     dest: str = "") -> dict:
    """Start `python -m donna export --notify <person>` detached (survives
    restarts). Returns {"out", "passphrase", "pid"} or {"error"}."""
    from . import settings
    out = os.path.expanduser(out or default_out(person_id))
    if dest:
        d = os.path.expanduser(dest)
        if not os.path.isdir(d):
            return {"error": f"{dest} isn't a folder on this Mac"}
        out = os.path.join(d, os.path.basename(out))
    claim = _claim()
    if claim is not True:
        return {"error": f"a package is already being made (pid {claim})"}
    pw = new_passphrase()       # always fresh: never one the model picked
    logs = os.path.join(settings.data_root(), "logs")
    env = {**os.environ, "DONNA_PASSPHRASE": pw, "DONNA_EXPORT_CLAIMED": "1"}
    try:
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, "export.log"), "a") as lf:
            p = subprocess.Popen([sys.executable, "-m", "donna", "export",
                                  "--out", out, "--workspace", workspace,
                                  "--notify", person_id],
                                 cwd=settings.REPO, env=env, stdout=lf,
                                 stderr=lf, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
        with open(_pidfile(), "w") as f:
            f.write(str(p.pid))
        if hasattr(p, "poll"):
            _CHILDREN.append(p)
    except OSError as e:
        _release()
        return {"error": f"couldn't start: {e}"}
    return {"out": out, "passphrase": pw, "pid": p.pid}


def _claim():
    """Take the one-export-at-a-time lock (export.pid, created exclusively).
    Returns True, or the pid of the export already running."""
    path = _pidfile()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pid = running()
            if pid:
                return pid
            try:
                os.remove(path)            # stale: that export is gone
            except OSError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return True
    return running() or 0


def _release():
    try:
        os.remove(_pidfile())
    except OSError:
        pass


def _notify(person_id: str, text: str) -> None:
    """Text the person through the reminders file (the daemon sends it)."""
    try:
        from . import capabilities as caps
        due = (dt.datetime.now() + dt.timedelta(minutes=1)).strftime(
            "%Y-%m-%d %H:%M")
        caps.call(person_id, "add_reminder", {"text": text, "due": due})
    except Exception as e:
        print(f"couldn't queue the text: {e}", file=sys.stderr)


# ---------------------------------------------------------------- CLI
def main_export(argv) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna export")
    ap.add_argument("--out", default="")
    ap.add_argument("--workspace", choices=("light", "full", "none"),
                    default="light")
    ap.add_argument("--max-file-mb", type=int, default=50)
    ap.add_argument("--no-secrets", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    ap.add_argument("--include-browsers", action="store_true")
    ap.add_argument("--include-models", action="store_true")
    ap.add_argument("--person", action="append", default=[])
    ap.add_argument("--passphrase-file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repo", help="the install to export (default: this one)")
    ap.add_argument("--notify", default="",
                    help="person id to text when done (used by 'package yourself')")
    a = ap.parse_args(argv)
    opts = {"workspace": a.workspace, "max_file_mb": a.max_file_mb,
            "no_secrets": a.no_secrets, "no_claude": a.no_claude,
            "include_browsers": a.include_browsers,
            "include_models": a.include_models, "person": a.person,
            "dry_run": a.dry_run}
    pidf = None
    try:
        if a.dry_run:
            m = export(a.out or default_out(a.notify), "", opts,
                       where=places(repo=a.repo))
            for k, s in sorted(m["sections"].items()):
                print(f"  {k:13} {s['files']:7} files  {_human(s['bytes'])}")
            print(f"  skipped       {_human(m['skipped_bytes'])}")
            return 0
        pw = _passphrase(a, confirm=True)
        if os.environ.get("DONNA_EXPORT_CLAIMED") != "1":
            claim = _claim()
            if claim is not True:
                print(f"export failed: another export is running (pid {claim})",
                      file=sys.stderr)
                return 1
        pidf = _pidfile()
        m = export(a.out or default_out(a.notify), pw, opts,
                   where=places(repo=a.repo))
        if a.notify:
            _notify(a.notify, f"Your Donna package is ready: {m['out']} "
                    f"({_human(m['bytes'])}). Open it on the new Mac with "
                    f"`python -m donna import <file>` and the passphrase I "
                    f"gave you. Details: docs/MIGRATION.md")
        return 0
    except (MigrateError, OSError, ValueError, tarfile.TarError,
            sqlite3.Error) as e:
        print(f"export failed: {e}", file=sys.stderr)
        if a.notify:
            _notify(a.notify, f"Packaging Donna failed: {e}")
        return 1
    finally:
        if pidf:
            try:
                os.remove(pidf)
            except OSError:
                pass


def main_import(argv) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna import")
    ap.add_argument("file")
    ap.add_argument("--inspect", action="store_true",
                    help="show the manifest, change nothing")
    ap.add_argument("--force", action="store_true",
                    help="move existing data aside and import")
    ap.add_argument("--no-agents", action="store_true")
    ap.add_argument("--no-load", action="store_true",
                    help="write launch agents but don't load them")
    ap.add_argument("--repo", help="where asset/ and .env go (default: this repo)")
    ap.add_argument("--repo-data")
    ap.add_argument("--workspace-root")
    ap.add_argument("--home")
    ap.add_argument("--passphrase-file")
    a = ap.parse_args(argv)
    try:
        pw = _passphrase(a, confirm=False)
        if a.inspect:
            m = read_manifest(a.file, pw)
            print(json.dumps({k: m[k] for k in m if k != "skipped"}, indent=1))
            print(f"({len(m.get('skipped', []))} skipped entries not shown)")
            return 0
        where = places(a.repo_data, a.workspace_root, a.home, a.repo)
        rep = import_(a.file, pw, where, force=a.force, agents=not a.no_agents,
                      load=not a.no_load)
        return 0 if rep["ok"] else 2
    except (MigrateError, OSError, ValueError, tarfile.TarError,
            sqlite3.Error) as e:
        print(f"import failed: {e}", file=sys.stderr)
        return 1


def main(argv) -> int:
    """python -m donna export|import ... (argv[0] is the command)."""
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "export":
        return main_export(rest)
    if cmd == "import":
        return main_import(rest)
    print("usage: python -m donna export [...] | import FILE [...]")
    return 2
