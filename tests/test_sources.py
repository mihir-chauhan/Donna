"""Tests for ajap.sources parsers — all network calls monkeypatched."""

import pytest

from ajap import sources
from ajap.config import AppConfig
from ajap.ledger import Ledger


class FakeResponse:
    def __init__(self, json_data=None, text=""):
        self._json = json_data
        self.text = text

    def json(self):
        return self._json

    def raise_for_status(self):
        pass


def _patch_get(monkeypatch, response):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return response

    monkeypatch.setattr(sources.requests, "get", fake_get)
    return calls


# -------------------------------------------------------------------- simplify

SIMPLIFY_FIXTURE = [
    {
        "id": "0b7f2a1e", "company_name": "Acme", "title": "SWE Intern",
        "url": "https://boards.greenhouse.io/acme/jobs/1?gh_src=abc",
        "terms": ["Summer 2027"], "locations": ["NYC", "Remote"],
        "sponsorship": "Offers Sponsorship", "date_posted": 1750000000,
        "is_visible": True, "active": True,
    },
    {
        "id": "dead", "company_name": "Ghost", "title": "Hidden Intern",
        "url": "https://x.com/1", "terms": [], "locations": [],
        "is_visible": False, "active": True,
    },
    {
        "id": "gone", "company_name": "Closed", "title": "Inactive Intern",
        "url": "https://x.com/2", "terms": [], "locations": [],
        "is_visible": True, "active": False,
    },
]


def test_fetch_simplify(monkeypatch):
    calls = _patch_get(monkeypatch, FakeResponse(json_data=SIMPLIFY_FIXTURE))
    out = sources.fetch_simplify()

    assert calls == [sources.config.SIMPLIFY_LISTINGS_URL]
    assert len(out) == 1  # invisible and inactive rows dropped
    l = out[0]
    assert l["id"] == "simplify:0b7f2a1e"
    assert l["id"].startswith("simplify:")
    assert l["source"] == "simplify"
    assert l["company"] == "Acme"
    assert l["title"] == "SWE Intern"
    assert l["url"].startswith("https://boards.greenhouse.io/acme/jobs/1")
    assert l["season"] == "Summer 2027"
    assert l["location"] == "NYC, Remote"
    assert l["source"] in ("simplify", "zshah")


# ----------------------------------------------------------------------- zshah

ZSHAH_CSV = (
    "id,company,title,url,season,location,sponsorship,posted_at\n"
    "greenhouse:acme:123,Acme,SWE Intern - Summer 2027,"
    "https://boards.greenhouse.io/acme/jobs/123,Summer 2027,NYC,,2026-08-01\n"
    "lever:zeta:ab-cd,Zeta,Data Intern,"
    "https://jobs.lever.co/zeta/ab-cd,Fall 2026,Remote,,2026-08-02\n"
)


def test_fetch_zshah(monkeypatch):
    calls = _patch_get(monkeypatch, FakeResponse(text=ZSHAH_CSV))
    out = sources.fetch_zshah()

    assert calls == [sources.config.ZSHAH_CSV_URL]
    assert len(out) == 2
    l = out[0]
    for key in ("id", "source", "company", "title", "url"):
        assert key in l
    assert l["id"] == "zshah:greenhouse:acme:123"
    assert l["source"] == "zshah"
    assert l["company"] == "Acme"
    assert l["season"] == "Summer 2027"
    assert l["_raw_id"] == "greenhouse:acme:123"
    assert l["source"] in ("simplify", "zshah")
    assert out[1]["id"] == "zshah:lever:zeta:ab-cd"


# ------------------------------------------------------------------ ATS pollers

def test_poll_greenhouse(monkeypatch):
    fixture = {"jobs": [{
        "id": 4567, "title": "Software Engineering Intern",
        "absolute_url": "https://boards.greenhouse.io/acme/jobs/4567",
        "location": {"name": "New York, NY"}, "updated_at": "2026-08-08T12:00:00Z",
    }]}
    calls = _patch_get(monkeypatch, FakeResponse(json_data=fixture))
    out = sources.poll_greenhouse("acme")

    assert calls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs"]
    assert len(out) == 1
    l = out[0]
    assert l["id"] == "ats:greenhouse:acme:4567"
    assert l["id"].startswith("ats:greenhouse:")
    assert l["source"] == "ats:greenhouse"
    assert l["company"] == "Acme"   # prettified from the token
    assert l["title"] == "Software Engineering Intern"
    assert l["url"] == "https://boards.greenhouse.io/acme/jobs/4567"
    assert l["location"] == "New York, NY"


def test_poll_lever(monkeypatch):
    fixture = [{
        "id": "ab-cd-ef", "text": "Data Science Intern",
        "hostedUrl": "https://jobs.lever.co/zeta/ab-cd-ef",
        "categories": {"location": "Remote"}, "createdAt": 1754600000000,
    }]
    calls = _patch_get(monkeypatch, FakeResponse(json_data=fixture))
    out = sources.poll_lever("zeta")

    assert calls == ["https://api.lever.co/v0/postings/zeta?mode=json"]
    l = out[0]
    assert l["id"] == "ats:lever:zeta:ab-cd-ef"
    assert l["source"] == "ats:lever"
    assert l["company"] == "Zeta"
    assert l["title"] == "Data Science Intern"
    assert l["url"] == "https://jobs.lever.co/zeta/ab-cd-ef"
    assert l["location"] == "Remote"
    assert l["posted_at"] == "1754600000000"


def test_poll_ashby(monkeypatch):
    fixture = {"jobs": [{
        "id": "uuid-1", "title": "Platform Intern",
        "jobUrl": "https://jobs.ashbyhq.com/ramp/uuid-1",
        "location": "San Francisco", "publishedAt": "2026-08-07",
    }]}
    calls = _patch_get(monkeypatch, FakeResponse(json_data=fixture))
    out = sources.poll_ashby("ramp")

    assert calls == ["https://api.ashbyhq.com/posting-api/job-board/ramp"]
    l = out[0]
    assert l["id"] == "ats:ashby:ramp:uuid-1"
    assert l["source"] == "ats:ashby"
    assert l["company"] == "Ramp"
    assert l["url"] == "https://jobs.ashbyhq.com/ramp/uuid-1"
    assert l["location"] == "San Francisco"


# -------------------------------------------------------------- discover_board

@pytest.mark.parametrize("listing,expected", [
    ({"_raw_id": "greenhouse:acme:123", "url": ""}, ("greenhouse", "acme")),
    ({"_raw_id": "lever:zeta:ab", "url": ""}, ("lever", "zeta")),
    ({"url": "https://boards.greenhouse.io/stripe/jobs/1"}, ("greenhouse", "stripe")),
    ({"url": "https://job-boards.greenhouse.io/stripe/jobs/1"}, ("greenhouse", "stripe")),
    ({"url": "https://jobs.lever.co/netflix/uuid-1"}, ("lever", "netflix")),
    ({"url": "https://jobs.eu.lever.co/spotify/uuid-2"}, ("lever", "spotify")),
    ({"url": "https://jobs.ashbyhq.com/ramp/uuid-3"}, ("ashby", "ramp")),
    ({"url": "https://boards.greenhouse.io/embed/job_app?for=figma&token=1"},
     ("greenhouse", "figma")),
    ({"url": "https://boards.greenhouse.io/embed/job_app?token=1&for=figma"},
     ("greenhouse", "figma")),
    ({"url": "https://boards.greenhouse.io/embed/job_app?token=1"}, None),
    ({"url": "https://careers.example.com/jobs/1"}, None),
    ({}, None),
])
def test_discover_board(listing, expected):
    assert sources.discover_board(listing) == expected


# --------------------------------------------------- refresh cadence & wake-up

def test_poll_now_cuts_the_wait_short():
    """A five-hour cadence is unusable without a way to refresh on demand."""
    import threading
    import time

    from ajap import config, sources

    cycles = []

    class _Store:
        pass

    poller = sources.Poller(store_factory=_Store,
                            cfg=config.AppConfig(poll_interval_secs=3600))
    started = threading.Event()

    def poll_once(_store):
        cycles.append(time.time())
        started.set()
        return {"new_queued": 0, "new_filtered": 0, "errors": [], "counts": {}}

    poller.poll_once = poll_once
    poller.start()
    assert started.wait(2), "the first cycle never ran"

    started.clear()
    poller.poll_now()
    assert started.wait(2), "poll_now did not wake the loop"
    assert len(cycles) >= 2
    poller.stop()


def test_stop_does_not_wait_out_the_interval():
    import threading

    from ajap import config, sources

    poller = sources.Poller(store_factory=lambda: None,
                            cfg=config.AppConfig(poll_interval_secs=3600))
    ran = threading.Event()
    poller.poll_once = lambda _s: (ran.set(), {"counts": {}})[1]
    poller.start()
    assert ran.wait(2)
    poller.stop()
    poller._thread.join(timeout=3)
    assert not poller._thread.is_alive()


def test_next_poll_at_is_one_interval_after_the_last_cycle():
    from ajap import config, sources

    poller = sources.Poller(cfg=config.AppConfig(poll_interval_secs=18000))
    assert poller.next_poll_at() == 0.0        # nothing has run yet
    poller.last_poll_at = 1000.0
    assert poller.next_poll_at() == 19000.0


def test_a_failing_cycle_still_schedules_the_next_one():
    """A source that is down must not turn the poller into a busy loop."""
    import threading
    import time

    from ajap import config, sources

    poller = sources.Poller(store_factory=lambda: None,
                            cfg=config.AppConfig(poll_interval_secs=3600))
    attempts = []
    first = threading.Event()

    def boom(_store):
        attempts.append(time.time())
        first.set()
        raise RuntimeError("github is down")

    poller.poll_once = boom
    poller.start()
    assert first.wait(2)
    time.sleep(0.3)
    poller.stop()
    assert len(attempts) == 1, "a failed cycle retried immediately"
    assert poller.last_poll_at > 0


def test_the_shipped_interval_is_five_hours():
    from ajap import config

    assert config.AppConfig().poll_interval_secs == 5 * 60 * 60


# ------------------------------------------------------------ company names

def test_prettify_company():
    assert sources.prettify_company("jane-street") == "Jane Street"
    assert sources.prettify_company("goldmansachs") == "Goldmansachs"
    assert sources.prettify_company("SIG") == "SIG"
    assert sources.prettify_company("") == ""


def test_greenhouse_prefers_the_boards_own_company_name(monkeypatch):
    fixture = {"jobs": [{"id": 1, "title": "SWE Intern", "company_name": "Acme Corp",
                         "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}
    _patch_get(monkeypatch, FakeResponse(json_data=fixture))
    assert sources.poll_greenhouse("acme")[0]["company"] == "Acme Corp"
    assert sources.poll_greenhouse("acme", "ACME")[0]["company"] == "ACME"


def test_simplify_listing_carries_job_type_and_degrees(monkeypatch):
    item = dict(SIMPLIFY_FIXTURE[0], degrees=["Master's"], title="SWE Co-op")
    _patch_get(monkeypatch, FakeResponse(json_data=[item]))
    l = sources.fetch_simplify()[0]
    assert l["job_type"] == "coop"
    assert l["degrees"] == ["Master's"]


# ------------------------------------------------------------ a whole cycle

def _listing(lid, title="Software Engineering Intern", url=None, **kw):
    base = {"id": lid, "source": "simplify", "company": "Acme", "title": title,
            "url": url or f"https://jobs.lever.co/acme/{lid}",
            "season": "Summer 2027", "job_type": "internship"}
    base.update(kw)
    return base


def _poller(tmp_path, **cfg):
    base = dict(enable_zshah=False, enable_ats_direct=False,
                enable_jobfinder=False, enable_autofill_bridge=False,
                terms=["Summer 2027"], job_types=["internship"])
    base.update(cfg)
    return sources.Poller(cfg=AppConfig(**base),
                          applied_ledger=Ledger(str(tmp_path / "ledger.json")))


def test_poll_summary_counts_by_source_and_job_type(monkeypatch, store, tmp_path):
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [
        _listing("s1"), _listing("s2", title="Marketing Intern")])
    monkeypatch.setattr(sources.github_source, "fetch", lambda repo: [
        _listing("g1", source="github:a/b", job_type="coop",
                 title="Robotics Co-op")])
    poller = _poller(tmp_path, github_repos=["https://github.com/a/b"],
                     job_types=["internship", "coop"])
    summary = poller.poll_once(store)
    assert summary["by_source"]["simplify"] == {
        "fetched": 2, "queued": 1, "filtered": 1, "review": 0}
    assert summary["by_source"]["github:a/b"]["queued"] == 1
    assert summary["by_job_type"] == {"internship": 1, "coop": 1}
    assert summary["new_queued"] == 2 and summary["errors"] == []

    again = poller.poll_once(store)            # idempotent
    assert again["new_queued"] == again["new_filtered"] == 0
    assert again["by_source"]["simplify"]["fetched"] == 2


def test_new_grad_source_follows_job_types(monkeypatch, store, tmp_path):
    calls = []
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [])
    monkeypatch.setattr(sources, "fetch_simplify_new_grad",
                        lambda: calls.append(1) or [])
    _poller(tmp_path).poll_once(store)
    assert calls == []
    _poller(tmp_path, job_types=["internship", "new_grad"]).poll_once(store)
    assert calls == [1]


def test_a_failing_source_is_reported_not_fatal(monkeypatch, store, tmp_path):
    def boom():
        raise RuntimeError("github is down")
    monkeypatch.setattr(sources, "fetch_simplify", boom)
    summary = _poller(tmp_path).poll_once(store)
    assert summary["errors"] == ["simplify: github is down"]


def test_ats_boards_learn_names_and_count_failures(monkeypatch, store, tmp_path):
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [_listing(
        "s1", url="https://boards.greenhouse.io/goldmansachs/jobs/1",
        company="Goldman Sachs")])
    store.upsert_board("lever", "deadco")

    def greenhouse(token, company=""):
        return [{"id": f"ats:greenhouse:{token}:2", "source": "ats:greenhouse",
                 "company": company or token, "title": "Quant Intern",
                 "url": f"https://boards.greenhouse.io/{token}/jobs/2",
                 "season": "Summer 2027"}]

    def lever(token, company=""):
        raise RuntimeError("404 Client Error")

    monkeypatch.setitem(sources.ATS_POLLERS, "greenhouse", greenhouse)
    monkeypatch.setitem(sources.ATS_POLLERS, "lever", lever)
    summary = _poller(tmp_path, enable_ats_direct=True).poll_once(store)
    assert store.get_listing("ats:greenhouse:goldmansachs:2")["company"] == \
        "Goldman Sachs"
    assert any("lever:deadco" in e for e in summary["errors"])
    row = store.conn.execute(
        "SELECT failures FROM boards WHERE token='deadco'").fetchone()
    assert row["failures"] == 1


def test_poll_once_runs_standalone_and_never_overlaps(monkeypatch, store, tmp_path):
    """"Refresh now" calls poll_once directly, possibly while the loop runs."""
    import threading

    gate, entered = threading.Event(), threading.Event()
    cycles = []

    def slow():
        cycles.append(1)
        entered.set()
        gate.wait(2)
        return [_listing("s1")]

    monkeypatch.setattr(sources, "fetch_simplify", slow)
    poller = _poller(tmp_path)
    poller.store_factory = lambda: store.__class__(store.db_path)
    first = threading.Thread(target=poller.poll_once)
    first.start()
    assert entered.wait(2)
    second = {}
    t = threading.Thread(target=lambda: second.update(s=poller.poll_once()))
    t.start()
    gate.set()
    first.join(3)
    t.join(3)
    assert cycles == [1]                        # the second call waited
    assert second["s"] is poller.last_summary
    assert second["s"]["new_queued"] == 1


def test_reclassify_never_requeues_what_the_ledger_or_degrees_filtered(store, cfg):
    cfg.terms = ["Summer 2027"]
    store.upsert_listing(_listing("led"), "filtered", "already applied (ledger)")
    store.upsert_listing(_listing("deg"), "filtered", "graduate-only role (PhD)")
    store.upsert_listing(_listing("old"), "filtered", "season mismatch: x")
    result = sources.reclassify_existing(store, cfg)
    assert result["to_queued"] == 1
    assert store.get_listing("led")["status"] == "filtered"
    assert store.get_listing("deg")["status"] == "filtered"
    assert store.get_listing("old")["status"] == "queued"


def test_reclassify_puts_requeued_rows_at_the_back(store, cfg):
    cfg.terms = ["Summer 2027"]
    store.upsert_listing(_listing("a"), "queued")
    store.upsert_listing(_listing("b"), "queued")
    store.renumber_queue()
    store.upsert_listing(_listing("late"), "filtered", "season mismatch: x")
    sources.reclassify_existing(store, cfg)
    assert [r["id"] for r in store.queued_in_order()] == ["a", "b", "late"]


def test_reclassify_backfills_job_type(store, cfg):
    cfg.terms = ["Summer 2027"]
    store.upsert_listing(_listing("a", title="Robotics Co-op", job_type=""), "queued")
    sources.reclassify_existing(store, cfg)
    assert store.get_listing("a")["job_type"] == "coop"


def test_reclassify_screens_board_rows_but_leaves_acted_on_rows_alone(store, cfg):
    cfg.terms = ["Summer 2027"]
    board = dict(source="ats:greenhouse")
    store.upsert_listing(_listing("sc", title="Supply Chain Intern", **board),
                         "queued")
    store.upsert_listing(_listing("swe", **board), "queued")
    store.upsert_listing(_listing("cur", title="Supply Chain Intern"), "queued")
    for status in ("applied", "awaiting_approval", "needs_review", "skipped"):
        store.upsert_listing(_listing(status, title="Supply Chain Intern",
                                      **board), status)
    assert sources.reclassify_existing(store, cfg)["to_filtered"] == 1
    assert store.get_listing("sc")["status_reason"] == \
        "not a technical role (company board)"
    assert store.get_listing("swe")["status"] == "queued"
    assert store.get_listing("cur")["status"] == "queued"     # curated source
    for status in ("applied", "awaiting_approval", "needs_review", "skipped"):
        assert store.get_listing(status)["status"] == status


def test_reclassify_applies_workday_and_the_profiles_sponsorship_need(store, cfg):
    cfg.terms = ["Summer 2027"]
    store.upsert_listing(_listing(
        "wd", url="https://acme.wd5.myworkdayjobs.com/External/job/1"), "queued")
    store.upsert_listing(_listing("cit", sponsorship="U.S. Citizenship is Required"),
                         "queued")
    store.upsert_listing(_listing("ok"), "queued")

    store.profile_set("needs_sponsorship", "No")
    assert sources.reclassify_existing(store, cfg)["to_filtered"] == 1
    assert store.get_listing("wd")["status_reason"] == "Workday not supported yet"
    assert store.get_listing("cit")["status"] == "queued"

    store.profile_set("needs_sponsorship", "Yes")
    assert sources.reclassify_existing(store, cfg)["to_filtered"] == 1
    assert store.get_listing("cit")["status_reason"] == "requires U.S. citizenship"
    assert store.get_listing("ok")["status"] == "queued"


def test_poller_reads_needs_sponsorship_from_the_profile(tmp_path, monkeypatch,
                                                        store):
    poller = _poller(tmp_path)
    store.profile_set("needs_sponsorship", "Yes")
    listing = _listing("cit", sponsorship="citizens-only")
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [listing])
    poller.poll_once(store)
    assert store.get_listing("cit")["status_reason"] == "requires U.S. citizenship"
