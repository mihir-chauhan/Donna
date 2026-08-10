"""SQLite persistence for AJAP.

One connection per thread (sqlite3 objects are not thread-safe); Store is cheap
to construct, so worker threads create their own.
"""
from __future__ import annotations


import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import string
import time
from difflib import SequenceMatcher
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from . import config, filters

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,             -- source-scoped id, e.g. simplify:<uuid>
    source TEXT NOT NULL,            -- simplify | zshah | ats:greenhouse | ...
    company TEXT, title TEXT, url TEXT, url_norm TEXT,
    season TEXT, location TEXT, sponsorship TEXT,
    posted_at TEXT, discovered_at REAL,
    -- queued | applying | prepared | awaiting_approval | needs_review |
    -- applied | skipped | failed | filtered   (see STATUSES below)
    status TEXT NOT NULL DEFAULT 'queued',
    status_reason TEXT, applied_at REAL, notes TEXT,
    cost_usd REAL,                    -- API cost of the application attempt
    -- >0 placed ahead by you, <0 sent to the back, 0 ordered by queue_order
    priority INTEGER DEFAULT 0,
    job_type TEXT,                    -- internship | new_grad | coop | ''
    board_url TEXT,                   -- where it was found, when not the ATS link
    outcome TEXT,                     -- after applying: interviewing | rejected | offer | withdrawn
    posted_iso TEXT,                  -- posted_at as sortable UTC ISO, '' if unknown
    in_us INTEGER DEFAULT 1,          -- 0 when the location is clearly outside the US
    archived_at REAL,                 -- set: kept on record, out of every active list
    archived_from TEXT                -- the status it had when archived
);
CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status);
CREATE INDEX IF NOT EXISTS idx_listings_urlnorm ON listings(url_norm);

CREATE TABLE IF NOT EXISTS qa (
    question_norm TEXT PRIMARY KEY,
    question TEXT, answer TEXT, updated_at REAL
);

CREATE TABLE IF NOT EXISTS credentials (
    site TEXT PRIMARY KEY,
    email TEXT, password TEXT, created_at REAL,
    login_url TEXT, status TEXT, updated_at REAL, notes TEXT
);

-- What was written into each application: the recap shown for review, and
-- the edits you make there before approving.
CREATE TABLE IF NOT EXISTS applications (
    listing_id TEXT PRIMARY KEY,
    cover_letter TEXT,
    cover_letter_engine TEXT,
    answers TEXT,                    -- JSON list, see Store.set_answers
    confident INTEGER DEFAULT 0,     -- 1 = eligible for auto-submit
    review_state TEXT DEFAULT 'none',-- none|pending|changes_requested|approved|submitting|submitted|failed
    review_token TEXT UNIQUE,        -- unguessable id in the emailed link
    review_note TEXT,                -- your note when requesting changes
    presence TEXT DEFAULT '',        -- for jobs needing you: '' | at_mac | later
    emailed_at REAL, approved_at REAL, submitted_at REAL, updated_at REAL
);

-- One row per application started, for the per-hour / per-day pace limits.
CREATE TABLE IF NOT EXISTS apply_log (
    listing_id TEXT, started_at REAL
);
CREATE INDEX IF NOT EXISTS idx_apply_log_time ON apply_log(started_at);

CREATE TABLE IF NOT EXISTS web_sessions (
    token TEXT PRIMARY KEY, created_at REAL, expires_at REAL
);

CREATE TABLE IF NOT EXISTS profile (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,            -- resume | letter | transcript | other
    label TEXT, path TEXT UNIQUE
);

-- Extra context (knowledge.py): the person's own earlier writing — saved
-- application paragraphs and the like — kept as extracted text so Claude can
-- reuse it. Deliberately NOT the docs table: every doc there is offered to
-- the form filler as an uploadable file, and these never are.
CREATE TABLE IF NOT EXISTS context_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT, path TEXT UNIQUE,
    pages INTEGER DEFAULT 0, words INTEGER DEFAULT 0,
    text TEXT DEFAULT '', warning TEXT DEFAULT '',
    size INTEGER DEFAULT 0, mtime REAL DEFAULT 0, added_at REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS boards (
    key TEXT PRIMARY KEY,            -- platform:token
    platform TEXT, token TEXT,
    last_seen_match REAL DEFAULT 0,  -- last time this board produced a filter-matching listing
    last_polled REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS review_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL,
    question_norm TEXT NOT NULL,     -- for dedupe across re-runs of the same job
    question TEXT NOT NULL,
    context TEXT,
    -- question | note | blocker | captcha | verify | sms | mfa | login |
    -- security_question (the last five can be answered remotely: remoteauth.py)
    kind TEXT DEFAULT 'question',
    answer TEXT,
    resolved INTEGER DEFAULT 0,
    created_at REAL,                 -- for a code: when the site sent it
    -- remote sign-in steps: '' waiting for you | provided | resend | applying
    auth_state TEXT DEFAULT '',
    auth_error TEXT,                 -- why the site refused what you sent
    provided_at REAL,
    UNIQUE(listing_id, question_norm)
);
CREATE INDEX IF NOT EXISTS idx_review_listing ON review_items(listing_id);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Two-way Messages (replies.py). Each question AJAP could not answer, each
-- sign-in code and each approval it texted about. Texts name them by the
-- job's number (job_numbers): "2a" (a question), "2 <code>", "approve 2";
-- the old Q<id> / C<id> / A<id> codes are still read.
CREATE TABLE IF NOT EXISTS msg_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- Q question | C sign-in code | A approval
    listing_id TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',    -- Q: the question normalized; C: review item id
    label TEXT,                      -- Q: the question as the form shows it
    field TEXT,                      -- Q: JSON {type, options, required, locator}
    posting TEXT,                    -- Q: the posting's text, for a suggestion
    suggestion TEXT,
    suggested INTEGER DEFAULT 0,     -- 1 once a suggestion was tried
    state TEXT DEFAULT 'pending',    -- pending | sent | answered | skipped | closed
    answer TEXT,
    created_at REAL, sent_at REAL, answered_at REAL,
    UNIQUE(kind, listing_id, ref)
);
-- Every text AJAP sent, as a digest: a safety net so its own messages are
-- never mistaken for your replies.
CREATE TABLE IF NOT EXISTS msg_sent (digest TEXT PRIMARY KEY, sent_at REAL);
-- One number per job waiting on its person, the same in every text about it
-- (jobnums.py). freed_at: when it stopped waiting; not reused for a while.
CREATE TABLE IF NOT EXISTS job_numbers (
    num INTEGER PRIMARY KEY,
    listing_id TEXT NOT NULL UNIQUE,
    assigned_at REAL,
    freed_at REAL
);
"""

# Every listing status, in the order a job moves through them.
STATUSES = ("queued", "applying", "prepared", "awaiting_approval",
            "needs_review", "applied", "skipped", "failed", "filtered",
            # Out of every active list. archived: kept on record (an applied
            # one stays "applied" and is only flagged by archived_at);
            # deleted: its application is gone and the row only stays so
            # discovery never queues the posting again.
            "archived", "deleted")

# Review states of an application record (the `applications` table).
REVIEW_STATES = ("none", "pending", "changes_requested", "approved",
                 "submitting", "submitted", "failed")

OUTCOMES = ("", "interviewing", "rejected", "offer", "withdrawn")

# Query parameters that say how someone arrived, not which posting it is.
_TRACKING_PARAMS = {"gh_src", "lever-source", "lever-origin", "ref", "source",
                    "src", "embed", "lang", "mobile", "needsredirect", "icims"}
# Path suffixes that open the same posting's form rather than its description.
_APPLY_SUFFIXES = {"apply", "application"}
# ATS hosts whose first path segment is a board token: case-insensitive there,
# but written both ways ("Chatterly" / "chatterly") by different sources.
_TOKEN_HOSTS = {"jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com",
                "boards.greenhouse.io"}
_WORKDAY_LOCALE_RE = re.compile(r"^[a-z]{2}-[a-z]{2}$", re.I)
# Bump when normalize_url changes, so stored url_norm values are recomputed
# (Store.refresh_url_norms) instead of silently disagreeing with new rows.
URL_NORM_VERSION = 2

# Bump when the derived ordering columns (posted_iso, in_us) or the meaning
# of priority change, so existing rows are backfilled once on open.
QUEUE_ORDER_VERSION = 1

# Queue orders (AppConfig.queue_order). Manual priority always comes first.
QUEUE_ORDERS = ("newest", "found", "job_type")
JOB_TYPE_RANK = ("new_grad", "internship", "coop")

# A board that fails this many polls in a row is only retried once a week.
BOARD_MAX_FAILURES = 3
BOARD_RETRY_SECS = 7 * 86400


def normalize_url(url: str) -> str:
    """Canonical form for cross-source dedupe: one posting, one string.

    The same job reaches AJAP as a Simplify link (`.../application?embed=true`),
    a zshah link on the company's own domain (`careers.acme.com/?gh_jid=123`)
    and a direct board link (`job-boards.greenhouse.io/Acme/jobs/123`). Greenhouse
    job ids are unique across the whole platform, so every Greenhouse posting
    collapses to `boards.greenhouse.io/jobs/<id>` whichever page linked it.
    """
    if not url:
        return ""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    # boards.greenhouse.io and job-boards.greenhouse.io serve the same postings
    host = host.replace("job-boards.greenhouse.io", "boards.greenhouse.io")
    params = {k: v for k, v in parse_qsl(parts.query)
              if k.lower() not in _TRACKING_PARAMS
              and not k.lower().startswith("utm_")}
    segs = [s for s in parts.path.split("/") if s]
    while segs and segs[-1].lower() in _APPLY_SUFFIXES:
        segs.pop()

    gh_id = params.get("gh_jid", "")
    if host == "boards.greenhouse.io":
        if [s.lower() for s in segs[:2]] == ["embed", "job_app"]:
            gh_id = params.get("token", "") or gh_id
        elif len(segs) >= 3 and segs[1] == "jobs":
            gh_id = segs[2]
    if gh_id.isdigit():
        return f"https://boards.greenhouse.io/jobs/{gh_id}"

    if host in _TOKEN_HOSTS and segs:
        segs[0] = segs[0].lower()
    elif host.endswith("myworkdayjobs.com") and segs and \
            _WORKDAY_LOCALE_RE.match(segs[0]):
        segs.pop(0)  # /en-US/ and friends: same posting, different language
    path = "/" + "/".join(segs) if segs else ""
    return urlunsplit(("https", host, path, urlencode(sorted(params.items())), ""))


def manual_listing_id(url_norm: str) -> str:
    """The id of a listing you added by hand: derived from its normalized URL,
    so the same link gets the same id in every person's database."""
    return "manual:" + hashlib.sha1(url_norm.encode()).hexdigest()[:16]


def queue_order_sql(order="found", us_first: bool = False) -> str:
    """The ORDER BY terms that put queued listings in working order.

    `order` is a queue_order string, or an AppConfig (its queue_order and
    us_first are used). Manual priority always comes first, then — with
    us_first — US postings before the rest, then:
      newest    posted date, newest first; undated after dated, then most
                recently found
      found     discovery order, oldest first (the historic behaviour)
      job_type  new grad, internship, co-op, other — each newest first
    rowid breaks the remaining ties so paging is stable.
    """
    if not isinstance(order, str):
        order, us_first = (getattr(order, "queue_order", "found"),
                           getattr(order, "us_first", False))
    keys = ["priority DESC"]
    if us_first:
        keys.append("COALESCE(in_us, 1) DESC")
    newest = ["COALESCE(posted_iso, '') = ''", "posted_iso DESC",
              "discovered_at DESC"]
    if order == "newest":
        keys += newest
    elif order == "job_type":
        rank = " ".join(f"WHEN '{t}' THEN {i}" for i, t in enumerate(JOB_TYPE_RANK))
        keys += [f"CASE job_type {rank} ELSE {len(JOB_TYPE_RANK)} END"] + newest
    else:
        keys.append("discovered_at ASC")
    return ", ".join(keys + ["rowid ASC"])


def normalize_question(q: str) -> str:
    q = q.lower()
    q = re.sub(r"[^a-z0-9 ]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


class Store:
    def __init__(self, db_path: str = None, data_dir: str = None):
        """`data_dir` is the owning person's data folder (cover letters,
        documents); None means the single-person default. Person.store() and
        Store.for_config(cfg) pass both."""
        config.ensure_dirs()
        self.db_path = db_path or config.DB_PATH
        self.data_dir = data_dir or ""
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        # The GUI reads this database on the Tk main thread while the poller and
        # the worker write to it. Under the default rollback journal a writer
        # locks the whole file, so every write the background threads make is a
        # moment the window cannot repaint. WAL lets the readers carry on, and
        # synchronous=NORMAL drops the per-commit fsync to one at checkpoint —
        # the failure it trades away is a power cut losing the last few seconds
        # of discovery, which the next poll re-reads anyway.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    @classmethod
    def for_config(cls, cfg) -> "Store":
        """The database of the person `cfg` is for (see people.Person.config)."""
        return cls(db_path=config.db_path_for(cfg),
                   data_dir=getattr(cfg, "data_dir", "") or None)

    def _migrate(self):
        """Add columns introduced after a database was first created.

        CREATE TABLE IF NOT EXISTS silently leaves an existing table alone, so a
        new column in SCHEMA never reaches a database that already exists.
        """
        added = {
            "listings": (("cost_usd", "REAL"), ("priority", "INTEGER DEFAULT 0"),
                         ("job_type", "TEXT"), ("board_url", "TEXT"),
                         ("outcome", "TEXT"), ("posted_iso", "TEXT"),
                         ("in_us", "INTEGER DEFAULT 1"),
                         ("archived_at", "REAL"), ("archived_from", "TEXT")),
            "credentials": (("login_url", "TEXT"), ("status", "TEXT"),
                            ("updated_at", "REAL"), ("notes", "TEXT")),
            "boards": (("failures", "INTEGER DEFAULT 0"),),
            "applications": (("presence", "TEXT DEFAULT ''"),),
            "review_items": (("auth_state", "TEXT DEFAULT ''"),
                             ("auth_error", "TEXT"), ("provided_at", "REAL")),
        }
        for table, columns in added.items():
            have = {r["name"] for r in
                    self.conn.execute(f"PRAGMA table_info({table})")}
            for column, decl in columns:
                if column not in have:
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self._backfill_queue_order()

    def _backfill_queue_order(self) -> None:
        """Once per QUEUE_ORDER_VERSION: derive posted_iso and in_us for rows
        that predate them, and clear the negative priorities the old
        discovery-order scheme gave every queued row (they would now read as
        "sent to the back" and freeze the queue in its old order)."""
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='queue_order_version'").fetchone()
        if row and row["value"] == str(QUEUE_ORDER_VERSION):
            return
        rows = self.conn.execute(
            "SELECT id, posted_at, location FROM listings").fetchall()
        self.conn.executemany(
            "UPDATE listings SET posted_iso=?, in_us=? WHERE id=?",
            [(filters.normalize_posted(r["posted_at"]),
              int(filters.is_us_location(r["location"])), r["id"]) for r in rows])
        self.conn.execute(
            "UPDATE listings SET priority=0 WHERE status='queued' AND priority<0")
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('queue_order_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(QUEUE_ORDER_VERSION),))

    def close(self):
        self.conn.close()

    # ---------- listings ----------

    def upsert_listing(self, listing: dict, status: str, reason: str = None) -> bool:
        """Insert a listing if unseen. Returns True when newly inserted."""
        url_norm = normalize_url(listing.get("url", ""))
        cur = self.conn.execute("SELECT 1 FROM listings WHERE id=?", (listing["id"],))
        if cur.fetchone():
            return False
        if url_norm:
            cur = self.conn.execute(
                "SELECT 1 FROM listings WHERE url_norm=?", (url_norm,))
            if cur.fetchone():
                return False  # same posting seen via another source
        # Priority 0: a new arrival takes its place by queue_order, behind
        # anything you put ahead and in front of anything you sent back.
        self.conn.execute(
            """INSERT INTO listings
               (id, source, company, title, url, url_norm, season, location,
                sponsorship, posted_at, discovered_at, status, status_reason,
                job_type, board_url, priority, posted_iso, in_us)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (listing["id"], listing.get("source", ""), listing.get("company", ""),
             listing.get("title", ""), listing.get("url", ""), url_norm,
             listing.get("season", ""), listing.get("location", ""),
             listing.get("sponsorship", ""), listing.get("posted_at", ""),
             time.time(), status, reason, listing.get("job_type", ""),
             listing.get("board_url", ""),
             filters.normalize_posted(listing.get("posted_at", "")),
             int(filters.is_us_location(listing.get("location", "")))))
        self.conn.commit()
        return True

    def set_status(self, listing_id: str, status: str, reason: str = None,
                   notes: str = None, cost_usd: float = None):
        applied_at = time.time() if status == "applied" else None
        self.conn.execute(
            """UPDATE listings SET status=?,
               status_reason=COALESCE(?, status_reason),
               notes=COALESCE(?, notes),
               applied_at=COALESCE(?, applied_at),
               cost_usd=COALESCE(cost_usd, 0) + COALESCE(?, 0) WHERE id=?""",
            (status, reason, notes, applied_at, cost_usd, listing_id))
        self.conn.commit()

    def toggle_skip(self, listing_id: str) -> str | None:
        """queued <-> skipped, so an accidental skip is one press to undo.

        Returns the new status, or None if the listing is gone or already
        applied — a submitted application can't be un-submitted, and saying
        otherwise in the queue view would misreport what happened.
        """
        row = self.conn.execute(
            "SELECT status FROM listings WHERE id=?", (listing_id,)).fetchone()
        if row is None or row["status"] == "applied":
            return None
        new = "queued" if row["status"] == "skipped" else "skipped"
        self.set_status(listing_id, new,
                        reason="skipped by operator" if new == "skipped" else "")
        return new

    # Every queue read takes (order, us_first) — see queue_order_sql; pass the
    # AppConfig as `order` to use its settings. The worker and every queue view
    # must pass the same thing, or the GUI shows an order the worker ignores.

    def next_queued(self, order="found", us_first: bool = False) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM listings WHERE status='queued' "
            f"ORDER BY {queue_order_sql(order, us_first)} LIMIT 1").fetchone()
        return dict(row) if row else None

    def queued_in_order(self, limit: int = 0, order="found",
                        us_first: bool = False) -> list[dict]:
        """The queue exactly as the worker will work it. What the GUI shows."""
        sql = ("SELECT * FROM listings WHERE status='queued' "
               f"ORDER BY {queue_order_sql(order, us_first)}")
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in self.conn.execute(sql)]

    def requeue_stale_applying(self) -> int:
        """Put back listings left mid-flight by a crash or a hard stop.

        `applying` is only ever a transient state held by the worker. If the
        process goes away while one is set, nothing clears it and that posting
        is stranded — never worked again, and invisible in the queue view.
        """
        cur = self.conn.execute(
            "UPDATE listings SET status='queued', status_reason='requeued "
            "after an interrupted run' WHERE status='applying'")
        self.conn.commit()
        return cur.rowcount

    def requeue(self, *statuses: str, reason_like: str = None) -> int:
        """Send listings in these statuses back to the queue.

        For jobs parked by something environmental — the extension not loaded,
        the browser missing — where nothing about the posting was wrong.
        """
        marks = ",".join("?" * len(statuses))
        params = list(statuses)
        sql = f"UPDATE listings SET status='queued' WHERE status IN ({marks})"
        if reason_like:
            sql += " AND status_reason LIKE ?"
            params.append(f"%{reason_like}%")
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur.rowcount

    def remove_listings(self, listing_ids) -> int:
        """Delete listings outright, with their review items.

        Distinct from skipping: a skipped listing stays as a record of a
        decision, while this is for rows you never want to see again — a
        mis-parsed posting, or one added by mistake. Discovery may re-add it
        later, which is the honest behavior: the ledger is what makes a removal
        permanent, not this.
        """
        ids = list(listing_ids)
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        self.conn.execute(
            f"DELETE FROM review_items WHERE listing_id IN ({marks})", ids)
        cur = self.conn.execute(
            f"DELETE FROM listings WHERE id IN ({marks})", ids)
        self.conn.commit()
        return cur.rowcount

    def _placed(self, rows: list, front_through: int = -1,
                back_from: int = None) -> None:
        """Give manually placed rows distinct priorities in their shown order.

        `rows` is the whole queue in order. Rows 0..front_through, plus every
        row already placed ahead (priority > 0), become N..1; rows from
        back_from on, plus every row already sent back (< 0), become -1..-M.
        Rows between keep 0 and stay ordered by queue_order.
        """
        n = len(rows)
        ahead = max((i for i, r in enumerate(rows) if (r["priority"] or 0) > 0),
                    default=-1)
        behind = min((i for i, r in enumerate(rows) if (r["priority"] or 0) < 0),
                     default=n)
        front = max(front_through, ahead)
        back = min(n if back_from is None else back_from, behind)
        updates = [(front + 1 - i, rows[i]["id"]) for i in range(front + 1)]
        updates += [(-(i - back + 1), rows[i]["id"])
                    for i in range(max(back, front + 1), n)]
        self.conn.executemany("UPDATE listings SET priority=? WHERE id=?", updates)
        by_id = {r["id"]: r for r in rows}
        for priority, listing_id in updates:
            by_id[listing_id]["priority"] = priority

    def renumber_queue(self, order="found", us_first: bool = False) -> int:
        """Give every manually placed listing a distinct priority, keeping order.

        Only rows you placed (priority != 0) are touched: the rest keep 0 and
        follow queue_order, so a paste or a "send to back" does not freeze the
        whole queue into today's order. Returns how many rows were renumbered.
        """
        rows = [dict(r) for r in self.conn.execute(
            "SELECT id, priority FROM listings WHERE status='queued' "
            f"ORDER BY {queue_order_sql(order, us_first)}")]
        self._placed(rows)
        self.conn.commit()
        return sum(1 for r in rows if r["priority"])

    def move_in_queue(self, listing_id: str, delta: int, order="found",
                      us_first: bool = False) -> bool:
        """Move one listing up (-1) or down (+1) relative to its neighbour.

        Swapping priorities only moves rows whose priorities differ, so the
        rows involved are pinned first: everything ahead of the pair (moving
        within the front) or behind it (moving within the sent-back tail).
        Returns False at the ends of the queue, so the UI can say nothing
        happened rather than silently appearing to work.
        """
        rows = [dict(r) for r in self.conn.execute(
            "SELECT id, priority FROM listings WHERE status='queued' "
            f"ORDER BY {queue_order_sql(order, us_first)}")]
        index = next((i for i, r in enumerate(rows) if r["id"] == listing_id), None)
        if index is None:
            return False
        target = index + delta
        if not (0 <= target < len(rows)):
            return False
        lo, hi = min(index, target), max(index, target)
        if (rows[index]["priority"] or 0) < 0 or (rows[target]["priority"] or 0) < 0:
            self._placed(rows, back_from=lo)
        else:
            self._placed(rows, front_through=hi)
        a, b = rows[index], rows[target]
        self.conn.execute("UPDATE listings SET priority=? WHERE id=?",
                          (b["priority"], a["id"]))
        self.conn.execute("UPDATE listings SET priority=? WHERE id=?",
                          (a["priority"], b["id"]))
        self.conn.commit()
        return True

    def send_to_front(self, listing_id: str) -> None:
        """Put one listing at the head of the queue."""
        row = self.conn.execute(
            "SELECT MAX(priority) m FROM listings WHERE status='queued'").fetchone()
        self.conn.execute("UPDATE listings SET priority=? WHERE id=?",
                          (max(0, int(row["m"] or 0)) + 1, listing_id))
        self.conn.commit()

    def add_manual_listing(self, url: str, company: str = "", title: str = "",
                           front: bool = True) -> dict | None:
        """Queue a URL the operator pasted in. None if it is already known.

        Given an id derived from the normalized URL so pasting the same link
        twice is a no-op rather than a duplicate, and so it collides with the
        same posting arriving from a real source.
        """
        url = (url or "").strip()
        url_norm = normalize_url(url)
        if not url_norm:
            return None
        existing = self.conn.execute(
            "SELECT * FROM listings WHERE url_norm=?", (url_norm,)).fetchone()
        if existing:
            # Already known: promote it rather than refusing, which is what
            # pasting a link you want done next actually means.
            if front:
                self.send_to_front(existing["id"])
            return dict(existing)
        host = ""
        try:
            host = urlsplit(url).netloc.replace("www.", "")
        except ValueError:
            pass
        listing = {
            "id": manual_listing_id(url_norm),
            "source": "manual", "company": company or host,
            "title": title or "(added by hand)", "url": url,
            "season": "", "location": "", "sponsorship": "", "posted_at": "",
        }
        self.upsert_listing(listing, "queued", "added by hand")
        if front:
            self.send_to_front(listing["id"])
        return dict(self.conn.execute(
            "SELECT * FROM listings WHERE id=?", (listing["id"],)).fetchone())

    def queued_page(self, limit: int, offset: int = 0, order="found",
                    us_first: bool = False) -> list[dict]:
        """One page of the queue, in the order the worker will work it."""
        rows = self.conn.execute(
            "SELECT * FROM listings WHERE status='queued' "
            f"ORDER BY {queue_order_sql(order, us_first)} LIMIT ? OFFSET ?",
            (int(limit), int(offset))).fetchall()
        return [dict(r) for r in rows]

    def page_of_status(self, status: str, limit: int, offset: int = 0,
                       order="found", us_first: bool = False) -> list[dict]:
        if status == "queued":
            return self.queued_page(limit, offset, order, us_first)
        sql = ("SELECT * FROM listings ORDER BY priority DESC, discovered_at DESC "
               "LIMIT ? OFFSET ?") if status == "all" else (
              "SELECT * FROM listings WHERE status=? "
              "ORDER BY priority DESC, discovered_at DESC LIMIT ? OFFSET ?")
        params = (int(limit), int(offset)) if status == "all" else (
            status, int(limit), int(offset))
        return [dict(r) for r in self.conn.execute(sql, params)]

    def count_of_status(self, status: str) -> int:
        if status == "all":
            row = self.conn.execute("SELECT COUNT(*) n FROM listings").fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) n FROM listings WHERE status=?", (status,)).fetchone()
        return int(row["n"])

    def get_listing(self, listing_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM listings WHERE id=?",
                                (listing_id,)).fetchone()
        return dict(row) if row else None

    def set_priority(self, listing_id: str, priority: int) -> None:
        self.conn.execute("UPDATE listings SET priority=? WHERE id=?",
                          (int(priority), listing_id))
        self.conn.commit()

    def bump_priority(self, listing_id: str, delta: int) -> int:
        """Nudge one listing up or down the queue. Returns the new priority."""
        row = self.conn.execute("SELECT priority FROM listings WHERE id=?",
                                (listing_id,)).fetchone()
        if row is None:
            return 0
        new = int(row["priority"] or 0) + int(delta)
        self.conn.execute("UPDATE listings SET priority=? WHERE id=?",
                          (new, listing_id))
        self.conn.commit()
        return new

    def dedupe_listings(self) -> list[dict]:
        """Drop rows that are the same posting reached by a different link.

        upsert_listing already refuses a duplicate at insert time, so this is
        for rows that predate that check or whose normalization changed. The
        survivor of each group is the one furthest along — a posting already
        applied to must not lose its record to a queued copy — and discovery
        order breaks the tie.
        """
        rank = ("CASE status WHEN 'applied' THEN 0 WHEN 'awaiting_approval' "
                "THEN 1 WHEN 'prepared' THEN 1 WHEN 'needs_review' THEN 2 "
                "WHEN 'applying' THEN 3 WHEN 'queued' THEN 4 "
                "WHEN 'skipped' THEN 5 ELSE 6 END")
        groups = self.conn.execute(
            "SELECT url_norm FROM listings WHERE url_norm IS NOT NULL "
            "AND url_norm != '' GROUP BY url_norm HAVING COUNT(*) > 1").fetchall()
        removed = []
        for group in groups:
            rows = self.conn.execute(
                f"SELECT * FROM listings WHERE url_norm=? "
                f"ORDER BY {rank} ASC, discovered_at ASC", (group["url_norm"],)
            ).fetchall()
            for row in rows[1:]:
                removed.append(dict(row))
                self.conn.execute("DELETE FROM listings WHERE id=?", (row["id"],))
                self.conn.execute("DELETE FROM review_items WHERE listing_id=?",
                                  (row["id"],))
        self.conn.commit()
        return removed

    def source_counts(self) -> list[dict]:
        """Per-source totals: where the queue is actually coming from."""
        rows = self.conn.execute(
            "SELECT source, COUNT(*) total, "
            "SUM(status='queued') queued, "
            "SUM(status='applied') applied, "
            "SUM(status='filtered') filtered, "
            "MAX(discovered_at) last_seen "
            "FROM listings GROUP BY source ORDER BY total DESC").fetchall()
        return [dict(r) for r in rows]

    def listings_by_status(self, *statuses: str) -> list[dict]:
        marks = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"SELECT * FROM listings WHERE status IN ({marks}) "
            "ORDER BY discovered_at DESC", statuses).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> dict:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) n FROM listings GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ---------- review items (parked applications) ----------

    def add_review_item(self, listing_id: str, question: str, context: str = "",
                        kind: str = "question") -> None:
        """Record something the agent couldn't handle on its own. Deduped per
        (listing, question) so re-running a parked job doesn't pile up copies."""
        self.conn.execute(
            "INSERT INTO review_items "
            "(listing_id, question_norm, question, context, kind, created_at) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(listing_id, question_norm) DO UPDATE SET "
            "context=excluded.context, kind=excluded.kind",
            (listing_id, normalize_question(question) or question.lower(),
             question, context, kind, time.time()))
        self.conn.commit()

    def review_items(self, listing_id: str, unresolved_only: bool = False) -> list[dict]:
        q = "SELECT * FROM review_items WHERE listing_id=?"
        if unresolved_only:
            q += " AND resolved=0"
        return [dict(r) for r in self.conn.execute(q + " ORDER BY id", (listing_id,))]

    def resolve_review_item(self, item_id: int, answer: str) -> None:
        """Store the operator's answer and, for real questions, remember it for
        future forms — the app being the middleman is what makes reuse possible."""
        row = self.conn.execute(
            "SELECT question, kind FROM review_items WHERE id=?", (item_id,)).fetchone()
        self.conn.execute(
            "UPDATE review_items SET answer=?, resolved=1 WHERE id=?",
            (answer, item_id))
        self.conn.commit()
        if row and row["kind"] == "question" and answer.strip():
            self.qa_save(row["question"], answer)

    def review_item(self, item_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM review_items WHERE id=?",
                                (item_id,)).fetchone()
        return dict(row) if row else None

    def update_review_item(self, item_id: int, **fields) -> None:
        """Set any of kind / context / answer / created_at / auth_state /
        auth_error / provided_at on one item."""
        allowed = {"kind", "context", "answer", "created_at", "auth_state",
                   "auth_error", "provided_at"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE review_items SET {sets} WHERE id=?",
                          (*fields.values(), item_id))
        self.conn.commit()

    def review_items_in_auth_state(self, *states: str) -> list[dict]:
        """Unresolved items whose remote sign-in step is in one of `states`,
        oldest first."""
        marks = ",".join("?" * len(states))
        return [dict(r) for r in self.conn.execute(
            f"SELECT * FROM review_items WHERE resolved=0 "
            f"AND auth_state IN ({marks}) ORDER BY provided_at, id", states)]

    def listings_needing_review(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM listings WHERE status='needs_review' "
            "ORDER BY discovered_at DESC").fetchall()
        return [dict(r) for r in rows]

    def clear_review_items(self, listing_id: str) -> None:
        self.conn.execute("DELETE FROM review_items WHERE listing_id=?", (listing_id,))
        self.conn.commit()

    # ---------- Q&A memory ----------

    def qa_lookup(self, question: str, fuzzy_threshold: float = 0.90) -> str | None:
        norm = normalize_question(question)
        row = self.conn.execute(
            "SELECT answer FROM qa WHERE question_norm=?", (norm,)).fetchone()
        if row:
            return row["answer"]
        best, best_score = None, 0.0
        for r in self.conn.execute("SELECT question_norm, answer FROM qa"):
            score = SequenceMatcher(None, norm, r["question_norm"]).ratio()
            if score > best_score:
                best, best_score = r["answer"], score
        return best if best_score >= fuzzy_threshold else None

    def qa_save(self, question: str, answer: str):
        self.conn.execute(
            "INSERT INTO qa (question_norm, question, answer, updated_at) "
            "VALUES (?,?,?,?) ON CONFLICT(question_norm) DO UPDATE SET "
            "answer=excluded.answer, updated_at=excluded.updated_at",
            (normalize_question(question), question, answer, time.time()))
        self.conn.commit()

    def qa_all(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT question, answer FROM qa ORDER BY updated_at DESC")]

    def qa_delete(self, question: str):
        self.conn.execute("DELETE FROM qa WHERE question_norm=?",
                          (normalize_question(question),))
        self.conn.commit()

    # ---------- credentials ----------

    def get_or_create_credentials(self, site: str, email: str) -> dict:
        site = site.lower().strip()
        row = self.conn.execute(
            "SELECT email, password FROM credentials WHERE site=?", (site,)).fetchone()
        if row:
            return {"site": site, "email": row["email"], "password": row["password"]}
        alphabet = string.ascii_letters + string.digits
        password = (secrets.choice(string.ascii_uppercase)
                    + secrets.choice(string.ascii_lowercase)
                    + secrets.choice(string.digits)
                    + secrets.choice("!@#$%^&*")
                    + "".join(secrets.choice(alphabet) for _ in range(12)))
        self.conn.execute(
            "INSERT INTO credentials (site, email, password, created_at) VALUES (?,?,?,?)",
            (site, email, password, time.time()))
        self.conn.commit()
        return {"site": site, "email": email, "password": password}

    def rotate_credentials(self, site: str, email: str) -> dict:
        """Generate and store a NEW password for a site.

        Needed for password resets: the account already exists with a password
        nobody here knows, so the agent sets a fresh one through the site's own
        reset flow and we record what it set.
        """
        site = site.lower().strip()
        self.conn.execute("DELETE FROM credentials WHERE site=?", (site,))
        self.conn.commit()
        return self.get_or_create_credentials(site, email)

    def all_credentials(self, with_passwords: bool = False) -> list[dict]:
        cols = ("site, email, created_at, login_url, status, updated_at, notes"
                + (", password" if with_passwords else ""))
        return [dict(r) for r in self.conn.execute(
            f"SELECT {cols} FROM credentials ORDER BY site")]

    def get_credentials(self, site: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM credentials WHERE site=?",
                                (site.lower().strip(),)).fetchone()
        return dict(row) if row else None

    def update_credentials(self, site: str, **fields) -> None:
        """Set any of email / password / login_url / status / notes."""
        allowed = {"email", "password", "login_url", "status", "notes"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(
            f"UPDATE credentials SET {sets}, updated_at=? WHERE site=?",
            (*fields.values(), time.time(), site.lower().strip()))
        self.conn.commit()

    def delete_credentials(self, site: str) -> None:
        self.conn.execute("DELETE FROM credentials WHERE site=?",
                          (site.lower().strip(),))
        self.conn.commit()

    # ---------- profile / docs ----------

    def profile_set(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO profile (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()

    def profile_set_many(self, values: dict) -> int:
        """Write a whole profile in one transaction. Returns rows written.

        One commit rather than one per field: saving the profile from the GUI
        is a single action, and it should either land or not.
        """
        items = [(k, v) for k, v in (values or {}).items()]
        if items:
            self.conn.executemany(
                "INSERT INTO profile (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", items)
            self.conn.commit()
        return len(items)

    def profile_delete(self, key: str) -> None:
        self.conn.execute("DELETE FROM profile WHERE key=?", (key,))
        self.conn.commit()

    def profile_all(self) -> dict:
        return {r["key"]: r["value"] for r in
                self.conn.execute("SELECT key, value FROM profile")}

    def add_doc(self, kind: str, label: str, path: str):
        self.conn.execute(
            "INSERT OR REPLACE INTO docs (kind, label, path) VALUES (?,?,?)",
            (kind, label, path))
        self.conn.commit()

    def docs(self) -> list[dict]:
        rows = [dict(r) for r in self.conn.execute(
            "SELECT kind, label, path FROM docs")]
        for row in rows:
            moved = self._relocated_doc(row["path"])
            if moved:
                self.conn.execute("UPDATE docs SET path=? WHERE path=?",
                                  (moved, row["path"]))
                self.conn.commit()
                row["path"] = moved
        return rows

    def _relocated_doc(self, path: str) -> str:
        """Where a document recorded under another folder is now: a data
        folder copied from another Mac (or user account) keeps the old
        absolute path. The copy AJAP made lives in this person's docs/
        folder under the same name. '' when the path is fine or not found."""
        if not path or os.path.exists(path):
            return ""
        folder = os.path.join(self.data_dir or os.path.dirname(
            os.path.abspath(self.db_path)), "docs")
        candidate = os.path.join(folder, os.path.basename(path))
        return candidate if os.path.isfile(candidate) else ""

    def remove_doc(self, path: str):
        self.conn.execute("DELETE FROM docs WHERE path=?", (path,))
        self.conn.commit()

    # ---------- extra context (see knowledge.py) ----------

    _CONTEXT_COLS = ("label", "path", "pages", "words", "text", "warning",
                     "size", "mtime")

    def context_docs(self, with_text: bool = False) -> list[dict]:
        """This person's extra-context documents, oldest first."""
        cols = "id, label, path, pages, words, warning, size, mtime, added_at"
        if with_text:
            cols += ", text"
        return [dict(r) for r in self.conn.execute(
            f"SELECT {cols} FROM context_docs ORDER BY id")]

    def upsert_context_doc(self, **values) -> int:
        """Insert or update (by path) one context document. Returns its id."""
        row = {k: values.get(k) for k in self._CONTEXT_COLS}
        row["text"] = row["text"] or ""
        row["warning"] = row["warning"] or ""
        self.conn.execute(
            "INSERT INTO context_docs (label, path, pages, words, text, "
            "warning, size, mtime, added_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET label=excluded.label, "
            "pages=excluded.pages, words=excluded.words, text=excluded.text, "
            "warning=excluded.warning, size=excluded.size, mtime=excluded.mtime",
            (*[row[k] for k in self._CONTEXT_COLS], time.time()))
        self.conn.commit()
        found = self.conn.execute("SELECT id FROM context_docs WHERE path=?",
                                  (row["path"],)).fetchone()
        return found["id"] if found else 0

    def remove_context_doc(self, path: str) -> bool:
        cur = self.conn.execute("DELETE FROM context_docs WHERE path=?", (path,))
        self.conn.commit()
        return cur.rowcount > 0

    # ---------- ATS boards ----------

    def upsert_board(self, platform: str, token: str, matched: bool = False):
        key = f"{platform}:{token}"
        now = time.time()
        self.conn.execute(
            "INSERT INTO boards (key, platform, token, last_seen_match) VALUES (?,?,?,?) "
            "ON CONFLICT(key) DO NOTHING", (key, platform, token, now if matched else 0))
        if matched:
            self.conn.execute(
                "UPDATE boards SET last_seen_match=? WHERE key=?", (now, key))
        self.conn.commit()

    def boards_to_poll(self, cap: int) -> list[dict]:
        """The boards to poll this cycle, at most `cap` of them.

        Half the slots go to productive boards (ones that have yielded a
        matching listing), the rest round-robin over everything else, both
        least-recently-polled first. Ordering purely by productivity starved
        the tail: the same boards won every cycle and the rest were never
        polled at all. A board that keeps failing (BOARD_MAX_FAILURES in a
        row, e.g. a 404 for a company that left the ATS) is retried only once
        a week.
        """
        cap = max(0, int(cap))
        eligible = ("(failures < ? OR last_polled < ?)",
                    [BOARD_MAX_FAILURES, time.time() - BOARD_RETRY_SECS])
        productive = self.conn.execute(
            f"SELECT platform, token FROM boards WHERE last_seen_match > 0 "
            f"AND {eligible[0]} ORDER BY last_polled ASC LIMIT ?",
            (*eligible[1], cap // 2 if cap > 1 else cap)).fetchall()
        chosen = [dict(r) for r in productive]
        taken = {(b["platform"], b["token"]) for b in chosen}
        rest = self.conn.execute(
            f"SELECT platform, token FROM boards WHERE {eligible[0]} "
            f"ORDER BY last_polled ASC, last_seen_match DESC",
            eligible[1])
        for row in rest:
            if len(chosen) >= cap:
                break
            if (row["platform"], row["token"]) not in taken:
                chosen.append(dict(row))
        return chosen

    def board_counts(self) -> list[dict]:
        """Per-platform board totals plus how recently each was polled."""
        rows = self.conn.execute(
            "SELECT platform, COUNT(*) boards, MAX(last_polled) last_polled, "
            "SUM(last_seen_match > 0) productive "
            "FROM boards GROUP BY platform ORDER BY boards DESC").fetchall()
        return [dict(r) for r in rows]

    def boards(self, limit: int = 0) -> list[dict]:
        """Every board being polled, most productive first."""
        sql = ("SELECT * FROM boards "
               "ORDER BY last_seen_match DESC, last_polled ASC")
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in self.conn.execute(sql)]

    def mark_board_polled(self, platform: str, token: str):
        self.conn.execute("UPDATE boards SET last_polled=? WHERE key=?",
                          (time.time(), f"{platform}:{token}"))
        self.conn.commit()

    # ---------- applications (what was written, and its review) ----------

    def application(self, listing_id: str) -> dict | None:
        """The application record, with `answers` decoded to a list."""
        row = self.conn.execute("SELECT * FROM applications WHERE listing_id=?",
                                (listing_id,)).fetchone()
        if row is None:
            return None
        app = dict(row)
        app["answers"] = json.loads(app["answers"] or "[]")
        return app

    def save_application(self, listing_id: str, **fields) -> dict:
        """Create or update an application record.

        Accepted fields: cover_letter, cover_letter_engine, answers (a list),
        confident (bool), review_state, review_note, emailed_at, approved_at,
        submitted_at.
        """
        allowed = {"cover_letter", "cover_letter_engine", "answers",
                   "confident", "review_state", "review_note", "emailed_at",
                   "approved_at", "submitted_at", "presence"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown application field(s): {sorted(unknown)}")
        if "answers" in fields:
            fields["answers"] = json.dumps(fields["answers"] or [])
        if "confident" in fields:
            fields["confident"] = int(bool(fields["confident"]))
        if fields.get("review_state", "none") not in REVIEW_STATES:
            raise ValueError(f"bad review_state {fields['review_state']!r}")
        self.conn.execute(
            "INSERT INTO applications (listing_id, review_token, updated_at) "
            "VALUES (?,?,?) ON CONFLICT(listing_id) DO NOTHING",
            (listing_id, secrets.token_urlsafe(24), time.time()))
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            self.conn.execute(
                f"UPDATE applications SET {sets}, updated_at=? WHERE listing_id=?",
                (*fields.values(), time.time(), listing_id))
        self.conn.commit()
        return self.application(listing_id)

    def set_answers(self, listing_id: str, answers: list) -> None:
        """Record every field AJAP filled on an application.

        Each answer is a dict:
            label    the question as shown on the form
            value    what was entered (text, the option chosen, a file name)
            source   profile | qa | model | closest | cover_letter | account | user
            flagged  True when a person should check it (model-written, a
                     closest-match pick, a claim box ticked)
            required whether the form marked it required
            field    optional locator the extension understands (index/name)
        """
        self.save_application(listing_id, answers=answers)

    def application_by_token(self, token: str) -> dict | None:
        row = self.conn.execute(
            "SELECT listing_id FROM applications WHERE review_token=?",
            (token,)).fetchone()
        return self.application(row["listing_id"]) if row else None

    def applications_in_state(self, *states: str) -> list[dict]:
        marks = ",".join("?" * len(states))
        rows = self.conn.execute(
            f"SELECT a.listing_id FROM applications a WHERE a.review_state IN "
            f"({marks}) ORDER BY a.updated_at", states).fetchall()
        return [self.application(r["listing_id"]) for r in rows]

    def mark_submitted(self, listing_id: str, note: str = "") -> None:
        """The application was sent: the one place a job becomes `applied`."""
        self.set_status(listing_id, "applied", reason=note or "submitted")
        self.save_application(listing_id, review_state="submitted",
                              submitted_at=time.time())

    def purge_old_recaps(self, days: float) -> int:
        """Delete what was written into applications submitted over `days` ago.

        The answers and cover letter (and its PDF) go; the application row and
        the listing stay, so Applied history is untouched. days <= 0 keeps
        everything. Returns how many applications were cleared.
        """
        if not days or days <= 0:
            return 0
        from . import coverletter    # lazy: it pulls in the model clients

        cutoff = time.time() - float(days) * 86400
        rows = self.conn.execute(
            "SELECT listing_id, answers, cover_letter FROM applications "
            "WHERE submitted_at IS NOT NULL AND submitted_at < ?",
            (cutoff,)).fetchall()
        cleared = 0
        for r in rows:
            folder = coverletter.default_dir(r["listing_id"],
                                             data_dir=self.data_dir or None)
            has_text = (r["answers"] or "[]") != "[]" or bool(r["cover_letter"])
            if not (has_text or os.path.isdir(folder)):
                continue
            self.conn.execute(
                "UPDATE applications SET answers='[]', cover_letter='', "
                "updated_at=? WHERE listing_id=?", (time.time(), r["listing_id"]))
            shutil.rmtree(folder, ignore_errors=True)
            from . import packet    # the review packet holds the same text
            shutil.rmtree(packet.packet_dir(r["listing_id"],
                                            self.data_dir or None),
                          ignore_errors=True)
            cleared += 1
        self.conn.commit()
        return cleared

    # ---------- pace limits ----------

    def log_apply_start(self, listing_id: str) -> None:
        self.conn.execute("INSERT INTO apply_log VALUES (?,?)",
                          (listing_id, time.time()))
        self.conn.commit()

    def applies_since(self, seconds: float) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM apply_log WHERE started_at >= ?",
            (time.time() - seconds,)).fetchone()[0]

    # ---------- history ----------

    def set_outcome(self, listing_id: str, outcome: str) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"bad outcome {outcome!r}")
        self.conn.execute("UPDATE listings SET outcome=? WHERE id=?",
                          (outcome, listing_id))
        self.conn.commit()

    def applied_history(self, search: str = "", limit: int = 500,
                        offset: int = 0, archived: bool = None) -> list[dict]:
        """Submitted applications, newest first. `archived`: None = all (each
        row carries archived_at), False = active only, True = archived only."""
        sql = "SELECT * FROM listings WHERE status='applied'"
        args: list = []
        if archived is True:
            sql += " AND archived_at IS NOT NULL"
        elif archived is False:
            sql += " AND archived_at IS NULL"
        if search:
            sql += " AND (company LIKE ? OR title LIKE ?)"
            args += [f"%{search}%", f"%{search}%"]
        sql += " ORDER BY applied_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        return [dict(r) for r in self.conn.execute(sql, args)]

    # ---------- archive / delete ----------

    def archive_listing(self, listing_id: str) -> str | None:
        """Keep the record, drop it from every active list. An applied one
        stays "applied" (history shows it as archived); anything else becomes
        "archived", remembering what it was. Returns the new status, or None
        when there is no such listing."""
        row = self.get_listing(listing_id)
        if row is None:
            return None
        now = time.time()
        if row["status"] == "applied":
            self.conn.execute("UPDATE listings SET archived_at=? WHERE id=?",
                              (now, listing_id))
            self.conn.commit()
            return "applied"
        if row["status"] != "archived":
            self.conn.execute(
                "UPDATE listings SET archived_at=?, archived_from=?, "
                "status='archived', status_reason='archived by you' "
                "WHERE id=?", (now, row["status"], listing_id))
            if self.application(listing_id):
                self.conn.execute(
                    "UPDATE applications SET presence='' WHERE listing_id=?",
                    (listing_id,))
            self.conn.commit()
        return "archived"

    def unarchive_listing(self, listing_id: str) -> str | None:
        """Back where it was (a parked job back to waiting on you)."""
        row = self.get_listing(listing_id)
        if row is None or not row.get("archived_at"):
            return None
        status = row["status"]
        if status == "archived":
            status = row.get("archived_from") or "skipped"
            if status in ("applying", "prepared"):
                status = "queued"
        self.conn.execute(
            "UPDATE listings SET archived_at=NULL, archived_from=NULL, "
            "status=?, status_reason='unarchived by you' WHERE id=?",
            (status, listing_id))
        self.conn.commit()
        return status

    def archived_listings(self, limit: int = 500) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM listings WHERE archived_at IS NOT NULL "
            "ORDER BY archived_at DESC LIMIT ?", (limit,))]

    def delete_application(self, listing_id: str) -> bool:
        """Remove what AJAP holds for this job (its application record,
        review items and reply codes) and hide the listing: it stays as a
        "deleted" row only so rediscovery never queues the posting again.
        An applied one cannot be deleted (archive it). False when there is
        no such listing or it was applied."""
        row = self.get_listing(listing_id)
        if row is None or row["status"] == "applied":
            return False
        for table in ("applications", "review_items", "msg_items"):
            try:
                self.conn.execute(f"DELETE FROM {table} WHERE listing_id=?",
                                  (listing_id,))
            except sqlite3.OperationalError:
                pass                      # an older database without it
        self.conn.execute(
            "UPDATE listings SET status='deleted', status_reason='deleted by "
            "you', archived_at=NULL, archived_from=NULL WHERE id=?",
            (listing_id,))
        self.conn.commit()
        return True

    # ---------- meta (small app-wide flags) ----------

    def meta_get(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?",
                                (key,)).fetchone()
        return row["value"] if row and row["value"] is not None else default

    def meta_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()

    # ---------- review-page sessions ----------

    def create_web_session(self, ttl_secs: float = 7 * 86400) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.conn.execute("INSERT INTO web_sessions VALUES (?,?,?)",
                          (token, now, now + ttl_secs))
        self.conn.commit()
        return token

    def web_session_valid(self, token: str) -> bool:
        if not token:
            return False
        row = self.conn.execute(
            "SELECT expires_at FROM web_sessions WHERE token=?",
            (token,)).fetchone()
        return bool(row) and row["expires_at"] > time.time()

    def delete_web_session(self, token: str) -> None:
        self.conn.execute("DELETE FROM web_sessions WHERE token=?", (token,))
        self.conn.commit()

    # ================================================================
    # Discovery bookkeeping and queue editing (owned by sources.py and
    # the GUI's queue controls). Kept together so the queue's ordering
    # rules live in one place.
    # ================================================================

    def tail_priority(self) -> int:
        """The lowest priority in the queue, never above 0: one less than
        this sends a listing to the very back."""
        row = self.conn.execute(
            "SELECT MIN(priority) m FROM listings WHERE status='queued'"
        ).fetchone()
        return min(0, int(row["m"] or 0))

    def record_board_result(self, platform: str, token: str, ok: bool) -> int:
        """Mark a board polled; count consecutive failures. Returns the count."""
        key = f"{platform}:{token}"
        self.conn.execute(
            "UPDATE boards SET last_polled=?, "
            "failures = CASE WHEN ? THEN 0 ELSE COALESCE(failures, 0) + 1 END "
            "WHERE key=?", (time.time(), int(bool(ok)), key))
        self.conn.commit()
        row = self.conn.execute("SELECT failures FROM boards WHERE key=?",
                                (key,)).fetchone()
        return int(row["failures"] or 0) if row else 0

    def refresh_url_norms(self) -> int:
        """Recompute stored url_norm values after normalize_url changed.

        Returns how many rows changed. Runs once per URL_NORM_VERSION; follow
        it with dedupe_listings() to fold the duplicates it exposes.
        """
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='url_norm_version'").fetchone()
        if row and row["value"] == str(URL_NORM_VERSION):
            return 0
        changed = []
        for r in self.conn.execute("SELECT id, url, url_norm FROM listings"):
            norm = normalize_url(r["url"] or "")
            if norm != (r["url_norm"] or ""):
                changed.append((norm, r["id"]))
        self.conn.executemany("UPDATE listings SET url_norm=? WHERE id=?", changed)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('url_norm_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(URL_NORM_VERSION),))
        self.conn.commit()
        return len(changed)

    def replace_listing(self, old_id: str, url: str, company: str = "",
                        title: str = "") -> dict | None:
        """Swap a queued listing for a different link, keeping its place.

        For a posting found on a board that cannot be filled (a LinkedIn page)
        once you have its real application link. The old row is marked
        skipped rather than deleted, so discovery does not bring it back.
        Returns the listing now in the old one's place, or None when the old
        listing is unknown, the URL is empty, or the new link was already
        applied to.
        """
        old = self.get_listing(old_id)
        url = (url or "").strip()
        url_norm = normalize_url(url)
        if old is None or not url_norm:
            return None
        # The new row takes the old one's place by inheriting what the queue
        # sorts on: its priority and discovery time (posted date, location
        # and job type are copied below for a new row).
        priority = old["priority"] if old["status"] == "queued" else 0
        if url_norm == old["url_norm"]:
            self.conn.execute(
                "UPDATE listings SET url=?, company=?, title=? WHERE id=?",
                (url, company or old["company"], title or old["title"], old_id))
            self.conn.commit()
            return self.get_listing(old_id)
        existing = self.conn.execute(
            "SELECT * FROM listings WHERE url_norm=?", (url_norm,)).fetchone()
        if existing is not None:
            if existing["status"] == "applied":
                return None
            new_id = existing["id"]
        else:
            new_id = manual_listing_id(url_norm)
            self.upsert_listing({
                "id": new_id, "source": "manual", "url": url,
                "company": company or old["company"],
                "title": title or old["title"],
                "season": old["season"], "location": old["location"],
                "sponsorship": old["sponsorship"], "posted_at": old["posted_at"],
                "job_type": old["job_type"], "board_url": old["board_url"],
            }, "queued", f"replaces {old_id}")
        self.conn.execute(
            "UPDATE listings SET status='queued', priority=?, discovered_at=? "
            "WHERE id=?", (priority, old["discovered_at"], new_id))
        self.conn.execute(
            "UPDATE listings SET status='skipped', status_reason=? WHERE id=?",
            (f"replaced by {new_id}", old_id))
        self.conn.commit()
        return self.get_listing(new_id)

    def find_listing(self, listing_id: str, url_norm: str = "") -> dict | None:
        """A listing by id, else the one holding the same posting (url_norm):
        the same job can reach two people's databases under different ids."""
        row = self.get_listing(listing_id)
        if row is None and url_norm:
            found = self.conn.execute(
                "SELECT * FROM listings WHERE url_norm=? ORDER BY rowid LIMIT 1",
                (url_norm,)).fetchone()
            row = dict(found) if found else None
        return row

    def set_job_type(self, listing_id: str, job_type: str) -> None:
        self.conn.execute("UPDATE listings SET job_type=? WHERE id=?",
                          (job_type, listing_id))
        self.conn.commit()

    @staticmethod
    def _queue_where(search: str, job_type: str) -> tuple[str, list]:
        sql, args = "status='queued'", []
        if search:
            sql += " AND (company LIKE ? OR title LIKE ? OR location LIKE ?)"
            args += [f"%{search}%"] * 3
        if job_type:
            sql += " AND job_type=?"
            args.append(job_type)
        return sql, args

    def queue_page(self, search: str = "", job_type: str = "", limit: int = 100,
                   offset: int = 0, order="found",
                   us_first: bool = False) -> list[dict]:
        """One page of the queue, filtered, in the order it will be worked."""
        where, args = self._queue_where(search, job_type)
        rows = self.conn.execute(
            f"SELECT * FROM listings WHERE {where} "
            f"ORDER BY {queue_order_sql(order, us_first)} LIMIT ? OFFSET ?",
            (*args, int(limit), int(offset)))
        return [dict(r) for r in rows]

    def count_queued(self, search: str = "", job_type: str = "") -> int:
        where, args = self._queue_where(search, job_type)
        return int(self.conn.execute(
            f"SELECT COUNT(*) FROM listings WHERE {where}", args).fetchone()[0])

    def listings_brief(self, exclude_source: str = "") -> list[dict]:
        """(id, source, company, title, url, status) of every listing, for
        matching a posting seen elsewhere against what is already known."""
        sql = "SELECT id, source, company, title, url, status FROM listings"
        args: list = []
        if exclude_source:
            sql += " WHERE source != ?"
            args.append(exclude_source)
        return [dict(r) for r in self.conn.execute(sql, args)]
