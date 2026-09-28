"""Queue edits you make, applied to everyone's queue.

With several people on one Mac there is one queue to look at but one database
per person — each keeps their own status for every job (queued for one,
applied or filtered for the other). An edit made in the queue is about the
job, not about a person, so it lands in every person's database: a link you
add is queued for everyone (under the same listing id), a job you remove is
skipped for everyone it is still queued for, and a reorder puts it in the same
place for everyone.

The same posting can sit under different ids in two databases (discovery saw
it from different sources before one of them existed), so every edit finds
its row by id and then by normalized URL.

Every function takes the household (people.Household); with a single person
it is exactly the Store method it wraps.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
from urllib.parse import urlsplit

from .db import manual_listing_id, normalize_url

REMOVED_REASON = "removed by you"
ADDED_REASON = "added by you"


class _Stores:
    """Every person's database, open for one edit: (person id, store) pairs,
    person 1 first."""

    def __init__(self, household):
        self.household = household
        self._stack = ExitStack()
        self.pairs: list = []

    def __enter__(self):
        for person in self.household.people:
            store = self._stack.enter_context(closing(person.store()))
            self.pairs.append((person.id, store))
        return self

    def __exit__(self, *exc):
        self._stack.close()

    @property
    def stores(self) -> list:
        return [store for _pid, store in self.pairs]

    def url_norm_of(self, listing_id: str) -> str:
        """The posting a listing id stands for, from whoever knows it."""
        for store in self.stores:
            row = store.get_listing(listing_id)
            if row is not None:
                return row.get("url_norm") or normalize_url(row.get("url", ""))
        return ""

    def rows(self, listing_id: str) -> list:
        """(store, row or None) for everyone: the row holding this job."""
        norm = self.url_norm_of(listing_id)
        return [(store, store.find_listing(listing_id, norm))
                for store in self.stores]


def _order(household, cfg):
    """The queue order edits keep to: the given config, else the shared one."""
    return cfg if cfg is not None else household.shared_config()


def _template(stores: _Stores, url: str, company: str = "",
              title: str = "") -> dict | None:
    """The listing a pasted link becomes: the row someone already holds for
    that posting (so its id is kept everywhere), else a new hand-added one
    whose id comes from the URL. None for a link that is not a URL."""
    url = (url or "").strip()
    try:
        host = urlsplit(url).netloc.replace("www.", "")
    except ValueError:
        host = ""
    if not host:
        return None
    norm = normalize_url(url)
    for store in stores.stores:
        row = store.find_listing("", norm)
        if row is not None:
            return row
    return {"id": manual_listing_id(norm), "source": "manual",
            "company": company or host, "title": title or "(added by hand)",
            "url": url, "url_norm": norm, "season": "", "location": "",
            "sponsorship": "", "posted_at": "", "job_type": "", "board_url": ""}


def _ensure(store, template: dict, status: str, reason: str) -> dict:
    """This store's row for the template's posting, inserted when missing."""
    row = store.find_listing(template["id"], template["url_norm"])
    if row is None:
        store.upsert_listing(template, status, reason)
        row = store.get_listing(template["id"])
    return row


# ------------------------------------------------------------------- edits


def add_links(household, urls, cfg=None) -> int:
    """Put pasted links at the front of everyone's queue, in the order given.

    A link someone already knows keeps its id and is promoted (re-queued if
    it had been skipped or filtered); a posting a person already applied to
    is left alone for them. Returns how many links are now queued for at
    least one person; links that are not URLs are ignored.
    """
    order = _order(household, cfg)
    queued = 0
    with _Stores(household) as stores:
        for url in reversed(list(urls or [])):   # each goes to the head
            template = _template(stores, url)
            if template is None:
                continue
            anyone = False
            for store in stores.stores:
                row = _ensure(store, template, "queued", "added by hand")
                if row["status"] == "applied":
                    continue
                if row["status"] != "queued":
                    store.set_status(row["id"], "queued", reason=ADDED_REASON)
                store.send_to_front(row["id"])
                anyone = True
            queued += anyone
        for store in stores.stores:
            store.renumber_queue(order)
    return queued


def remove(household, listing_ids) -> int:
    """Take jobs out of everyone's queue: skipped, with the reason, so the
    next search does not bring them back. Only rows still queued are touched
    — a job someone is applying to or has applied to keeps its status for
    them. Returns how many rows changed."""
    changed = 0
    with _Stores(household) as stores:
        for listing_id in listing_ids or []:
            for store, row in stores.rows(listing_id):
                if row is not None and row["status"] == "queued":
                    store.set_status(row["id"], "skipped", reason=REMOVED_REASON)
                    changed += 1
    return changed


def replace(household, old_id: str, url: str, company: str = "",
            title: str = "") -> dict | None:
    """Swap a queued job for a different link in everyone's queue, keeping
    its place (Store.replace_listing). Returns person 1's new row, or None
    when the link is not valid or was already applied to (by person 1)."""
    result = None
    with _Stores(household) as stores:
        rows = stores.rows(old_id)
        template = _template(stores, url, company, title)
        if template is None:
            return None
        known = any(store.find_listing("", template["url_norm"])
                    for store in stores.stores)
        for index, (store, old) in enumerate(rows):
            if old is None:
                # This person never had the old job: just queue the new link.
                row = _ensure(store, template, "queued", f"replaces {old_id}")
                new = row if row["status"] != "applied" else None
            else:
                if known:
                    # Someone holds the new posting already: make sure this
                    # person's row carries the same id before swapping.
                    _ensure(store, template, "queued", f"replaces {old['id']}")
                new = store.replace_listing(old["id"], url, company=company,
                                            title=title)
            if index == 0:
                result = new
    return result


def send_to_front(household, listing_id: str) -> None:
    """Put one job at the head of everyone's queue."""
    with _Stores(household) as stores:
        for store, row in stores.rows(listing_id):
            if row is not None:
                store.send_to_front(row["id"])


def send_to_back(household, listing_ids, cfg=None) -> None:
    """Put jobs at the very end of everyone's queue, in the order given."""
    order = _order(household, cfg)
    ids = list(listing_ids or [])
    with _Stores(household) as stores:
        per_store = {id(s): [] for s in stores.stores}
        for listing_id in ids:
            for store, row in stores.rows(listing_id):
                if row is not None:
                    per_store[id(store)].append(row["id"])
        for store in stores.stores:
            store.renumber_queue(order)
            tail = store.tail_priority()
            for i, row_id in enumerate(per_store[id(store)]):
                store.set_priority(row_id, tail - 1 - i)


def set_priority(household, listing_id: str, priority: int) -> None:
    """Give one job the same priority in everyone's queue."""
    with _Stores(household) as stores:
        for store, row in stores.rows(listing_id):
            if row is not None:
                store.set_priority(row["id"], int(priority))


def move(household, listing_id: str, delta: int, cfg=None) -> bool:
    """Move a job one place up (-1) or down (+1) — decided in the queue of
    the first person it is queued for, and every manually placed priority
    copied from there to everyone else, so the queues stay in one order.
    False at either end of the queue."""
    order = _order(household, cfg)
    with _Stores(household) as stores:
        rows = stores.rows(listing_id)
        lead = next(((s, r) for s, r in rows
                     if r is not None and r["status"] == "queued"), None)
        if lead is None:
            return False
        lead_store, lead_row = lead
        if not lead_store.move_in_queue(lead_row["id"], delta, order=order):
            return False
        placed = [dict(r) for r in lead_store.conn.execute(
            "SELECT id, url_norm, priority FROM listings WHERE status='queued'")]
        for store in stores.stores:
            if store is lead_store:
                continue
            for row in placed:
                mine = store.find_listing(row["id"], row["url_norm"] or "")
                if mine is not None and mine["status"] == "queued" \
                        and (mine["priority"] or 0) != (row["priority"] or 0):
                    store.set_priority(mine["id"], row["priority"] or 0)
    return True


def dedupe(household) -> int:
    """Fold duplicate postings in everyone's database (Store.dedupe_listings).
    Returns how many rows were removed, all people together."""
    removed = 0
    with _Stores(household) as stores:
        for store in stores.stores:
            removed += len(store.dedupe_listings())
    return removed
