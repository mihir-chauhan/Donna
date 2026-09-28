"""The hand-off: a filled application is parked for approval, never waited on.

The worker used to block on each finished form for up to 30 minutes until the
operator pressed "next job", and every way out of that wait — Stop, Skip, the
timeout, a closed tab — wrote the posting into the ledger as dismissed, so a
form nobody had read was never offered again. Now the form is held open as
`awaiting_approval` and the worker moves straight on; the ledger only records
what you actually decided.
"""
import time

from ajap.controller import Control

from .pipeline_fakes import (ScriptBridge, form, kinds, listing,
                             make_controller, posting)


def _parked(monkeypatch, tmp_path, store, **cfg):
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store,
                          ScriptBridge([posting(), form()]), events, **cfg)
    store.upsert_listing(listing(), "queued")
    start = time.time()
    ctl._apply_one(store, listing())
    return ctl, events, time.time() - start


def test_a_finished_form_does_not_block_the_worker(monkeypatch, tmp_path, store):
    _, events, took = _parked(monkeypatch, tmp_path, store)
    assert took < 5
    assert "awaiting_approval" in kinds(events)
    assert store.get_listing("L1")["status"] == "awaiting_approval"


def test_parking_writes_nothing_to_the_ledger(monkeypatch, tmp_path, store):
    ctl, _, _ = _parked(monkeypatch, tmp_path, store)
    assert ctl.ledger.entries() == []


def test_the_parked_tab_stays_open(monkeypatch, tmp_path, store):
    ctl, _, _ = _parked(monkeypatch, tmp_path, store)
    assert ctl.closed == []


def test_the_blocking_hand_off_is_gone():
    control = Control()
    for flag in ("handed_on", "submitted", "retrying", "continue_here"):
        assert not hasattr(control, flag), flag
