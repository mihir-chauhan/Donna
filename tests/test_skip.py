"""Operator 'Skip job': abandon this posting, keep working the queue.

The distinction from Stop is the whole point — Stop ends the run, Skip only
ends the current application. A skip must also never leak into the next job,
and must not let a queued click land after the operator has said "not this one".
"""
from ajap import controller as controller_mod
from ajap.agent import ApplicationAgent
from ajap.controller import Control, Controller
from ajap.fakes import FakeExecutor


class LoopingClient:
    """Always asks for another screenshot, so the agent never finishes on its own."""

    def __init__(self):
        self.calls = 0
        self.responses = self

    def create(self, **kwargs):
        self.calls += 1
        return {"content": [
            {"type": "tool_use", "id": f"t{self.calls}", "name": "computer",
             "input": {"action": "screenshot"}}]}


LISTING = {"id": "L1", "company": "Acme", "title": "SWE Intern",
           "url": "https://example.com/job"}


def _agent(store, cfg, control, executor=None):
    return ApplicationAgent(LoopingClient(), executor or FakeExecutor(), store,
                            cfg, ask_user=lambda q, c: "x", control=control)


def test_skip_ends_the_application_as_skipped(store, cfg):
    control = Control()
    control.skip.set()
    result = _agent(store, cfg, control).apply(dict(LISTING))
    assert result.status == "skipped"
    assert "skipped by operator" in result.reason


def test_skip_differs_from_stop(store, cfg):
    """Stop is a failure of the run; skip is a decision about one posting."""
    control = Control()
    control.stopped.set()
    assert _agent(store, cfg, control).apply(dict(LISTING)).status == "failed"


def test_skip_wakes_a_paused_agent(store, cfg):
    control = Control()
    control.paused.set()
    control.skip.set()
    # Would hang forever in _wait_if_paused if skip didn't break the pause loop.
    assert _agent(store, cfg, control).apply(dict(LISTING)).status == "skipped"


def test_skip_blocks_mutating_actions(store, cfg):
    """No half-typed field after the operator has bailed out."""
    control = Control()
    ex = FakeExecutor()
    agent = _agent(store, cfg, control, executor=ex)
    control.skip.set()
    out = agent._handle_computer("t1", {"action": "left_click",
                                        "coordinate": [10, 10]}, turn=0)
    assert out.get("is_error")
    assert ex.actions == [], "no click may reach the screen after skip"


def test_controller_skip_requeues_nothing_and_keeps_running(store, cfg, monkeypatch):
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)
    store.upsert_listing({"id": "L1", "url": "http://x/1", "company": "C",
                          "title": "T"}, status="queued")

    events = []
    c = Controller(client_factory=lambda: LoopingClient(),
                   executor_factory=lambda: FakeExecutor(), cfg=cfg,
                   on_event=events.append)

    class SkipMidRun(LoopingClient):
        """Operator hits Skip once the application is already under way."""

        def create(self, **kwargs):
            if self.calls >= 2:
                c.skip_current()
            return super().create(**kwargs)

    c.client_factory = lambda: SkipMidRun()
    c._apply_one(store, dict(store.conn.execute(
        "SELECT * FROM listings WHERE id='L1'").fetchone()))

    assert any(e["type"] == "skip_requested" for e in events)
    assert not c.control.stopped.is_set(), "skip must not stop the worker"

    row = store.conn.execute("SELECT status FROM listings WHERE id='L1'").fetchone()
    assert row["status"] == "skipped"


def test_skip_does_not_leak_into_the_next_listing(store, cfg, monkeypatch):
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)
    for i in (1, 2):
        store.upsert_listing({"id": f"L{i}", "url": f"http://x/{i}",
                              "company": "C", "title": "T"}, status="queued")

    c = Controller(client_factory=lambda: LoopingClient(),
                   executor_factory=lambda: FakeExecutor(), cfg=cfg,
                   on_event=lambda e: None)
    c.skip_current()
    c._apply_one(store, dict(store.conn.execute(
        "SELECT * FROM listings WHERE id='L1'").fetchone()))
    # The next application must start with a clear skip flag.
    assert not c.control.skip.is_set()


# ---------------------------------------------------------- queue-row toggle

def test_toggle_skip_marks_a_queued_listing_skipped(store):
    store.upsert_listing({"id": "Q1", "url": "http://x/1", "company": "C",
                          "title": "T"}, status="queued")
    assert store.toggle_skip("Q1") == "skipped"
    row = store.conn.execute("SELECT status, status_reason FROM listings "
                             "WHERE id='Q1'").fetchone()
    assert row["status"] == "skipped"
    assert "operator" in row["status_reason"]


def test_toggle_skip_is_reversible(store):
    """An accidental skip must be one press away from being undone."""
    store.upsert_listing({"id": "Q2", "url": "http://x/2", "company": "C",
                          "title": "T"}, status="queued")
    store.toggle_skip("Q2")
    assert store.toggle_skip("Q2") == "queued"
    assert store.conn.execute(
        "SELECT status FROM listings WHERE id='Q2'").fetchone()["status"] == "queued"


def test_toggle_skip_refuses_applied_listings(store):
    store.upsert_listing({"id": "Q3", "url": "http://x/3", "company": "C",
                          "title": "T"}, status="queued")
    store.set_status("Q3", "applied", reason="submitted")
    assert store.toggle_skip("Q3") is None
    assert store.conn.execute(
        "SELECT status FROM listings WHERE id='Q3'").fetchone()["status"] == "applied"


def test_toggle_skip_ignores_unknown_ids(store):
    assert store.toggle_skip("nope") is None


def test_skipped_listings_are_not_picked_up_by_the_worker(store):
    store.upsert_listing({"id": "Q4", "url": "http://x/4", "company": "C",
                          "title": "T"}, status="queued")
    store.upsert_listing({"id": "Q5", "url": "http://x/5", "company": "C",
                          "title": "T"}, status="queued")
    store.toggle_skip("Q4")
    picked = [store.next_queued()["id"]]
    store.set_status(picked[0], "applied")
    assert picked == ["Q5"], "a skipped listing must never be handed to the agent"
    assert store.next_queued() is None
