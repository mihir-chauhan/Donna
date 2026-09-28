"""Editing the queue: reorder, remove, paginate, add by hand.

The subtle one is reordering. Every discovered listing starts at priority 0, so
"swap priority with your neighbour" writes 0 over 0 and nothing moves — the
button appears broken in exactly the case it is used most. The rows involved
are pinned first (move_in_queue) — and only those, so the rest keep following
queue_order.
"""
from ajap import browser


def _listing(lid, url=None, **kw):
    base = {"id": lid, "company": f"Co{lid}", "title": f"Job {lid}",
            "url": url or f"https://x.com/{lid}", "source": "simplify"}
    base.update(kw)
    return base


def _queue(store, *ids):
    for lid in ids:
        store.upsert_listing(_listing(lid), "queued")


def _order(store):
    return [r["id"] for r in store.queued_in_order()]


# ----------------------------------------------------------------- reordering

def test_move_up_works_on_a_fresh_queue(store):
    """The regression: everything starts at priority 0."""
    _queue(store, "a", "b", "c")
    assert _order(store) == ["a", "b", "c"]
    assert store.move_in_queue("c", -1) is True
    assert _order(store) == ["a", "c", "b"]


def test_move_down(store):
    _queue(store, "a", "b", "c")
    assert store.move_in_queue("a", 1) is True
    assert _order(store) == ["b", "a", "c"]


def test_moving_past_the_ends_reports_that_it_did_nothing(store):
    _queue(store, "a", "b")
    assert store.move_in_queue("a", -1) is False
    assert store.move_in_queue("b", 1) is False
    assert _order(store) == ["a", "b"]


def test_moving_an_unknown_listing_is_harmless(store):
    _queue(store, "a")
    assert store.move_in_queue("nope", -1) is False


def test_repeated_moves_walk_a_row_to_the_top(store):
    _queue(store, "a", "b", "c", "d")
    for _ in range(3):
        store.move_in_queue("d", -1)
    assert _order(store) == ["d", "a", "b", "c"]


def test_renumbering_preserves_order_and_leaves_unplaced_rows_alone(store):
    _queue(store, "a", "b", "c", "d")
    store.set_priority("b", 5)
    store.set_priority("c", 5)          # tied: renumbering must split them
    store.set_priority("d", -1)
    before = _order(store)
    assert store.renumber_queue() == 3
    assert _order(store) == before
    priorities = {r["id"]: r["priority"] for r in store.queued_in_order()}
    assert priorities["b"] > priorities["c"] > 0
    assert priorities["a"] == 0 and priorities["d"] < 0


def test_send_to_front(store):
    _queue(store, "a", "b", "c")
    store.send_to_front("c")
    assert _order(store)[0] == "c"
    assert store.next_queued()["id"] == "c"


# -------------------------------------------------------------------- removal

def test_remove_takes_review_items_with_it(store):
    _queue(store, "a", "b")
    store.add_review_item("a", "What is your GPA?")
    assert store.remove_listings(["a"]) == 1
    assert _order(store) == ["b"]
    assert store.review_items("a") == []


def test_removing_nothing_is_not_an_error(store):
    assert store.remove_listings([]) == 0


def test_remove_several_at_once(store):
    _queue(store, "a", "b", "c")
    assert store.remove_listings(["a", "c"]) == 2
    assert _order(store) == ["b"]


# ----------------------------------------------------------------- pagination

def test_pages_partition_the_queue_without_gaps_or_repeats(store):
    _queue(store, *[f"j{i:02d}" for i in range(12)])
    seen = []
    for page in range(3):
        seen += [r["id"] for r in store.queued_page(5, page * 5)]
    assert seen == _order(store)
    assert len(seen) == len(set(seen)) == 12


def test_a_page_past_the_end_is_empty_not_an_error(store):
    _queue(store, "a")
    assert store.queued_page(25, 100) == []


def test_counts_drive_the_page_count(store):
    _queue(store, "a", "b", "c")
    store.upsert_listing(_listing("d"), "applied")
    assert store.count_of_status("queued") == 3
    assert store.count_of_status("applied") == 1
    assert store.count_of_status("all") == 4


def test_paging_a_status_other_than_queued(store):
    for i in range(4):
        store.upsert_listing(_listing(f"r{i}"), "needs_review")
    page = store.page_of_status("needs_review", 2, 0)
    assert len(page) == 2
    assert all(r["status"] == "needs_review" for r in page)


# ------------------------------------------------------------- adding a URL

def test_a_pasted_url_goes_to_the_front(store):
    _queue(store, "a", "b")
    row = store.add_manual_listing("https://boards.greenhouse.io/acme/jobs/9")
    assert row is not None
    assert _order(store)[0] == row["id"]
    assert row["source"] == "manual"


def test_the_company_defaults_to_the_host(store):
    row = store.add_manual_listing("https://jobs.lever.co/acme/123")
    assert row["company"] == "jobs.lever.co"


def test_pasting_the_same_url_twice_promotes_rather_than_duplicates(store):
    _queue(store, "a")
    first = store.add_manual_listing("https://x.com/job/1")
    store.move_in_queue(first["id"], 1)          # push it down
    again = store.add_manual_listing("https://x.com/job/1")
    assert again["id"] == first["id"]
    assert len(store.queued_in_order()) == 2     # not three
    assert _order(store)[0] == first["id"]       # promoted back to the front


def test_pasting_a_url_already_discovered_promotes_the_existing_row(store):
    """Same posting, arrived from a real source. Must not become a second row."""
    store.upsert_listing(_listing("s1", url="https://boards.greenhouse.io/a/jobs/7"),
                         "queued")
    _queue(store, "filler")
    row = store.add_manual_listing(
        "https://job-boards.greenhouse.io/a/jobs/7?utm_source=x")
    assert row["id"] == "s1"
    assert _order(store)[0] == "s1"


def test_a_junk_url_is_refused(store):
    assert store.add_manual_listing("") is None
    assert store.add_manual_listing("   ") is None


# ------------------------------------------------------- tab-close detection

# ------------------------------------------------------- new arrivals

def test_a_new_discovery_joins_the_end_of_a_reordered_queue(store):
    """Moving pins the rows ahead; a new row at 0 must not jump past them."""
    _queue(store, "a", "b")
    store.move_in_queue("b", -1)
    store.upsert_listing(_listing("new"), "queued")
    assert _order(store) == ["b", "a", "new"]


def test_a_new_discovery_still_follows_a_sent_to_front_row(store):
    _queue(store, "a")
    store.send_to_front("a")
    store.upsert_listing(_listing("new"), "queued")
    assert _order(store) == ["a", "new"]


# ------------------------------------------------------------- replacing

def test_replace_keeps_the_place_and_retires_the_old_row(store):
    _queue(store, "a", "b", "c")
    store.renumber_queue()
    new = store.replace_listing("b", "https://jobs.lever.co/acme/9",
                                title="SWE Intern")
    assert new["url"] == "https://jobs.lever.co/acme/9"
    assert new["title"] == "SWE Intern" and new["company"] == "Cob"
    assert _order(store) == ["a", new["id"], "c"]
    old = store.get_listing("b")
    assert old["status"] == "skipped" and new["id"] in old["status_reason"]


def test_replace_with_a_known_posting_reuses_it(store):
    _queue(store, "a", "b")
    store.upsert_listing(_listing("known", "https://x.com/known"), "filtered")
    new = store.replace_listing("a", "https://x.com/known/")
    assert new["id"] == "known"
    assert _order(store) == ["known", "b"]


def test_replace_refuses_an_applied_posting_and_junk(store):
    _queue(store, "a")
    store.upsert_listing(_listing("done", "https://x.com/done"), "applied")
    assert store.replace_listing("a", "https://x.com/done") is None
    assert store.replace_listing("a", "") is None
    assert store.replace_listing("nope", "https://x.com/z") is None
    assert _order(store) == ["a"]


def test_replace_with_the_same_posting_just_updates_the_link(store):
    _queue(store, "a")
    row = store.replace_listing("a", "https://x.com/a?utm_source=li",
                                company="Acme")
    assert row["id"] == "a" and row["company"] == "Acme"
    assert _order(store) == ["a"]


# ------------------------------------------------------ filtered paging

def test_queue_page_filters_by_search_and_job_type(store):
    store.upsert_listing(_listing("i1", title="Robotics Intern",
                                  job_type="internship"), "queued")
    store.upsert_listing(_listing("n1", title="Software Engineer",
                                  job_type="new_grad"), "queued")
    store.upsert_listing(_listing("i2", title="Data Intern", company="Zeta",
                                  job_type="internship"), "queued")
    store.upsert_listing(_listing("f1", title="Robotics Intern"), "filtered")

    assert [r["id"] for r in store.queue_page()] == ["i1", "n1", "i2"]
    assert [r["id"] for r in store.queue_page(job_type="internship")] == ["i1", "i2"]
    assert [r["id"] for r in store.queue_page(search="robot")] == ["i1"]
    assert [r["id"] for r in store.queue_page(search="zeta")] == ["i2"]
    assert [r["id"] for r in store.queue_page(limit=1, offset=1)] == ["n1"]
    assert store.count_queued() == 3
    assert store.count_queued(job_type="new_grad") == 1
    assert store.count_queued(search="intern", job_type="internship") == 2


def test_job_key_picks_the_identifying_path_segment():
    assert browser.job_key("https://boards.greenhouse.io/acme/jobs/8489186002") \
        == "8489186002"
    assert browser.job_key("https://acme.com/careers/software-intern") \
        == "software-intern"


def test_job_key_survives_an_apply_suffix():
    """The tab rarely stays on the URL that was queued."""
    a = browser.job_key("https://boards.greenhouse.io/acme/jobs/123456")
    b = browser.job_key("https://job-boards.greenhouse.io/acme/jobs/123456/application")
    assert a == b


def test_unanswerable_is_not_reported_as_closed(monkeypatch):
    """-1 means "cannot tell". Treating that as 0 would declare every tab closed
    the moment automation permission is missing."""
    monkeypatch.setattr(browser.sys, "platform", "linux")
    assert browser.tabs_open_for("123") == -1


def test_a_failed_query_is_unanswerable_not_zero(monkeypatch):
    class Fail:
        returncode = 1
        stdout = ""
        stderr = "not authorised"

    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", lambda *a, **k: Fail())
    assert browser.tabs_open_for("123") == -1


def test_counts_open_tabs(monkeypatch):
    class Out:
        returncode = 0
        stdout = "2\n"
        stderr = ""

    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", lambda *a, **k: Out())
    assert browser.tabs_open_for("123", app="Chromium") == 2
