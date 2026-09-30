"""Finished jobs' tabs close in the background browser (skipped, archived,
deleted, submitted — and the ones left over from before), through the
extension: the bridge queues {host, key} targets on /ext/close and the
service worker closes the matching tabs. AppleScript is only the fallback:
macOS may deny it control of Chrome, and a second (headless) Chrome can take
its AppleEvents.
"""
import json
import time
import types
import urllib.error
import urllib.request

import pytest

from ajap import browser, controller as controller_mod
from ajap.bridge import Bridge, BridgeState
from ajap.config import AppConfig

LINKEDIN = ("https://www.linkedin.com/jobs/view/"
            "application-software-engineering-intern-at-sonor-4400012345")
ICIMS = "https://careersus-sonor.icims.com/jobs/5123/cloud-software-engineering-intern/job"


# ------------------------------------------------------------ targets

def test_targets_are_host_plus_an_id_like_key():
    assert browser.tab_targets(ICIMS) == [
        {"host": "careersus-sonor.icims.com", "key": "5123"}]
    # A LinkedIn slug also matches by its number (/jobs/view/4400012345/).
    assert browser.tab_targets(LINKEDIN) == [
        {"host": "www.linkedin.com",
         "key": "application-software-engineering-intern-at-sonor-4400012345"},
        {"host": "www.linkedin.com", "key": "4400012345"}]


def test_a_key_that_is_not_an_id_falls_back_to_the_whole_url():
    url = "https://www.indeed.com/viewjob?jk=abc#top"
    assert browser.tab_targets(url) == [
        {"host": "www.indeed.com", "key": "https://www.indeed.com/viewjob?jk=abc"}]
    assert browser.tab_targets(url, strict=True) == []
    assert browser.tab_targets("") == []


# ------------------------------------------------------------ the queue

def test_the_queue_dedupes_and_empties_when_taken():
    s = BridgeState()
    t = browser.tab_targets(ICIMS)
    assert s.close_tabs(t) == 1
    assert s.close_tabs(t + [{"host": "x.com", "key": "ab"}, {}]) == 0
    assert s.take_closes() == t
    assert s.take_closes() == []


def test_a_job_armed_again_is_not_closed_under_it():
    """Skipped, then re-filled a moment later: its new tab is live."""
    s = BridgeState()
    s.close_tabs(browser.tab_targets(ICIMS) + browser.tab_targets(LINKEDIN))
    s.set_job(ICIMS, {})
    assert [t["host"] for t in s.take_closes()] == ["www.linkedin.com"] * 2


@pytest.fixture
def bridge():
    b = Bridge(port=0)
    assert b.start()
    yield b
    b.stop()


def _post_close(bridge, origin=None):
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    req = urllib.request.Request(f"http://127.0.0.1:{bridge.port}/ext/close",
                                 data=b"{}", headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def test_only_the_extension_takes_the_queue(bridge):
    bridge.state.close_tabs(browser.tab_targets(ICIMS))
    for origin in (None, "https://evil.example"):
        with pytest.raises(urllib.error.HTTPError) as err:
            _post_close(bridge, origin)
        assert err.value.code == 403
    assert not bridge.state.extension_closes_tabs()
    got = _post_close(bridge, "chrome-extension://abcdef")
    assert got == {"targets": browser.tab_targets(ICIMS)}
    assert _post_close(bridge, "chrome-extension://abcdef") == {"targets": []}
    assert bridge.state.extension_closes_tabs()


# ------------------------------------------------------------ closing

def _bridge(state):
    return types.SimpleNamespace(state=state)


def test_close_uses_the_extension_once_it_is_collecting(monkeypatch):
    scripted = []
    monkeypatch.setattr(browser, "close_windows_for",
                        lambda key, app=None: scripted.append(key))
    state = BridgeState()
    controller_mod.close_job_tabs(_bridge(state), {"url": ICIMS})
    # No extension has come for closes yet: AppleScript too.
    assert scripted == ["5123"] and state.closes
    state.take_closes()
    state.hits["close"] = 1
    controller_mod.close_job_tabs(_bridge(state), {"url": LINKEDIN})
    assert scripted == ["5123"]
    assert [t["key"] for t in state.take_closes()][-1] == "4400012345"


def test_close_follows_the_pages_the_walk_moved_to(monkeypatch):
    monkeypatch.setattr(browser, "close_windows_for", lambda *a, **k: 0)
    state = BridgeState()
    state.set_job("https://www.linkedin.com/jobs/view/1", {})
    state.claim("posting", tab=7, frame=0, url="https://www.linkedin.com/jobs/view/1")
    state.claim("ats", tab=9, frame=0, opener=7,
                url="https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Intern_R7031/apply")
    state.claim("ats2", tab=9, frame=0, opener=7,
                url="https://acme.wd5.myworkdayjobs.com/en-US/Acme/apply")
    state.clear_job()
    controller_mod.close_job_tabs(_bridge(state),
                                  {"url": "https://www.linkedin.com/jobs/view/1"})
    keys = [t["key"] for t in state.take_closes()]
    # The posting itself (not id-like: by its URL), the ATS page by its id;
    # the bare /apply page is nobody's key.
    assert keys == ["https://www.linkedin.com/jobs/view/1", "Intern_R7031"]


def test_no_url_nothing_to_close(monkeypatch):
    monkeypatch.setattr(browser, "close_windows_for",
                        lambda *a, **k: pytest.fail("closed something"))
    controller_mod.close_job_tabs(_bridge(BridgeState()), {"id": "x"})
    controller_mod.close_job_tabs(None, {})


# ------------------------------------------------------------ the sweep

def _listing(lid, url, company="Sonor"):
    return {"id": lid, "url": url, "company": company, "title": "Intern",
            "source": "test"}


def _controller(state):
    ctl = controller_mod.Controller.__new__(controller_mod.Controller)
    ctl.bridge, ctl.cfg = _bridge(state), AppConfig()
    return ctl


def test_the_sweep_closes_finished_jobs_once_each(store, monkeypatch):
    """Skipped on the review page, archived or deleted by Donna, submitted —
    and last run's leftovers: all closed. Stuck and waiting ones keep their
    tab, as does anything not opened lately."""
    monkeypatch.setattr(browser, "close_windows_for",
                        lambda *a, **k: pytest.fail("the sweep used AppleScript"))
    urls = {s: f"https://jobs.example.com/{s}/{1000 + i}"
            for i, s in enumerate(("skipped", "archived", "deleted", "applied",
                                   "failed", "needs_review", "queued", "old"))}
    for status, url in urls.items():
        store.upsert_listing(_listing(status, url), "queued")
        store.log_apply_start(status)
    for status in ("skipped", "failed", "needs_review", "applied", "old"):
        store.set_status(status, status if status != "old" else "skipped")
    store.archive_listing("archived")
    store.delete_application("deleted")
    store.conn.execute("UPDATE apply_log SET started_at=? WHERE listing_id='old'",
                       (time.time() - 10 * 86400,))
    store.conn.commit()

    state = BridgeState()
    ctl = _controller(state)
    assert ctl._close_finished_tabs(store) == 4
    closed = {t["key"] for t in state.take_closes()}
    assert closed == {"1000", "1001", "1002", "1003"}

    # Throttled; and after the interval, a job already swept is not again —
    # a posting you reopen yourself stays open.
    assert ctl._close_finished_tabs(store) == 0
    ctl._swept_at = 0.0
    store.set_status("failed", "skipped")
    assert ctl._close_finished_tabs(store) == 1
    assert [t["key"] for t in state.take_closes()] == ["1004"]


def test_the_sweep_runs_with_the_review_service(store, monkeypatch):
    seen = []
    monkeypatch.setattr(controller_mod.Controller, "_close_finished_tabs",
                        lambda self, st: seen.append(st) or 0)
    ctl = controller_mod.Controller(None, None, cfg=AppConfig(),
                                    store_factory=lambda: store,
                                    make_bridge=False)
    ctl._service_reviews(store)
    assert seen == [store]


def test_a_sweep_without_a_bridge_does_nothing(store):
    ctl = _controller(None)
    ctl.bridge = None
    assert ctl._close_finished_tabs(store) == 0
