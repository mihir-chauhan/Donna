"""The order the queue is worked in, and the recap retention purge.

One ordering serves the worker and every queue view (Store.queue_order_sql):
manual priority, then — with us_first — US postings, then the chosen
queue_order. These pin each piece, plus the one-time backfill that gives rows
from an older database the columns the ordering sorts on.
"""
import os
import sqlite3
import time

from ajap import coverletter
from ajap.config import AppConfig
from ajap.db import Store


def _add(store, lid, posted="", location="", job_type="internship", **kw):
    listing = {"id": lid, "source": "simplify", "company": f"Co{lid}",
               "title": f"Job {lid}", "url": f"https://x.com/{lid}",
               "posted_at": posted, "location": location, "job_type": job_type}
    listing.update(kw)
    store.upsert_listing(listing, "queued")


def _ids(rows):
    return [r["id"] for r in rows]


# ------------------------------------------------------------------ orders

def test_found_is_the_backward_compatible_default(store):
    _add(store, "old", posted="2026-01-01")
    _add(store, "new", posted="2026-09-01")
    assert _ids(store.queued_in_order()) == ["old", "new"]


def test_newest_sorts_by_posted_date_across_formats(store):
    _add(store, "epoch", posted="1788000000")              # 2026-08-29
    _add(store, "ms", posted="1780000000000")              # 2026-05-28
    _add(store, "iso", posted="2026-09-10T12:00:00-04:00")
    _add(store, "date", posted="2026-07-01")
    assert _ids(store.queued_in_order(order="newest")) == \
        ["iso", "epoch", "date", "ms"]


def test_newest_puts_undated_after_dated_newest_found_first(store):
    _add(store, "undated1")
    _add(store, "dated", posted="2020-01-01")
    _add(store, "undated2")
    assert _ids(store.queued_in_order(order="newest")) == \
        ["dated", "undated2", "undated1"]


def test_job_type_order_groups_then_newest(store):
    _add(store, "i-old", posted="2026-01-01", job_type="internship")
    _add(store, "other", posted="2026-09-01", job_type="")
    _add(store, "coop", posted="2026-09-01", job_type="coop")
    _add(store, "ng", posted="2026-02-01", job_type="new_grad")
    _add(store, "i-new", posted="2026-08-01", job_type="internship")
    assert _ids(store.queued_in_order(order="job_type")) == \
        ["ng", "i-new", "i-old", "coop", "other"]


def test_us_first_demotes_only_clearly_foreign_postings(store):
    _add(store, "london", posted="2026-09-20", location="London, UK")
    _add(store, "blank", posted="2026-09-01")
    _add(store, "austin", posted="2026-08-01", location="Austin, TX")
    assert _ids(store.queued_in_order(order="newest")) == \
        ["london", "blank", "austin"]
    assert _ids(store.queued_in_order(order="newest", us_first=True)) == \
        ["blank", "austin", "london"]


def test_manual_priority_beats_order_and_us_first(store):
    _add(store, "a", posted="2026-09-01")
    _add(store, "toronto", posted="2020-01-01", location="Toronto, ON, Canada")
    store.send_to_front("toronto")
    assert store.next_queued("newest", True)["id"] == "toronto"


def test_a_config_can_be_passed_as_the_order(store):
    _add(store, "old", posted="2026-01-01")
    _add(store, "new", posted="2026-09-01")
    cfg = AppConfig(queue_order="newest", us_first=True)
    assert store.next_queued(cfg)["id"] == "new"
    assert _ids(store.queued_page(10, 0, cfg)) == ["new", "old"]
    assert _ids(store.queue_page(order=cfg)) == ["new", "old"]
    assert _ids(store.page_of_status("queued", 10, 0, cfg)) == ["new", "old"]


def test_paging_is_stable_under_ties(store):
    for i in range(12):
        _add(store, f"j{i:02d}", posted="2026-09-01")
    seen = []
    for page in range(3):
        seen += _ids(store.queued_page(5, page * 5, "newest"))
    assert sorted(seen) == sorted(set(seen)) and len(seen) == 12


# ------------------------------------------------------------ manual moves

def test_moving_in_newest_order_pins_only_the_rows_ahead(store):
    _add(store, "a", posted="2026-09-03")
    _add(store, "b", posted="2026-09-02")
    _add(store, "c", posted="2026-09-01")
    assert store.move_in_queue("b", -1, order="newest") is True
    assert _ids(store.queued_in_order(order="newest")) == ["b", "a", "c"]
    # c was never placed: a fresher posting still slots in by date after the
    # pinned pair.
    _add(store, "fresh", posted="2026-09-30")
    assert _ids(store.queued_in_order(order="newest")) == ["b", "a", "fresh", "c"]
    assert store.get_listing("c")["priority"] == 0


def test_moving_within_the_sent_back_tail(store):
    _add(store, "a")
    _add(store, "x")
    _add(store, "y")
    store.set_priority("x", -1)
    store.set_priority("y", -1)
    assert store.move_in_queue("y", -1) is True
    assert _ids(store.queued_in_order()) == ["a", "y", "x"]
    assert store.get_listing("a")["priority"] == 0


def test_send_to_front_beats_old_negative_priorities(store):
    _add(store, "a")
    _add(store, "b")
    store.set_priority("a", -3)
    store.set_priority("b", -2)
    store.send_to_front("a")
    assert store.get_listing("a")["priority"] == 1
    assert store.next_queued()["id"] == "a"


def test_replace_keeps_the_place_in_newest_order(store):
    _add(store, "a", posted="2026-09-03")
    _add(store, "b", posted="2026-09-02")
    _add(store, "c", posted="2026-09-01")
    new = store.replace_listing("b", "https://jobs.lever.co/acme/9")
    assert _ids(store.queued_in_order(order="newest")) == ["a", new["id"], "c"]


# ---------------------------------------------------------------- backfill

def test_opening_an_old_database_backfills_order_columns(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE listings (id TEXT PRIMARY KEY, source TEXT NOT NULL, "
        "company TEXT, title TEXT, url TEXT, url_norm TEXT, season TEXT, "
        "location TEXT, sponsorship TEXT, posted_at TEXT, discovered_at REAL, "
        "status TEXT NOT NULL DEFAULT 'queued', status_reason TEXT, "
        "applied_at REAL, notes TEXT, priority INTEGER DEFAULT 0)")
    conn.executemany(
        "INSERT INTO listings (id, source, location, posted_at, status, "
        "priority, discovered_at) VALUES (?,?,?,?,?,?,?)",
        [("uk", "s", "London, UK", "1788000000", "queued", -1, 1.0),
         ("us", "s", "NYC", "2026-09-10T00:00:00Z", "queued", -2, 2.0),
         ("top", "s", "", "", "queued", 4, 3.0),
         ("done", "s", "Toronto", "", "applied", -9, 4.0)])
    conn.commit()
    conn.close()

    store = Store(db_path=path)
    rows = {r["id"]: r for r in (store.get_listing(i)
                                 for i in ("uk", "us", "top", "done"))}
    assert rows["uk"]["in_us"] == 0 and rows["us"]["in_us"] == 1
    assert rows["uk"]["posted_iso"] == "2026-08-29T10:40:00"
    assert rows["us"]["posted_iso"] == "2026-09-10T00:00:00"
    assert rows["top"]["posted_iso"] == ""
    # Old discovery-order negatives are cleared; your front placement stays.
    assert rows["uk"]["priority"] == rows["us"]["priority"] == 0
    assert rows["top"]["priority"] == 4
    assert rows["done"]["priority"] == -9
    assert _ids(store.queued_in_order(order="newest", us_first=True)) == \
        ["top", "us", "uk"]
    store.close()

    # Runs once: a later "send to back" survives reopening.
    store = Store(db_path=path)
    store.set_priority("us", -1)
    store.close()
    assert Store(db_path=path).get_listing("us")["priority"] == -1


# --------------------------------------------------------------- retention

def _submitted(store, lid, days_ago, letter=True):
    _add(store, lid)
    store.save_application(lid, answers=[{"label": "GPA", "value": "3.9"}],
                           cover_letter="Dear team" if letter else "")
    store.mark_submitted(lid)
    store.save_application(lid, submitted_at=time.time() - days_ago * 86400)
    folder = coverletter.default_dir(lid)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "letter.pdf"), "wb") as fh:
        fh.write(b"%PDF")
    return folder


def test_purge_clears_old_recaps_and_keeps_the_record(store):
    old_dir = _submitted(store, "old", days_ago=10)
    new_dir = _submitted(store, "new", days_ago=2)
    _add(store, "pending")
    store.save_application("pending", answers=[{"label": "x", "value": "y"}])

    assert store.purge_old_recaps(7) == 1
    old = store.application("old")
    assert old["answers"] == [] and old["cover_letter"] == ""
    assert old["review_state"] == "submitted" and old["submitted_at"]
    assert store.get_listing("old")["status"] == "applied"
    assert not os.path.exists(old_dir)
    assert coverletter.file_path("old") is None

    assert store.application("new")["answers"]
    assert os.path.exists(new_dir)
    assert store.application("pending")["answers"]

    assert store.purge_old_recaps(7) == 0          # nothing left to clear


def test_purge_with_zero_days_keeps_everything(store):
    folder = _submitted(store, "old", days_ago=100)
    assert store.purge_old_recaps(0) == 0
    assert store.application("old")["cover_letter"] == "Dear team"
    assert os.path.exists(folder)
