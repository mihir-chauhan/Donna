"""One number per job, the same in every text about it.

A job that waits on its person gets a small number (#1, #2, ...) the first
time anything texts about it — Donna's batch list, AJAP's question, sign-in
and approval texts, the digest, the review packet — and keeps it until the
job is finished (applied, skipped, deleted, archived, back in the queue). A
freed number is not handed out again for REUSE_SECS, so a late "skip 2"
can't land on a different job; once no number is held or recently freed,
counting starts again at 1.

How replies use it (replies.py, donna/ajap_ops.py):
  "approve 2", "skip 2", "2 approve"   the whole job #2
  "2a <answer>", "2b ok"                job #2's first / second question
  "2 123456"                           a sign-in code for job #2

The number lives in the person's database (job_numbers), so AJAP and Donna
read the same one.
"""
from __future__ import annotations

import sqlite3
import time

#: A freed number is not reused for this long.
REUSE_SECS = 12 * 3600

#: Listing statuses in which a job no longer waits on anyone: its number is
#: freed.
FREE_STATUSES = ("applied", "skipped", "filtered", "deleted", "queued",
                 "failed")

_TABLE = """CREATE TABLE IF NOT EXISTS job_numbers (
    num INTEGER PRIMARY KEY,
    listing_id TEXT NOT NULL UNIQUE,
    assigned_at REAL,
    freed_at REAL
)"""


def _ensure(store) -> None:
    store.conn.execute(_TABLE)


def _finished(listing: dict | None) -> bool:
    return (listing is None or listing.get("status") in FREE_STATUSES
            or bool(listing.get("archived_at")))


def _release(store, now: float) -> None:
    """Free the numbers of jobs that no longer wait on anyone."""
    rows = store.conn.execute(
        "SELECT j.num, l.status, l.archived_at, l.id AS lid FROM job_numbers "
        "j LEFT JOIN listings l ON l.id = j.listing_id "
        "WHERE j.freed_at IS NULL").fetchall()
    done = [r["num"] for r in rows
            if r["lid"] is None or r["status"] in FREE_STATUSES
            or r["archived_at"]]
    if done:
        store.conn.executemany("UPDATE job_numbers SET freed_at=? WHERE num=?",
                               [(now, n) for n in done])
        store.conn.commit()


def number(store, listing_id: str, assign: bool = True,
           now: float = None) -> int | None:
    """This job's number. A job still waiting gets one if it has none (with
    `assign`); a finished one keeps showing its number for REUSE_SECS, then
    has none."""
    if not listing_id:
        return None
    now = time.time() if now is None else now
    _ensure(store)
    _release(store, now)
    row = store.conn.execute(
        "SELECT num, freed_at FROM job_numbers WHERE listing_id=?",
        (listing_id,)).fetchone()
    listing = store.get_listing(listing_id)
    if row is not None:
        if row["freed_at"] is None:
            return row["num"]
        if _finished(listing):
            return row["num"] if now - row["freed_at"] < REUSE_SECS else None
        # Waiting again (a redo came back): the old number, if still its own.
        store.conn.execute("UPDATE job_numbers SET freed_at=NULL WHERE num=?",
                           (row["num"],))
        store.conn.commit()
        return row["num"]
    if not assign or _finished(listing):
        return None
    for _ in range(5):
        held = store.conn.execute(
            "SELECT MAX(num) FROM job_numbers WHERE freed_at IS NULL "
            "OR freed_at > ?", (now - REUSE_SECS,)).fetchone()[0]
        num = int(held or 0) + 1
        try:
            store.conn.execute("DELETE FROM job_numbers WHERE num=?", (num,))
            store.conn.execute(
                "INSERT INTO job_numbers (num, listing_id, assigned_at) "
                "VALUES (?,?,?)", (num, listing_id, now))
            store.conn.commit()
            return num
        except sqlite3.IntegrityError:      # another thread took it
            store.conn.rollback()
    return None


def listing_for(store, num, now: float = None) -> str | None:
    """The job a number names: the one holding it, else the one that held it
    until recently (so "skip 2" after it went through says so)."""
    try:
        num = int(str(num).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else now
    _ensure(store)
    _release(store, now)
    row = store.conn.execute(
        "SELECT listing_id, freed_at FROM job_numbers WHERE num=?",
        (num,)).fetchone()
    if row is None:
        return None
    if row["freed_at"] is not None and now - row["freed_at"] >= REUSE_SECS:
        return None
    return row["listing_id"]


def tag(store, listing_id: str, assign: bool = True) -> str:
    """"#2" (or "" without a number)."""
    n = number(store, listing_id, assign=assign)
    return f"#{n}" if n else ""


def letter(index: int) -> str:
    """0 -> "a", 25 -> "z", 26 -> "aa"."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(ord("a") + rem) + out
    return out
