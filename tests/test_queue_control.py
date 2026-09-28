"""Queue ordering, duplicate removal, and the watch/background browser split.

These back the dashboard's controls. The one that needs care is dedupe: it
deletes rows, so the survivor rule has to be the furthest-along record — losing
an `applied` row to a `queued` copy of the same posting would make AJAP reapply
to a job it has already applied to, which is the outcome the whole
normalized-URL scheme exists to prevent.
"""
from ajap import browser, controller
from ajap.config import AppConfig
from ajap.db import normalize_url


def _listing(lid, url, **kw):
    base = {"id": lid, "company": "Acme", "title": "SWE Intern", "url": url,
            "source": "simplify"}
    base.update(kw)
    return base


# ------------------------------------------------------------------ priority

def test_queue_runs_in_priority_then_discovery_order(store):
    store.upsert_listing(_listing("a", "https://x.com/1"), "queued")
    store.upsert_listing(_listing("b", "https://x.com/2"), "queued")
    store.upsert_listing(_listing("c", "https://x.com/3"), "queued")

    assert [r["id"] for r in store.queued_in_order()] == ["a", "b", "c"]
    store.set_priority("c", 10)
    assert [r["id"] for r in store.queued_in_order()] == ["c", "a", "b"]
    assert store.next_queued()["id"] == "c"


def test_bump_is_relative_and_reversible(store):
    store.upsert_listing(_listing("a", "https://x.com/1"), "queued")
    assert store.bump_priority("a", 10) == 10
    assert store.bump_priority("a", -25) == -15
    store.set_priority("a", 0)
    assert store.queued_in_order()[0]["priority"] == 0


def test_bumping_a_missing_listing_is_harmless(store):
    assert store.bump_priority("nope", 10) == 0


# --------------------------------------------------------------------- dedupe

def test_dedupe_drops_the_same_posting_reached_twice(store):
    """Two sources, one posting, links that normalize to the same thing."""
    store.upsert_listing(_listing("s1", "https://boards.greenhouse.io/acme/jobs/7"),
                         "queued")
    # upsert refuses this at insert time, so simulate a row that predates the
    # check by writing it directly with the same normalized URL.
    store.conn.execute(
        "INSERT INTO listings (id, source, company, title, url, url_norm, "
        "status, discovered_at) VALUES (?,?,?,?,?,?,?,?)",
        ("z1", "zshah", "Acme", "SWE Intern",
         "https://job-boards.greenhouse.io/acme/jobs/7?utm_source=x",
         normalize_url("https://boards.greenhouse.io/acme/jobs/7"), "queued", 2.0))
    store.conn.commit()
    assert len(store.queued_in_order()) == 2

    removed = store.dedupe_listings()
    assert len(removed) == 1
    assert len(store.queued_in_order()) == 1


def test_dedupe_keeps_the_furthest_along_record(store):
    """An applied row must survive a queued copy, or AJAP reapplies to a job it
    has already applied to."""
    for lid, status, when in (("queued_copy", "queued", 1.0),
                              ("applied_copy", "applied", 9.0)):
        store.conn.execute(
            "INSERT INTO listings (id, source, company, title, url, url_norm, "
            "status, discovered_at) VALUES (?,?,?,?,?,?,?,?)",
            (lid, "simplify", "Acme", "SWE Intern", "https://x.com/1",
             "https://x.com/1", status, when))
    store.conn.commit()

    removed = store.dedupe_listings()
    assert [r["id"] for r in removed] == ["queued_copy"]
    survivors = store.conn.execute("SELECT id FROM listings").fetchall()
    assert [r["id"] for r in survivors] == ["applied_copy"]


def test_dedupe_takes_the_review_items_with_it(store):
    for lid in ("keep", "drop"):
        store.conn.execute(
            "INSERT INTO listings (id, source, company, title, url, url_norm, "
            "status, discovered_at) VALUES (?,?,?,?,?,?,?,?)",
            (lid, "simplify", "Acme", "SWE", "https://x.com/1",
             "https://x.com/1", "queued", 1.0 if lid == "keep" else 2.0))
    store.conn.commit()
    store.add_review_item("drop", "What is your GPA?")

    store.dedupe_listings()
    assert store.review_items("drop") == []


def test_dedupe_is_a_no_op_on_a_clean_queue(store):
    store.upsert_listing(_listing("a", "https://x.com/1"), "queued")
    store.upsert_listing(_listing("b", "https://x.com/2"), "queued")
    assert store.dedupe_listings() == []
    assert len(store.queued_in_order()) == 2


# ------------------------------------------------------------------- sources

def test_source_counts_report_where_the_queue_came_from(store):
    store.upsert_listing(_listing("a", "https://x.com/1", source="simplify"),
                         "queued")
    store.upsert_listing(_listing("b", "https://x.com/2", source="simplify"),
                         "filtered")
    store.upsert_listing(_listing("c", "https://x.com/3", source="ats:lever"),
                         "queued")

    by_source = {r["source"]: r for r in store.source_counts()}
    assert by_source["simplify"]["total"] == 2
    assert by_source["simplify"]["queued"] == 1
    assert by_source["ats:lever"]["queued"] == 1


def test_board_counts_group_by_platform(store):
    store.upsert_board("greenhouse", "acme", matched=True)
    store.upsert_board("greenhouse", "globex")
    store.upsert_board("lever", "initech")

    by_platform = {r["platform"]: r for r in store.board_counts()}
    assert by_platform["greenhouse"]["boards"] == 2
    assert by_platform["greenhouse"]["productive"] == 1
    assert by_platform["lever"]["boards"] == 1


# ------------------------------------------------------- watch vs background

def test_background_open_does_not_steal_focus(monkeypatch):
    calls = []
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd))
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)

    browser.open_url("https://x.com/1", background=True)
    assert calls[0] == ["open", "-g", "-a", "Google Chrome", "https://x.com/1"]

    calls.clear()
    browser.open_url("https://x.com/1", background=False)
    assert calls[0] == ["open", "-a", "Google Chrome", "https://x.com/1"]


def test_browser_app_is_configurable(monkeypatch):
    calls = []
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd))
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)

    browser.open_url("https://x.com/1", app="Chromium")
    assert "Chromium" in calls[0]


def test_screen_driving_engines_always_take_focus(monkeypatch, store):
    """Watch mode is only optional for the DOM engine. An engine that acts on
    screen coordinates must never be pointed at a background tab."""
    monkeypatch.setattr(controller.browser, "app_exists", lambda app: True)
    opened = []
    monkeypatch.setattr(controller.browser, "open_url",
                        lambda url, **kw: opened.append(kw) or True)

    for engine, expected in (("autofill", True), ("api", False)):
        opened.clear()
        cfg = AppConfig(engine=engine, watch_mode=False,
                        enable_autofill_bridge=False, window_per_job=False,
                        walk_pages=False)
        ctl = controller.Controller(client_factory=lambda: None,
                                    executor_factory=lambda: None, cfg=cfg)
        try:
            ctl._apply_one(store, _listing("x", "https://x.com/1"))
        except Exception:
            pass  # the api engine will fail later; the open call already happened
        assert opened and opened[0]["background"] is expected
