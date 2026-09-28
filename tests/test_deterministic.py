"""The no-model engine: what it fills, what it parks, and what it refuses to do.

The point of this engine is a set of guarantees rather than a capability, so
that is what these assert: it never submits, it never claims `applied`, it costs
nothing, and it does not need a desktop or an API key. The last one is the easy
one to regress — the controller used to build a screen executor and an Anthropic
client before every application, and either would put back exactly the
permission prompt or the credential this engine exists to avoid.
"""
from ajap import controller as controller_mod
from ajap import pricing
from ajap.config import AppConfig
from ajap.controller import Control, Controller, make_agent, needs_desktop
from ajap.deterministic import AutofillAgent


class FakeBridge:
    """Stands in for the extension: hands back one canned /report."""

    def __init__(self, report, hits=None):
        self._report = report
        self.cleared = False
        # A live extension has spoken to the bridge at least once. Without this
        # the engine correctly concludes the extension is not installed.
        self.hits = {"job": 1} if hits is None else hits

    def wait_for_report(self, timeout):
        return self._report

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        self.cleared = True

    def run_command(self, name, payload=None, timeout=30.0):
        return None      # this fake answers reports only, not the page channel


def _listing(**kw):
    base = {"id": "L1", "url": "https://boards.greenhouse.io/acme/jobs/1",
            "company": "Acme", "title": "SWE Intern"}
    base.update(kw)
    return base


def _agent(store, report, control=None):
    return AutofillAgent(store, AppConfig(enable_autofill_bridge=False, walk_pages=False),
                         FakeBridge(report), control=control)


# ------------------------------------------------------------------- statuses

def test_complete_fill_is_prepared_not_applied(store):
    """A fully filled form is `prepared`. Never `applied` — nothing here saw a
    confirmation page, and `applied` is a claim that one was on screen."""
    store.upsert_listing(_listing(), "queued")
    result = _agent(store, {"filled": [{"key": "email"}, {"key": "name"}],
                            "unfilled": []}).apply(_listing())
    assert result.status == "prepared"
    assert "review and submit" in result.reason


def test_leftovers_park_for_review(store):
    store.upsert_listing(_listing(), "queued")
    result = _agent(store, {
        "filled": [{"key": "email"}],
        "unfilled": [{"label": "Why do you want to work here?",
                      "type": "textarea", "required": True,
                      "why": "no profile value"}],
    }).apply(_listing())
    assert result.status == "needs_review"

    items = store.review_items("L1")
    assert len(items) == 1
    assert "Why do you want to work here?" in items[0]["question"]
    assert "(required)" in items[0]["question"]


def test_uncommitted_dropdown_becomes_a_leftover(store):
    """A combobox with text showing but nothing selected is the failure this
    engine cannot see. The model engines re-checked those on screen; here an
    uncommitted one has to be handed back rather than counted as filled."""
    store.upsert_listing(_listing(), "queued")
    result = _agent(store, {
        "filled": [{"key": "school", "kind": "combobox", "committed": False,
                    "label": "University"}],
        "unfilled": [],
    }).apply(_listing())
    assert result.status == "needs_review"
    assert "University" in store.review_items("L1")[0]["question"]


def test_missing_extension_parks_with_a_fixable_reason(store):
    store.upsert_listing(_listing(), "queued")
    agent = AutofillAgent(store, AppConfig(enable_autofill_bridge=False, walk_pages=False), None)
    result = agent.apply(_listing())
    assert result.status == "needs_review"
    assert "extension" in result.reason


def test_silent_extension_parks_rather_than_hanging(store):
    """No report is indistinguishable from a tab that never loaded. Park it."""
    store.upsert_listing(_listing(), "queued")
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=False, autofill_wait_secs=1)
    agent = AutofillAgent(store, cfg, FakeBridge(None))
    assert agent.apply(_listing()).status == "needs_review"


def test_stop_cuts_the_wait_short(store):
    """Stop must not be swallowed by a 30-second report wait."""
    store.upsert_listing(_listing(), "queued")
    control = Control()
    control.stopped.set()
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=False, autofill_wait_secs=30)
    agent = AutofillAgent(store, cfg, FakeBridge(None), control=control)
    # Stopped, not parked: stopping is not a verdict on the posting.
    assert agent.apply(_listing()).status == "skipped"


# ----------------------------------------------------------------------- cost

def test_an_application_is_unpriced_because_no_model_ran(store):
    """Empty usage leaves the cost column blank rather than $0.00, which would
    imply a metered call that happened to be free."""
    store.upsert_listing(_listing(), "queued")
    agent = _agent(store, {"filled": [], "unfilled": []})
    agent.apply(_listing())
    assert agent.usage == {}
    assert pricing.cost_usd(AppConfig().model, agent.usage) is None


# --------------------------------------------------------------------- wiring

def test_engine_selects_the_autofill_agent():
    cfg = AppConfig(engine="autofill", enable_autofill_bridge=False, walk_pages=False)
    agent = make_agent(None, None, None, cfg, bridge=FakeBridge(None))
    assert isinstance(agent, AutofillAgent)


def test_other_engines_are_untouched():
    cfg = AppConfig(engine="api", enable_autofill_bridge=False)
    agent = make_agent(None, None, None, cfg)
    assert not isinstance(agent, AutofillAgent)


def test_autofill_engine_needs_no_desktop():
    assert needs_desktop(AppConfig(engine="api")) is True
    assert needs_desktop(AppConfig(engine="claude_code")) is True
    assert needs_desktop(AppConfig(engine="autofill")) is False


def test_controller_builds_no_executor_and_no_client(monkeypatch, store):
    """The regression that matters: an executor means a permissions preflight and
    a client means an API key, for a run that touches neither."""
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)

    def boom(*a, **kw):
        raise AssertionError("the autofill engine must not build this")

    cfg = AppConfig(engine="autofill", enable_autofill_bridge=False,
                    window_per_job=False, walk_pages=False)
    ctl = Controller(client_factory=boom, executor_factory=boom, cfg=cfg,
                     bridge=FakeBridge({"filled": [{"key": "email"}],
                                        "unfilled": []}))
    store.upsert_listing(_listing(), "queued")
    ctl._apply_one(store, _listing())

    row = store.conn.execute("SELECT status FROM listings WHERE id='L1'").fetchone()
    assert row["status"] == "awaiting_approval"
