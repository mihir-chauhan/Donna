"""A durable record, in `asset/`, of every posting already dealt with.

The SQLite queue already refuses to insert a posting it has seen, so why a
second file? Because the queue is disposable and this is not. `data/` is
gitignored working state — delete it, move machines, or start a fresh database
and every "already applied" fact goes with it, and AJAP happily applies to the
same job at the same company twice. The ledger lives beside your resume, is
plain JSON you can read and edit, and survives all of that.

Keyed by normalized URL, so the same posting reached through Simplify, zshah and
a direct Greenhouse poll is one entry — the same normalization the queue's
cross-source dedupe uses, imported rather than reimplemented so the two can
never drift apart. Entries are re-keyed from their raw URL on every read, so an
improvement to normalize_url applies to entries written before it.

Written atomically (temp file, then replace). A half-written ledger truncated by
a crash would be worse than no ledger at all: it reads as "never applied" and
the protection silently disappears.
"""
from __future__ import annotations


import json
import logging
import os
import threading
import time

from .db import normalize_url

log = logging.getLogger("ajap.ledger")

ASSET_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "asset")

_lock = threading.Lock()


def default_path() -> str:
    """Where the ledger lives, honoring AJAP_ASSET_DIR.

    Resolved per call rather than at import so a test run can redirect it. This
    file is the one piece of durable state outside `data/`, which means a test
    that forgets to override it writes a real posting into the operator's real
    ledger — and that posting is then never applied to again.
    """
    return os.path.join(os.environ.get("AJAP_ASSET_DIR") or ASSET_DIR,
                        "applied.json")


class Ledger:
    """The applied-jobs file. Cheap to construct; reads on demand."""

    def __init__(self, path: str = None):
        self.path = path or default_path()

    # -------------------------------------------------------------- reading

    def load(self) -> dict:
        """{url_norm: entry}. A missing or corrupt file reads as empty."""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (ValueError, OSError) as e:
            # Never let a bad ledger stop the run; it degrades to no protection,
            # which is where we were before the file existed.
            log.warning("could not read %s (%s) — treating as empty",
                        self.path, e)
            return {}
        entries = data.get("applied") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            return {}
        out = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            # Re-key by today's normalization: an entry written before
            # normalize_url learned a new equivalence must still match.
            key = normalize_url(entry.get("url", "")) or entry.get("url_norm")
            if key:
                out[key] = dict(entry, url_norm=key)
        return out

    def has(self, url: str) -> bool:
        return normalize_url(url or "") in self.load()

    def urls(self) -> set:
        return set(self.load())

    def entries(self) -> list:
        return sorted(self.load().values(),
                      key=lambda e: e.get("at") or 0, reverse=True)

    # -------------------------------------------------------------- writing

    def record(self, listing: dict, submitted: bool = True,
               note: str = "") -> bool:
        """Add or update one posting. Returns whether the file changed.

        `submitted=False` still writes an entry — a job you looked at and chose
        to skip is one you do not want offered again either — but the flag is
        kept so the two are distinguishable later.
        """
        url = listing.get("url") or ""
        url_norm = normalize_url(url)
        if not url_norm:
            return False
        with _lock:
            entries = self.load()
            existing = entries.get(url_norm, {})
            entries[url_norm] = {
                "url_norm": url_norm,
                "url": url or existing.get("url", ""),
                "company": listing.get("company") or existing.get("company", ""),
                "title": listing.get("title") or existing.get("title", ""),
                "source": listing.get("source") or existing.get("source", ""),
                "listing_id": listing.get("id") or existing.get("listing_id", ""),
                "submitted": bool(submitted),
                "note": note or existing.get("note", ""),
                # First-seen time is the interesting one; don't overwrite it.
                "at": existing.get("at") or time.time(),
                "updated_at": time.time(),
            }
            self._write(entries)
        return True

    def _write(self, entries: dict):
        payload = {
            "_comment": "Postings AJAP has already worked. Keyed by normalized "
                        "URL; anything listed here is never queued again.",
            "updated_at": time.time(),
            "count": len(entries),
            "applied": sorted(entries.values(),
                              key=lambda e: e.get("at") or 0),
        }
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)     # atomic; readers never see a partial
        except OSError as e:
            log.warning("could not write %s: %s", self.path, e)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ------------------------------------------------------------ backfill

    def import_from_store(self, store) -> int:
        """Seed the ledger from applications already recorded in the database.

        For adopting the ledger on a database that predates it — without this
        the first run would re-offer everything already applied to.
        """
        rows = store.conn.execute(
            "SELECT * FROM listings WHERE status IN ('applied','prepared')"
        ).fetchall()
        added = 0
        for row in rows:
            listing = dict(row)
            if not self.has(listing.get("url", "")):
                self.record(listing, submitted=(listing["status"] == "applied"),
                            note=f"imported from the queue ({listing['status']})")
                added += 1
        return added
