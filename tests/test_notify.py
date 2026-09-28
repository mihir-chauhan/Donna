"""The finished-a-form chime, and the button scan it accompanies.

Both are about the same thing: this engine hands work back to a human, so it has
to say so out loud and tell them what the page expects. The invariant worth
guarding is that the button scan is read-only — it records what it saw and never
clicks, because clicking is how an engine that promises not to submit submits.
"""
from ajap import notify
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent

from .test_deterministic import FakeBridge, _listing


# ----------------------------------------------------------------- the chime

def test_ping_is_throttled(monkeypatch):
    """A batch of 50 finishing at once must not fire 50 chimes."""
    played = []
    monkeypatch.setattr(notify.shutil, "which", lambda name: "/usr/bin/afplay")
    monkeypatch.setattr(notify.subprocess, "Popen",
                        lambda *a, **kw: played.append(a[0]))
    monkeypatch.setattr(notify, "_last_played", 0.0)

    assert notify.ping() is True
    assert notify.ping() is False        # inside the throttle window
    assert len(played) == 1


def test_force_bypasses_the_throttle(monkeypatch):
    played = []
    monkeypatch.setattr(notify.shutil, "which", lambda name: "/usr/bin/afplay")
    monkeypatch.setattr(notify.subprocess, "Popen",
                        lambda *a, **kw: played.append(a[0]))
    monkeypatch.setattr(notify, "_last_played", 0.0)

    assert notify.ping() is True
    assert notify.ping(force=True) is True
    assert len(played) == 2


def test_a_missing_player_is_not_an_error(monkeypatch):
    """No afplay (or not macOS) means no sound, never a failed application."""
    monkeypatch.setattr(notify.shutil, "which", lambda name: None)
    monkeypatch.setattr(notify, "_last_played", 0.0)
    assert notify.ping() is False


def test_a_form_waiting_for_approval_chimes(monkeypatch, store):
    """The chime belongs to the controller: it rings once a filled form is
    handed to you, not from inside the engine."""
    from ajap import controller as controller_mod
    from ajap.controller import Controller
    pings = []
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: pings.append(a or kw))
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    store.upsert_listing(_listing(), "queued")
    cfg = AppConfig(engine="autofill", enable_autofill_bridge=False,
                    walk_pages=False, window_per_job=False, notify_sound="Ping")
    ctl = Controller(client_factory=lambda: None, executor_factory=lambda: None,
                     cfg=cfg, bridge=FakeBridge({"filled": [{"key": "email"}],
                                                 "unfilled": []}))
    ctl._apply_one(store, _listing())
    assert pings == [("Ping",)]


def test_the_chime_can_be_turned_off(monkeypatch, store):
    pings = []
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: pings.append(a))
    store.upsert_listing(_listing(), "queued")
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=False, notify_on_ready=False)
    AutofillAgent(store, cfg, FakeBridge({"filled": [], "unfilled": []})).apply(
        _listing())
    assert pings == []


# ----------------------------------------------------------- the button scan

def test_page_buttons_are_recorded_for_review(store):
    store.upsert_listing(_listing(), "queued")
    report = {
        "filled": [{"key": "email"}],
        "unfilled": [],
        "controls": [{"label": "Submit Application", "primary": True},
                     {"label": "Save Draft", "primary": False},
                     {"label": "Add another employer", "primary": False}],
    }
    AutofillAgent(store, AppConfig(enable_autofill_bridge=False, walk_pages=False),
                  FakeBridge(report)).apply(_listing())

    notes = [i for i in store.review_items("L1") if i["kind"] == "note"]
    assert len(notes) == 1
    assert "Submit Application" in notes[0]["context"]
    assert "Add another employer" in notes[0]["context"]
    assert "Likely submit/continue: Submit Application" in notes[0]["context"]


def test_buttons_alone_do_not_park_a_finished_form(store):
    """Recording the buttons is information, not an outstanding task — a form
    that filled completely is still `prepared`."""
    store.upsert_listing(_listing(), "queued")
    result = AutofillAgent(
        store, AppConfig(enable_autofill_bridge=False, walk_pages=False),
        FakeBridge({"filled": [{"key": "email"}], "unfilled": [],
                    "controls": [{"label": "Submit", "primary": True}]})
    ).apply(_listing())
    assert result.status == "prepared"


def test_a_page_with_no_buttons_records_nothing(store):
    store.upsert_listing(_listing(), "queued")
    AutofillAgent(store, AppConfig(enable_autofill_bridge=False, walk_pages=False),
                  FakeBridge({"filled": [], "unfilled": [],
                              "controls": []})).apply(_listing())
    assert [i for i in store.review_items("L1") if i["kind"] == "note"] == []


# ------------------------------------------------- approximate fills surface

def test_an_approximate_fill_is_called_out_by_name(store):
    """It stays filled — usually right, and an empty field helps nobody — but
    review has to be a check rather than a hunt."""
    store.upsert_listing(_listing(), "queued")
    result = AutofillAgent(
        store, AppConfig(enable_autofill_bridge=False, walk_pages=False),
        FakeBridge({"filled": [{"key": "degree", "label": "Degree",
                                "approx": True, "score": 0.91,
                                "option_text": "Bachelor of Science in CS"}],
                    "unfilled": []})
    ).apply(_listing())

    # Filled, so not a leftover — but flagged, which keeps it out of auto-submit.
    assert result.status == "prepared"
    assert result.answers[0]["flagged"] is True
    item = store.review_items("L1")[0]
    assert "Degree" in item["question"]
    assert "closest match" in item["context"]
    assert "Bachelor of Science in CS" in item["context"]
