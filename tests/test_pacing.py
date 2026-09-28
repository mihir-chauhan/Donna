"""Pace limits: at most max_per_hour / max_per_day applications started.

Waiting out the limit must not freeze everything else: an approval that arrives
while the worker is pacing is still submitted.
"""
import time

from .pipeline_fakes import (ScriptBridge, form, kinds, listing,
                             make_controller, posting)


def _started(store, *ages):
    """Pretend applications were started `ages` seconds ago."""
    for i, age in enumerate(ages):
        store.conn.execute("INSERT INTO apply_log VALUES (?,?)",
                           (f"old{i}", time.time() - age))
    store.conn.commit()


def test_no_limit_means_no_wait(monkeypatch, tmp_path, store):
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]),
                          max_per_hour=0, max_per_day=0)
    _started(store, *range(1, 100))
    assert ctl._pace_until(store) is None


def test_the_hourly_limit_waits_until_the_oldest_start_ages_out(
        monkeypatch, tmp_path, store):
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]),
                          max_per_hour=2, max_per_day=0)
    _started(store, 600, 1200)
    until = ctl._pace_until(store)
    assert abs(until - (time.time() - 1200 + 3600)) < 5


def test_under_the_limit_there_is_no_wait(monkeypatch, tmp_path, store):
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]),
                          max_per_hour=3, max_per_day=10)
    _started(store, 600, 1200)
    assert ctl._pace_until(store) is None


def test_the_daily_limit_counts_too(monkeypatch, tmp_path, store):
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]),
                          max_per_hour=0, max_per_day=2)
    _started(store, 7200, 50000, 90000)        # the last is outside the day
    until = ctl._pace_until(store)
    assert abs(until - (time.time() - 50000 + 86400)) < 5


def test_a_paced_worker_waits_but_still_submits_approvals(monkeypatch, tmp_path,
                                                         store):
    events = []
    bridge = ScriptBridge([posting(), form()], replay_on_arm=False)
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events,
                          max_per_hour=1)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())                 # one started this hour
    store.upsert_listing(listing("L2", "https://jobs.lever.co/acme/2"), "queued")
    store.save_application("L1", review_state="approved", approved_at=time.time())
    monkeypatch.setattr(ctl.control.stopped, "wait", lambda t=None: False)

    ctl._step(store)

    assert "pace_wait" in kinds(events)
    wait = [e for e in events if e["type"] == "pace_wait"][0]
    assert wait["until"] > time.time() + 3000
    assert store.get_listing("L2")["status"] == "queued", "L2 waits its turn"
    assert store.get_listing("L1")["status"] == "applied", "the approval went"


def test_the_wait_is_announced_once(monkeypatch, tmp_path, store):
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]), events,
                          max_per_hour=1)
    _started(store, 60)
    monkeypatch.setattr(ctl.control.stopped, "wait", lambda t=None: False)
    ctl._step(store)
    ctl._step(store)
    assert kinds(events).count("pace_wait") == 1


def test_starting_an_application_is_logged(monkeypatch, tmp_path, store):
    ctl = make_controller(monkeypatch, tmp_path, store,
                          ScriptBridge([posting(), form()]))
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert store.applies_since(60) == 1
