"""SQLite persistence for Donna tasks (thread-safe, tiny)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    person_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    workspace TEXT NOT NULL,
    folder TEXT NOT NULL,
    state TEXT NOT NULL,
    session_id TEXT,
    started REAL NOT NULL,
    updated REAL NOT NULL,
    last_update TEXT NOT NULL DEFAULT '',
    artifacts TEXT NOT NULL DEFAULT '[]',
    pending_question TEXT,
    pending_replies TEXT NOT NULL DEFAULT '[]',
    result TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT 'small',
    worktrees TEXT NOT NULL DEFAULT '[]',
    boot REAL,
    origin TEXT NOT NULL DEFAULT 'person'
);
CREATE INDEX IF NOT EXISTS tasks_person ON tasks(person_id, started);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    created REAL NOT NULL,
    resolved REAL,
    approved INTEGER,
    note TEXT
);
"""

_JSON_COLS = ("artifacts", "pending_replies", "worktrees")
# Columns added after the first databases existed.
_ADDED = {"size": "TEXT NOT NULL DEFAULT 'small'", "worktrees": "TEXT NOT NULL DEFAULT '[]'", "boot": "REAL",
          "origin": "TEXT NOT NULL DEFAULT 'person'"}


class TaskStore:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(tasks)")}
        for c, decl in _ADDED.items():
            if c not in cols:
                self._db.execute(f"ALTER TABLE tasks ADD COLUMN {c} {decl}")

    def close(self):
        with self._lock:
            self._db.close()

    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        for c in _JSON_COLS:
            try:
                d[c] = json.loads(d[c] or "[]")
            except ValueError:
                d[c] = []
        return d

    def insert(self, **t):
        t = dict(t)
        for c in _JSON_COLS:
            t[c] = json.dumps(t.get(c, []))
        cols = ",".join(t)
        q = ",".join("?" for _ in t)
        with self._lock:
            self._db.execute(f"INSERT INTO tasks ({cols}) VALUES ({q})", tuple(t.values()))

    def update(self, task_id: str, **fields):
        if not fields:
            return
        fields.setdefault("updated", time.time())
        for c in _JSON_COLS:
            if c in fields:
                fields[c] = json.dumps(fields[c])
        sets = ",".join(f"{k}=?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), task_id))

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def for_person(self, person_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM tasks WHERE person_id=? ORDER BY started DESC", (person_id,)).fetchall()
        return [self._row(r) for r in rows]

    def in_states(self, states: tuple[str, ...]) -> list[dict]:
        q = ",".join("?" for _ in states)
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM tasks WHERE state IN ({q}) ORDER BY started", states).fetchall()
        return [self._row(r) for r in rows]

    # approvals -------------------------------------------------------------
    def add_approval(self, approval_id, task_id, person_id, kind, summary):
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO approvals (approval_id,task_id,person_id,kind,summary,created)"
                " VALUES (?,?,?,?,?,?)", (approval_id, task_id, person_id, kind, summary, time.time()))

    def resolve_approval(self, approval_id, approved: bool, note: str):
        with self._lock:
            self._db.execute(
                "UPDATE approvals SET resolved=?, approved=?, note=? WHERE approval_id=?",
                (time.time(), int(bool(approved)), note or "", approval_id))

    def approvals_for(self, task_id) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM approvals WHERE task_id=? ORDER BY created", (task_id,)).fetchall()]
