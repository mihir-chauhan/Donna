"""Reading replies from Messages' own database, read-only.

AppleScript can send an iMessage but cannot read one that arrived, so the
replies to AJAP's texts are read from `~/Library/Messages/chat.db` — the
SQLite file Messages itself keeps. It is opened with `mode=ro` (never
written, never locked for writing) while Messages runs; the database is in WAL
mode, and a read-only connection still sees the newest rows in the -wal file.

macOS protects that folder: the process running AJAP (Terminal, iTerm, or the
Python interpreter itself when AJAP runs as an app) needs **Full Disk Access**
(System Settings > Privacy & Security > Full Disk Access). Without it opening
the file fails with "unable to open database file" / "authorization denied";
`access()` names that case precisely so the doctor, the readiness checklist and
the log can say what to do.

Only what the reply service asks for is read: messages newer than a ROWID it
has already seen, in the 1:1 chats with one person's handles. Nothing here
logs message text.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
import threading
import time

log = logging.getLogger("ajap.chatdb")

#: Messages' database. AJAP_CHAT_DB overrides it (tests point it at a fixture).
DEFAULT_PATH = os.path.expanduser("~/Library/Messages/chat.db")

#: Apple's epoch: message.date counts from 2001-01-01 UTC.
APPLE_EPOCH = 978307200

OK, DENIED, MISSING, ERROR = "ok", "denied", "missing", "error"

_DENIED_MARKERS = ("unable to open", "authorization denied", "not authorized",
                   "operation not permitted", "permission denied")


def path() -> str:
    return os.environ.get("AJAP_CHAT_DB") or DEFAULT_PATH


def fda_help() -> str:
    """What to do when chat.db cannot be read, naming the app to allow."""
    term = os.environ.get("TERM_PROGRAM", "")
    host = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm",
            "vscode": "Visual Studio Code"}.get(term, term)
    who = (f"{host} (the app AJAP runs in)" if host else
           f"the app that runs AJAP (Terminal, or {sys.executable})")
    return ("give Full Disk Access to " + who + ": System Settings > Privacy "
            "& Security > Full Disk Access, turn it on (use + to add it if it "
            "is not listed), then quit and reopen it and AJAP. Until then "
            "AJAP can text you but cannot read your replies.")


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _is_denied(err: Exception) -> bool:
    return isinstance(err, PermissionError) or any(
        m in str(err).lower() for m in _DENIED_MARKERS)


def access(db_path: str = None) -> tuple:
    """(status, detail): whether chat.db can be read, WITHOUT reading any
    message — only the schema is touched. status is ok | denied | missing |
    error."""
    db_path = db_path or path()
    try:
        os.stat(db_path)
    except FileNotFoundError:
        return MISSING, (f"{db_path} does not exist — is Messages set up and "
                         "signed in on this Mac?")
    except PermissionError as err:
        return DENIED, f"macOS blocked reading {db_path} ({err.strerror})"
    except OSError as err:
        return ERROR, str(err)
    try:
        with open(db_path, "rb") as fh:
            fh.read(16)
        conn = _connect(db_path)
        try:
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as err:
        if _is_denied(err):
            return DENIED, f"macOS blocked reading {db_path} ({err})"
        return ERROR, f"{db_path}: {err}"
    return OK, db_path


_access_lock = threading.Lock()
_access_cache = {}          # path -> (checked_at, (status, detail))


def cached_access(db_path: str = None, max_age: float = 60.0) -> tuple:
    """access(), remembered for a minute (the send path asks per message)."""
    db_path = db_path or path()
    now = time.monotonic()
    with _access_lock:
        hit = _access_cache.get(db_path)
        if hit and now - hit[0] < max_age:
            return hit[1]
    result = access(db_path)
    with _access_lock:
        _access_cache[db_path] = (now, result)
    return result


def clear_cache() -> None:
    with _access_lock:
        _access_cache.clear()


# ----------------------------------------------------------- decoding

def decode_attributed_body(blob) -> str | None:
    """The plain text inside message.attributedBody (an NSArchiver
    "typedstream" of an NSAttributedString). Newer macOS leaves message.text
    NULL and keeps the text only here.

    The string follows the NSString class name: a '+' marker, a length (one
    byte, or 0x81 + 2 bytes / 0x82 + 4 bytes little-endian), then UTF-8.
    """
    if not blob:
        return None
    data = bytes(blob)
    at = data.find(b"NSString")
    if at < 0:
        return None
    plus = data.find(b"+", at + len(b"NSString"))
    if plus < 0 or plus - at > 32:
        return None
    i = plus + 1
    if i >= len(data):
        return None
    first = data[i]
    if first == 0x81:
        length, start = int.from_bytes(data[i + 1:i + 3], "little"), i + 3
    elif first == 0x82:
        length, start = int.from_bytes(data[i + 1:i + 5], "little"), i + 5
    else:
        length, start = first, i + 1
    raw = data[start:start + length]
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace")


def unix_time(apple_date) -> float:
    """message.date (nanoseconds since 2001 on current macOS, seconds on old
    ones) as a Unix timestamp."""
    try:
        value = float(apple_date or 0)
    except (TypeError, ValueError):
        return 0.0
    if value > 1e12:
        value /= 1e9
    return value + APPLE_EPOCH if value else 0.0


def normalize_handle(handle: str) -> str:
    """A handle as it compares: an email lowercased, a phone number as its
    last ten digits (Contacts gives "(555) 123-0000", Messages "+15551230000")."""
    text = str(handle or "").strip()
    if text.lower().startswith(("tel:", "mailto:")):
        text = text.split(":", 1)[1]
    if "@" in text:
        return text.lower()
    digits = re.sub(r"\D", "", text)
    return digits[-10:] if len(digits) >= 10 else digits


# ----------------------------------------------------------- reading

class Reader:
    """Read-only queries against chat.db. Open, read, close — never held."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or path()

    def _columns(self, conn, table: str) -> set:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

    def max_rowid(self) -> int:
        conn = _connect(self.db_path)
        try:
            row = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()

    def one_to_one_chats(self, conn, handles) -> list:
        """ROWIDs of the 1:1 chats with any of `handles` (never a group)."""
        wanted = {normalize_handle(h) for h in handles if h}
        wanted.discard("")
        if not wanted:
            return []
        found = []
        rows = conn.execute(
            "SELECT c.ROWID AS chat, c.chat_identifier AS ident, "
            "(SELECT COUNT(*) FROM chat_handle_join j WHERE j.chat_id = c.ROWID)"
            " AS members FROM chat c").fetchall()
        for row in rows:
            if row["members"] > 1:
                continue            # a group chat, whoever is in it
            if normalize_handle(row["ident"]) in wanted:
                found.append(row["chat"])
        return found

    def messages_after(self, handles, after_rowid: int, limit: int = 200) -> list:
        """New messages in the 1:1 chats with `handles`, oldest first:
        [{rowid, guid, text, is_from_me, sender, when}]. Tapbacks, edits'
        bookkeeping rows and group events are left out."""
        conn = _connect(self.db_path)
        try:
            chats = self.one_to_one_chats(conn, handles)
            if not chats:
                return []
            cols = self._columns(conn, "message")
            extra = ""
            if "associated_message_type" in cols:
                extra += " AND COALESCE(m.associated_message_type, 0) = 0"
            if "item_type" in cols:
                extra += " AND COALESCE(m.item_type, 0) = 0"
            body = ("m.attributedBody" if "attributedBody" in cols
                    else "NULL")
            audio = ("m.is_audio_message" if "is_audio_message" in cols
                     else "0")
            marks = ",".join("?" * len(chats))
            rows = conn.execute(
                f"SELECT DISTINCT m.ROWID AS rowid, m.guid AS guid, "
                f"m.text AS text, {body} AS body, m.is_from_me AS is_from_me, "
                f"m.date AS date, h.id AS sender, {audio} AS is_audio "
                f"FROM message m JOIN chat_message_join cmj "
                f"ON cmj.message_id = m.ROWID "
                f"LEFT JOIN handle h ON h.ROWID = m.handle_id "
                f"WHERE cmj.chat_id IN ({marks}) AND m.ROWID > ?{extra} "
                f"ORDER BY m.ROWID LIMIT ?",
                (*chats, int(after_rowid), int(limit))).fetchall()
            files = self._attachments(conn, [r["rowid"] for r in rows])
        finally:
            conn.close()
        out = []
        for row in rows:
            text = row["text"]
            if not text:
                text = decode_attributed_body(row["body"])
            out.append({"rowid": int(row["rowid"]), "guid": row["guid"] or "",
                        "text": (text or "").replace("￼", "").strip(),
                        "is_from_me": bool(row["is_from_me"]),
                        "sender": row["sender"] or "",
                        "when": unix_time(row["date"]),
                        "is_audio": bool(row["is_audio"]),
                        "attachments": files.get(int(row["rowid"]), [])})
        return out

    def _attachments(self, conn, rowids) -> dict:
        """message ROWID -> [{path, mime, uti, name}] for those messages
        (a voice message is one audio attachment). {} when the tables are
        not there."""
        if not rowids:
            return {}
        marks = ",".join("?" * len(rowids))
        try:
            rows = conn.execute(
                f"SELECT j.message_id AS mid, a.filename AS filename, "
                f"a.mime_type AS mime, a.uti AS uti, "
                f"a.transfer_name AS name FROM message_attachment_join j "
                f"JOIN attachment a ON a.ROWID = j.attachment_id "
                f"WHERE j.message_id IN ({marks}) ORDER BY a.ROWID",
                [int(r) for r in rowids]).fetchall()
        except sqlite3.Error:
            return {}
        out = {}
        for row in rows:
            out.setdefault(int(row["mid"]), []).append({
                "path": os.path.expanduser(row["filename"] or ""),
                "mime": row["mime"] or "", "uti": row["uti"] or "",
                "name": row["name"] or ""})
        return out
