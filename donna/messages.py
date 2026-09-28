"""Donna's Messages layer: read each person's chat, send texts and files.

This Mac's Messages is signed into Donna's own Apple ID. Each person's chat
is an ordinary 1:1 chat between Donna and their handle — the handle comes
from their Contacts name (persons.py), through AJAP's imessage module. Only
their incoming messages (is_from_me=0, from their handle) are input; every
is_from_me=1 row is Donna's own outgoing text; group chats are never read
(chatdb.Reader reads 1:1 chats only). Anyone else texting Donna is logged
(sender only, never the text) and ignored.

`MessagesIO` is the real thing; tests and the simulator use `FakeIO`, which
has the same methods and never touches Messages or chat.db.
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time

log = logging.getLogger("donna.messages")

from ajap.imessage import SEND_FILE_SCRIPT  # noqa: E402  (one copy of the fix)

# Messages can only attach files it is allowed to read; copying into a folder
# under ~/Pictures is the usual way to make an arbitrary file sendable.
ATTACH_DIR = os.path.expanduser("~/Pictures/Donna")


class MessagesIO:
    """Real Messages, through AJAP's imessage/chatdb modules."""

    def __init__(self, configs: dict):
        self.configs = configs          # person_id -> AJAP AppConfig
        self._lock = threading.Lock()

    def handles(self, person_id: str) -> list:
        """Their handles: resolved from Contacts (AJAP), plus any listed
        under "handles" in people.json."""
        from ajap import chatdb, replies
        out = list(replies.handles(self.configs[person_id]))
        try:
            from . import persons
            extra = persons.get(person_id).handles
        except Exception:
            extra = ()
        seen = {chatdb.normalize_handle(h) for h in out}
        for h in extra:
            if chatdb.normalize_handle(h) not in seen:
                out.append(h)
                seen.add(chatdb.normalize_handle(h))
        return out

    def readable(self) -> bool:
        from ajap import chatdb
        return chatdb.cached_access(max_age=30.0)[0] == chatdb.OK

    def max_rowid(self) -> int:
        from ajap import chatdb
        return chatdb.Reader().max_rowid()

    def read(self, person_id: str, after_rowid: int) -> list:
        from ajap import chatdb
        who = self.handles(person_id)
        if not who:
            return []
        return chatdb.Reader().messages_after(who, int(after_rowid))

    def strangers(self, known: list, after_rowid: int) -> list:
        """Handles (not texts) that messaged Donna 1:1 and aren't one of the
        two people, since `after_rowid`."""
        from ajap import chatdb
        wanted = {chatdb.normalize_handle(h) for h in known if h}
        try:
            conn = chatdb._connect(chatdb.path())
            try:
                rows = conn.execute(
                    "SELECT DISTINCT h.id AS sender FROM message m "
                    "JOIN handle h ON h.ROWID = m.handle_id "
                    "WHERE m.ROWID > ? AND m.is_from_me = 0",
                    (int(after_rowid),)).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
        return [r["sender"] for r in rows
                if chatdb.normalize_handle(r["sender"]) not in wanted]

    def send(self, person_id: str, text: str) -> bool:
        from ajap import imessage
        with self._lock, imessage.unheld():   # Donna already decided
            ok, detail = imessage.send_text(self.configs[person_id], text)
        if not ok:
            log.warning("text to %s not sent: %s", person_id, detail)
        return ok

    def send_file(self, person_id: str, path: str) -> tuple:
        from ajap import imessage
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            return False, f"no such file: {path}"
        handle, _how, err = imessage.resolve_handle(self.configs[person_id])
        if not handle:
            return False, err
        os.makedirs(ATTACH_DIR, exist_ok=True)
        staged = os.path.join(ATTACH_DIR, f"{int(time.time())}-"
                              + os.path.basename(path))
        shutil.copy2(path, staged)
        with self._lock:
            ok, out = imessage._run_in("Messages", SEND_FILE_SCRIPT,
                                       [handle, staged],
                                       imessage.SEND_TIMEOUT_SECS)
        return ok, (handle if ok else out)


def _fake_handles() -> dict:
    """+1555000000<n> per configured person (tests, the simulator)."""
    try:
        from . import persons
        ids = persons.IDS
    except Exception:
        ids = ("me",)
    # The fixture people (tests/fixtures/people.json) keep stable numbers.
    out = {"me": ["+15550000001"], "alex": ["+15550000002"]}
    n = 3
    for pid in ids:
        if pid not in out:
            out[pid] = [f"+155500000{n:02d}"]
            n += 1
    return out


class FakeIO:
    """In-memory Messages for tests and the simulator: `incoming` rows are
    added with `say`, sent texts are captured in `sent`."""

    def __init__(self, handles: dict = None):
        self._handles = handles or _fake_handles()
        self.rows = []              # dicts like chatdb.Reader returns
        self.sent = []              # (person_id, text)
        self.files = []             # (person_id, path)
        self._rowid = 100
        self._lock = threading.Lock()

    def handles(self, person_id):
        return list(self._handles.get(person_id, []))

    def readable(self):
        return True

    def max_rowid(self):
        return self._rowid

    def say(self, person_id, text, when=None, from_me=False, sender=None,
            attachments=None, is_audio=False):
        with self._lock:
            self._rowid += 1
            row = {"rowid": self._rowid, "guid": f"G{self._rowid}",
                   "text": text, "is_from_me": from_me,
                   "sender": sender or (self._handles[person_id][0]
                                        if not from_me else ""),
                   "when": when or time.time(), "person": person_id,
                   "attachments": list(attachments or []),
                   "is_audio": bool(is_audio)}
            self.rows.append(row)
            return row

    def read(self, person_id, after_rowid):
        return [dict(r) for r in self.rows
                if r["rowid"] > after_rowid and r["person"] == person_id]

    def strangers(self, known, after_rowid):
        return []

    def send(self, person_id, text):
        with self._lock:
            self.sent.append((person_id, text))
            # As Messages does: Donna's own text lands in the chat as from_me.
            self._rowid += 1
            self.rows.append({"rowid": self._rowid, "guid": f"G{self._rowid}",
                              "text": text, "is_from_me": True, "sender": "",
                              "when": time.time(), "person": person_id})
        return True

    def send_file(self, person_id, path):
        with self._lock:
            self.files.append((person_id, path))
            self._rowid += 1
            self.rows.append({"rowid": self._rowid, "guid": f"G{self._rowid}",
                              "text": f"[attachment: {os.path.basename(path)}]",
                              "is_from_me": True, "sender": "",
                              "when": time.time(), "person": person_id})
        return True, "fake"

    def texts(self, person_id=None):
        return [t for p, t in self.sent if person_id in (None, p)]
