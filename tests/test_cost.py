"""Cost-control behaviour: caching, effort, and the per-run cap.

Every one of these is invisible when it breaks — the app keeps working perfectly
and just costs several times more — so they get tests rather than trust. The
`effort` setting in particular was collected by the UI and silently dropped on
the floor before this suite existed.
"""

from ajap import controller as controller_mod
from ajap.agent import ApplicationAgent
from ajap.controller import Controller
from ajap.fakes import FakeExecutor


class RecordingClient:
    """Captures the kwargs of every responses.create() call; replies with one
    assistant text block (mimics the OpenAI Responses client)."""

    def __init__(self, replies=None):
        self.calls = []
        self._replies = list(replies or [])
        self.responses = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._replies:
            return self._replies.pop(0)
        return {"content": [{"type": "text", "text": "done"}]}


def _agent(store, cfg, client):
    return ApplicationAgent(client, FakeExecutor(), store, cfg,
                            ask_user=lambda q, c: "x")


LISTING = {"id": "L1", "company": "Acme", "title": "SWE Intern",
           "url": "https://example.com/job"}


def test_system_prompt_is_sent_as_instructions(store, cfg):
    """The system prompt goes in `instructions`, which OpenAI caches on its own."""
    client = RecordingClient()
    _agent(store, cfg, client).apply(dict(LISTING))
    instructions = client.calls[0]["instructions"]
    assert isinstance(instructions, str) and "Applicant profile" in instructions


def test_system_prompt_is_identical_across_listings(store, cfg):
    """The cached prefix must not carry per-job text, or it never gets reused."""
    client = RecordingClient()
    _agent(store, cfg, client).apply(dict(LISTING))
    _agent(store, cfg, client).apply(
        dict(LISTING, id="L2", company="Globex", title="Robotics Intern",
             url="https://example.com/other"))
    a, b = client.calls[0]["instructions"], client.calls[1]["instructions"]
    assert a == b
    for job_specific in ("Acme", "Globex", "example.com/job"):
        assert job_specific not in a


def test_target_job_moves_into_the_first_user_message(store, cfg):
    client = RecordingClient()
    _agent(store, cfg, client).apply(dict(LISTING))
    first_user = client.calls[0]["input"][0]["content"][0]["text"]
    assert "Acme" in first_user and "SWE Intern" in first_user
    assert "https://example.com/job" in first_user


def test_effort_reaches_the_request_body(store, cfg):
    cfg.effort = "low"
    client = RecordingClient()
    _agent(store, cfg, client).apply(dict(LISTING))
    assert client.calls[0]["reasoning"]["effort"] == "low"


def test_unset_effort_is_omitted_rather_than_guessed(store, cfg):
    cfg.effort = ""
    client = RecordingClient()
    _agent(store, cfg, client).apply(dict(LISTING))
    assert "reasoning" not in client.calls[0]


def test_pruning_disabled_keeps_history_stable_for_the_cache(store, cfg):
    """max_images_in_context=0 must not rewrite old messages."""
    cfg.max_images_in_context = 0
    a = _agent(store, cfg, RecordingClient())
    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": "x"}}]}
        for _ in range(6)]
    a._prune_images(messages)
    assert all(m["content"][0]["type"] == "image" for m in messages)


def test_pruning_still_works_when_asked_for(store, cfg):
    cfg.max_images_in_context = 2
    a = _agent(store, cfg, RecordingClient())
    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": "x"}}]}
        for _ in range(5)]
    a._prune_images(messages)
    kept = sum(1 for m in messages if m["content"][0]["type"] == "image")
    assert kept == 2


def test_run_cap_stops_the_worker(store, cfg, monkeypatch):
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)
    # _run() opens its own Store on the configured path; point it at the fixture.
    monkeypatch.setattr(controller_mod, "Store", lambda *a, **k: store)
    cfg.max_applications_per_run = 3
    # Distinct URLs: listings are de-duplicated by normalized URL, so six
    # fixtures sharing one URL would collapse into a single row.
    for i in range(6):
        store.upsert_listing({"id": f"L{i}", "url": f"http://x/{i}",
                              "company": "C", "title": "T"}, status="queued")

    events = []
    c = Controller(client_factory=lambda: RecordingClient(),
                   executor_factory=lambda: FakeExecutor(), cfg=cfg,
                   on_event=events.append)
    c._run()

    assert c._applied_this_run == 3
    assert any(e["type"] == "run_cap_reached" for e in events)
    assert c.control.stopped.is_set()
    remaining = store.conn.execute(
        "SELECT COUNT(*) n FROM listings WHERE status='queued'").fetchone()["n"]
    assert remaining == 3, "uncapped listings stay queued for the next run"


# ------------------------------------------------- request-size safety net

def test_unbounded_screenshots_are_capped_before_the_api_rejects_them(store, cfg):
    """Ten real applications died on 413 request_too_large before this existed."""
    from ajap.agent import MAX_IMAGE_PAYLOAD_CHARS
    cfg.max_images_in_context = 0
    agent = _agent(store, cfg, RecordingClient())
    shot = "x" * 400_000
    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": shot}}]}
        for _ in range(50)]

    agent._prune_images(messages)

    remaining = sum(len(b["source"]["data"]) for m in messages
                    for b in m["content"] if b.get("type") == "image")
    assert remaining <= MAX_IMAGE_PAYLOAD_CHARS


def test_the_newest_screenshots_are_the_ones_kept(store, cfg):
    """Dropping recent screenshots would blind the agent to the current page."""
    cfg.max_images_in_context = 0
    agent = _agent(store, cfg, RecordingClient())
    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": f"{i}" + "x" * 500_000}}]}
        for i in range(40)]

    agent._prune_images(messages)

    kept = [b["source"]["data"][0] for m in messages
            for b in m["content"] if b.get("type") == "image"]
    assert kept, "something must survive"
    assert messages[-1]["content"][0]["type"] == "image", "the latest view stays"
    assert messages[0]["content"][0]["type"] == "text", "the oldest goes first"


def test_a_short_run_is_left_completely_alone(store, cfg):
    """The cache benefit must survive for the runs that never approach the limit."""
    cfg.max_images_in_context = 0
    agent = _agent(store, cfg, RecordingClient())
    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": "x" * 300_000}}]}
        for _ in range(10)]

    agent._prune_images(messages)

    kept = sum(1 for m in messages for b in m["content"] if b.get("type") == "image")
    assert kept == 10, "no rewriting, so the cached prefix stays valid"
