"""One person's knowledge base: everything Donna and they have said, and what
Donna has learned from it.

    data/donna/<person>/donna.db
      messages       every text both ways (role user | donna | event), with
                     timestamps; messages_fts is its full-text index
      summaries      rolling summaries of the conversation (reflect.py)
      approvals      confirmations Donna asked for (spending, sending to others)
      state          small key/value state (cursor, style stats, timers...)
      docs_fts       full-text index of the notes below and of the person's
                     reminder/notes files (capabilities), refreshed by mtime
    data/donna/<person>/notes/<topic>.md    curated long-term memory
    data/donna/<person>/notes/index.md      one line per topic

Each person has their own folder and database: nothing is shared, so one
person's memory can never turn up in the other's retrieval.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time

from . import private_paths, settings

TOPICS = ("people", "preferences", "projects", "school", "schedule", "jobs",
          "ideas", "health", "places", "misc")

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,            -- user | donna | event
    text TEXT NOT NULL,
    meta TEXT DEFAULT '{}'
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages', content_rowid='id',
    tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    upto_id INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    kind TEXT NOT NULL,            -- spend | send
    summary TEXT NOT NULL,
    task_id TEXT,
    payload TEXT DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'pending',   -- pending|approved|denied|used|expired
    note TEXT DEFAULT '',
    resolved REAL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sent (digest TEXT PRIMARY KEY, ts REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    path UNINDEXED, title, body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS docs_seen (path TEXT PRIMARY KEY, mtime REAL);
"""

_STOP = set("""a an and are as at be but by can could did do does for from
had has have hey hi how i i'm im if in into is it it's its just me my of on
or our please so that the their them then there these they this to u up us
was we were what when where which who why will with would you your yo ok okay
donna lol haha pls thx""".split())


def _now() -> float:
    return time.time()


def day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def fts_query(text: str, limit_terms: int = 8) -> str:
    """A forgiving FTS5 OR-query from free text ("" when nothing useful)."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9']{1,}", str(text or "").lower())
    seen, terms = set(), []
    for w in words:
        w = w.strip("'")
        if len(w) < 2 or w in _STOP or w in seen:
            continue
        seen.add(w)
        terms.append('"' + w.replace('"', "") + '"')
        if len(terms) >= limit_terms:
            break
    return " OR ".join(terms)


def safe_topic(topic: str) -> str:
    t = re.sub(r"[^a-z0-9_-]+", "-", str(topic or "").strip().lower()).strip("-")
    return t[:40] or "misc"


class KnowledgeBase:
    """Thread-safe (one connection, one lock); cheap to open."""

    def __init__(self, person_id: str, root: str = None):
        self.person_id = person_id
        self.dir = settings.person_dir(person_id, root)
        self.notes_dir = os.path.join(self.dir, "notes")
        os.makedirs(self.notes_dir, exist_ok=True)
        self.db_path = os.path.join(self.dir, "donna.db")
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False,
                                    timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.extra_doc_dirs: list = []      # reminder/notes files to index

    def close(self):
        with self._lock:
            self.conn.close()

    # ------------------------------------------------------------ state
    def get(self, key: str, default=None):
        with self._lock:
            row = self.conn.execute("SELECT value FROM state WHERE key=?",
                                    (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return row["value"]

    def set(self, key: str, value) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                              (key, json.dumps(value)))
            self.conn.commit()

    # ------------------------------------------------------------ messages
    def add_message(self, role: str, text: str, ts: float = None,
                    **meta) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO messages (ts, role, text, meta) VALUES (?,?,?,?)",
                (ts or _now(), role, str(text), json.dumps(meta)))
            self.conn.commit()
            return cur.lastrowid

    def recent(self, n: int = 24) -> list:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                (int(n),)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def messages_since(self, after_id: int) -> list:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE id > ? ORDER BY id",
                (int(after_id),)).fetchall()
        return [dict(r) for r in rows]

    def last_message(self, role: str = None) -> dict | None:
        sql = "SELECT * FROM messages"
        args = ()
        if role:
            sql += " WHERE role=?"
            args = (role,)
        with self._lock:
            row = self.conn.execute(sql + " ORDER BY id DESC LIMIT 1",
                                    args).fetchone()
        return dict(row) if row else None

    def search_messages(self, text: str, limit: int = 8,
                        before_id: int = None) -> list:
        q = fts_query(text)
        if not q:
            return []
        sql = ("SELECT m.* FROM messages_fts f JOIN messages m ON m.id=f.rowid "
               "WHERE messages_fts MATCH ?")
        args = [q]
        if before_id:
            sql += " AND m.id < ?"
            args.append(int(before_id))
        sql += " ORDER BY bm25(messages_fts) LIMIT ?"
        args.append(int(limit))
        try:
            with self._lock:
                rows = self.conn.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []
        return [dict(r) for r in rows]

    def count(self, role: str = None) -> int:
        sql, args = "SELECT COUNT(*) FROM messages", ()
        if role:
            sql, args = sql + " WHERE role=?", (role,)
        with self._lock:
            return int(self.conn.execute(sql, args).fetchone()[0])

    # ------------------------------------------------------------ sent texts
    def note_sent(self, digest: str) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO sent VALUES (?,?)",
                              (digest, _now()))
            self.conn.execute("DELETE FROM sent WHERE ts < ?",
                              (_now() - 7 * 86400,))
            self.conn.commit()

    def was_sent(self, digest: str) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM sent WHERE digest=?",
                                     (digest,)).fetchone() is not None

    # ------------------------------------------------------------ summaries
    def latest_summary(self) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM summaries ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def add_summary(self, text: str, upto_id: int) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO summaries (ts, upto_id, text) VALUES (?,?,?)",
                (_now(), int(upto_id), str(text)))
            self.conn.commit()

    # ------------------------------------------------------------ notes
    def note_path(self, topic: str) -> str:
        return os.path.join(self.notes_dir, safe_topic(topic) + ".md")

    def topics(self) -> list:
        out = []
        for name in sorted(os.listdir(self.notes_dir)):
            if name.endswith(".md") and name != "index.md":
                out.append(name[:-3])
        return out

    def read_note(self, topic: str) -> str:
        if safe_topic(topic) == "index":
            return self.index_text()
        try:
            with open(self.note_path(topic)) as fh:
                return fh.read()
        except OSError:
            return ""

    def write_note(self, topic: str, content: str) -> str:
        """Replace a topic's note (dates are the writer's job)."""
        topic = safe_topic(topic)
        content = str(content or "").strip()
        path = self.note_path(topic)
        if not content:
            if os.path.exists(path):
                os.remove(path)
        else:
            if not content.startswith("#"):
                content = f"# {topic}\n\n{content}"
            with open(path, "w") as fh:
                fh.write(content + "\n")
        self.rebuild_index()
        return path

    def append_note(self, topic: str, fact: str, ts: float = None) -> str:
        topic = safe_topic(topic)
        fact = " ".join(str(fact or "").split())
        body = self.read_note(topic).rstrip()
        if not body:
            body = f"# {topic}"
        if fact and fact.lower() not in body.lower():
            body += f"\n- ({day(ts or _now())}) {fact}"
        return self.write_note(topic, body)

    def rebuild_index(self) -> None:
        lines = [f"# What I know about {self.person_id}", ""]
        for topic in self.topics():
            text = self.read_note(topic)
            facts = [ln for ln in text.splitlines()
                     if ln.strip().startswith("-")]
            first = facts[0].strip("- ").strip() if facts else ""
            lines.append(f"- {topic}: {len(facts)} notes"
                         + (f" (e.g. {first[:70]})" if first else ""))
        with open(os.path.join(self.notes_dir, "index.md"), "w") as fh:
            fh.write("\n".join(lines) + "\n")

    def index_text(self) -> str:
        try:
            with open(os.path.join(self.notes_dir, "index.md")) as fh:
                return fh.read()
        except OSError:
            return ""

    def all_notes(self) -> dict:
        return {t: self.read_note(t) for t in self.topics()}

    # ------------------------------------------------------------ doc index
    def _doc_files(self) -> list:
        out = []
        for d in [self.notes_dir, *self.extra_doc_dirs]:
            if not d or not os.path.isdir(d):
                continue
            for base, _dirs, files in os.walk(d):
                if private_paths.is_private(base):
                    _dirs[:] = []
                    continue
                for name in files:
                    if name.endswith((".md", ".txt", ".json")) and \
                            name != "index.md":
                        out.append(os.path.join(base, name))
                if base.count(os.sep) - d.count(os.sep) >= 2:
                    _dirs[:] = []
        for f in getattr(self, "extra_doc_files", []) or []:
            if os.path.isfile(f) and not private_paths.is_private(f):
                out.append(f)
        return list(dict.fromkeys(out))

    def refresh_docs(self) -> int:
        """Re-index notes and reminder/notes files whose mtime changed."""
        changed = 0
        files = self._doc_files()
        with self._lock:
            seen = {r["path"]: r["mtime"] for r in
                    self.conn.execute("SELECT * FROM docs_seen")}
            for path in files:
                try:
                    mtime = os.path.getmtime(path)
                    if seen.get(path) == mtime:
                        continue
                    with open(path, errors="replace") as fh:
                        body = fh.read(200_000)
                except OSError:
                    continue
                self.conn.execute("DELETE FROM docs_fts WHERE path=?", (path,))
                self.conn.execute(
                    "INSERT INTO docs_fts (path, title, body) VALUES (?,?,?)",
                    (path, os.path.basename(path), body))
                self.conn.execute("INSERT OR REPLACE INTO docs_seen VALUES "
                                  "(?,?)", (path, mtime))
                changed += 1
            for gone in set(seen) - set(files):
                self.conn.execute("DELETE FROM docs_fts WHERE path=?", (gone,))
                self.conn.execute("DELETE FROM docs_seen WHERE path=?", (gone,))
                changed += 1
            self.conn.commit()
        return changed

    def search_docs(self, text: str, limit: int = 5) -> list:
        """[{path, title, snippet}] best matches among notes/reminders."""
        self.refresh_docs()
        q = fts_query(text)
        if not q:
            return []
        try:
            with self._lock:
                rows = self.conn.execute(
                    "SELECT path, title, snippet(docs_fts, 2, '', '', ' … ', 40)"
                    " AS snip FROM docs_fts WHERE docs_fts MATCH ? "
                    "ORDER BY bm25(docs_fts) LIMIT ?", (q, int(limit))
                ).fetchall()
        except sqlite3.Error:
            return []
        return [{"path": r["path"], "title": r["title"], "snippet": r["snip"]}
                for r in rows]

    # ------------------------------------------------------------ approvals
    def add_approval(self, kind: str, summary: str, task_id: str = None,
                     payload: dict = None) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO approvals (created, kind, summary, task_id, "
                "payload) VALUES (?,?,?,?,?)",
                (_now(), kind, summary, task_id, json.dumps(payload or {})))
            self.conn.commit()
            return cur.lastrowid

    def approval(self, approval_id: int) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM approvals WHERE id=?",
                                    (int(approval_id),)).fetchone()
        return dict(row) if row else None

    def approvals(self, state: str = "pending") -> list:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM approvals WHERE state=? ORDER BY id",
                (state,)).fetchall()
        return [dict(r) for r in rows]

    def set_approval(self, approval_id: int, state: str, note: str = "") -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE approvals SET state=?, note=?, resolved=? WHERE id=?",
                (state, note, _now(), int(approval_id)))
            self.conn.commit()

    def expire_approvals(self, max_age: float = 3 * 86400) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE approvals SET state='expired', resolved=? WHERE "
                "state IN ('pending','approved') AND created < ?",
                (_now(), _now() - max_age))
            self.conn.commit()
