"""The localhost bridge the Chrome extension talks to.

Exercised over real HTTP rather than by calling the handlers directly, because
the parts that break in practice are the wire details: CORS on the service
worker's cross-origin call, and the content type on the resume download.
"""
import json
import urllib.error
import urllib.request

import pytest

from ajap.bridge import Bridge


@pytest.fixture
def bridge():
    b = Bridge(port=0)          # ephemeral port; never clashes with the app
    assert b.start()
    yield b
    b.stop()


def _post(bridge, path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{bridge.port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read()), r


def _get(bridge, path):
    with urllib.request.urlopen(
            f"http://127.0.0.1:{bridge.port}{path}", timeout=5) as r:
        return r.read(), r


def test_health_reports_no_job_until_one_is_armed(bridge):
    body, _ = _get(bridge, "/health")
    assert json.loads(body)["job"] is False
    bridge.set_job("https://example.com/apply", {"email": "a@b.c"})
    body, _ = _get(bridge, "/health")
    assert json.loads(body)["job"] is True


def test_health_counts_what_the_extension_actually_did(bridge):
    """A silent extension and a working one look identical without this."""
    bridge.set_job("https://example.com/apply", {"email": "a@b.c"})
    _get(bridge, "/job")
    _post(bridge, "/plan", {"fields": []})
    _post(bridge, "/report", {"filled": [], "unfilled": []})
    hits = json.loads(_get(bridge, "/health")[0])["hits"]
    assert hits["job"] == 1 and hits["plan"] == 1 and hits["report"] == 1


def test_plan_returns_nothing_when_no_job_is_active(bridge):
    """A stray page must not get the operator's profile typed into it."""
    data, _ = _post(bridge, "/plan", {"fields": [
        {"idx": 0, "tag": "input", "type": "text", "label": "Email"}]})
    assert data["actions"] == []
    assert data["reason"] == "no active job"


def test_plan_fills_from_the_armed_job(bridge):
    bridge.set_job("https://example.com/apply",
                   {"full_name": "Alex Rivera", "email": "m@example.com"})
    data, _ = _post(bridge, "/plan", {"fields": [
        {"idx": 0, "tag": "input", "type": "text", "label": "First Name"},
        {"idx": 1, "tag": "input", "type": "email", "label": "Email"}]})
    values = {a["key"]: a["value"] for a in data["actions"]}
    assert values == {"first_name": "Alex", "email": "m@example.com"}


def test_cors_header_is_present_on_the_public_routes(bridge):
    _, response = _get(bridge, "/health")
    assert response.headers.get("Access-Control-Allow-Origin") == "*"


def test_personal_routes_grant_no_cors(bridge):
    """The service worker is not subject to CORS; a web page is. The plan holds
    profile values, so no page may read it off localhost."""
    bridge.set_job("https://example.com/apply", {"email": "m@example.com"})
    _, response = _post(bridge, "/plan", {"fields": []})
    assert response.headers.get("Access-Control-Allow-Origin") is None


def test_a_post_that_is_not_json_is_refused(bridge):
    """A cross-site form can only send simple content types without a preflight."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{bridge.port}/agent/credentials", data=b"{}",
        headers={"Content-Type": "text/plain"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 415


def test_resume_is_served_only_for_the_current_job(bridge, tmp_path):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(bridge, "/file/resume")
    assert exc.value.code == 404

    pdf = tmp_path / "Alex Rivera CV.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    bridge.set_job("https://example.com/apply", {}, resume_path=str(pdf))
    body, response = _get(bridge, "/file/resume")
    assert body == b"%PDF-1.4 fake"
    assert response.headers.get("Content-Type") == "application/pdf"
    assert response.headers.get("X-Filename") == "Alex Rivera CV.pdf"


def test_report_unblocks_a_waiting_agent(bridge):
    bridge.set_job("https://example.com/apply", {})
    assert bridge.wait_for_report(0.05) is None, "nothing reported yet"
    _post(bridge, "/report", {"filled": [{"key": "email"}], "unfilled": []})
    report = bridge.wait_for_report(2.0)
    assert report["filled"] == [{"key": "email"}]


def test_a_new_job_clears_the_previous_report(bridge):
    bridge.set_job("https://a.example/apply", {})
    _post(bridge, "/report", {"filled": [{"key": "email"}], "unfilled": []})
    assert bridge.wait_for_report(2.0) is not None
    bridge.set_job("https://b.example/apply", {})
    assert bridge.wait_for_report(0.05) is None, \
        "stale report must not be handed to the next application"


# ----------------------------------------- agent side: using the report

def test_agent_prompt_carries_the_autofill_report(store, cfg, bridge):
    """The point of the whole subsystem: the model is told what's left."""
    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor

    bridge.set_job("https://example.com/apply", {})
    _post(bridge, "/report", {
        "filled": [{"key": "email"}, {"key": "first_name"}],
        "unfilled": [{"label": "Desired salary", "type": "text",
                      "required": True, "why": "no confident profile match"}]})

    captured = {}

    class Client:
        def __init__(self):
            self.responses = self

        def create(self, **kwargs):
            captured["input"] = kwargs["input"]
            return {"content": [{"type": "text", "text": "done"}]}

    cfg.autofill_wait_secs = 2.0
    ApplicationAgent(Client(), FakeExecutor(), store, cfg,
                     bridge=bridge).apply(
        {"id": "L1", "company": "C", "title": "T", "url": "http://x"})

    first = captured["input"][0]["content"][0]["text"]
    assert "Desired salary" in first and "REQUIRED" in first
    assert "email" in first


def test_agent_falls_back_cleanly_when_the_extension_is_absent(store, cfg, bridge):
    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor

    bridge.set_job("https://example.com/apply", {})   # nobody ever reports
    captured = {}

    class Client:
        def __init__(self):
            self.responses = self

        def create(self, **kwargs):
            captured["input"] = kwargs["input"]
            return {"content": [{"type": "text", "text": "done"}]}

    cfg.autofill_wait_secs = 0.2   # don't make the suite wait
    ApplicationAgent(Client(), FakeExecutor(), store, cfg,
                     bridge=bridge).apply(
        {"id": "L1", "company": "C", "title": "T", "url": "http://x"})

    first = captured["input"][0]["content"][0]["text"]
    assert "No autofill report" in first
    assert "Fill the whole form yourself" in first


def test_match_endpoint_resolves_a_typeahead_popup(bridge):
    """Options only exist once the widget has been typed into, so the browser
    sends back what it saw and the choice is still made here."""
    bridge.set_job("https://example.com/apply", {})
    data, _ = _post(bridge, "/match", {
        "value": "State University",
        "priority": ["State University - Springfield", "State University"],
        "options": [{"text": "State University Eastfield"},
                    {"text": "State University"},
                    {"text": "State University - Springfield"}]})
    assert data["option"]["text"] == "State University - Springfield"


def test_match_refuses_when_nothing_matches_exactly(bridge):
    bridge.set_job("https://example.com/apply", {})
    data, _ = _post(bridge, "/match", {
        "value": "State University",
        "priority": [],
        "options": [{"text": "State University Westbrook"}]})
    assert data["option"] is None


# ------------------------------------------------- shipping a script change

def test_the_bridge_reports_the_version_sitting_on_disk(bridge):
    """The service worker reloads the extension when this differs from its own.

    Without it, Chrome keeps serving an unpacked extension's cached content
    script, so an edit appears to have no effect and the extension silently
    never arms — which is exactly how it fails: quietly.
    """
    import json as _json
    import os
    from ajap.bridge import EXTENSION_DIR

    body, res = _get(bridge, "/ext/version")
    assert res.status == 200
    reported = _json.loads(body)["version"]

    with open(os.path.join(EXTENSION_DIR, "manifest.json")) as fh:
        assert reported == _json.load(fh)["version"]
    assert reported, "an empty version would make every poll look like a change"


def test_a_missing_manifest_does_not_take_the_bridge_down(bridge, monkeypatch):
    from ajap import bridge as bridge_mod
    monkeypatch.setattr(bridge_mod, "EXTENSION_DIR", "/nonexistent")
    body, res = _get(bridge, "/ext/version")
    assert res.status == 200
    assert json.loads(body)["version"] == ""


# ------------------------------------------- one tab per job, not five

def test_the_first_tab_to_claim_a_job_owns_it(bridge):
    """Duplicate tabs of the same posting all match the armed URL.

    Without an owner the agent screenshots one tab while read_form and
    fill_field quietly read and fill another, which looks from the model's side
    like the form emptying itself between turns.
    """
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1234567", {})
    first, _ = _post(bridge, "/claim", {"token": "tab-a"})
    second, _ = _post(bridge, "/claim", {"token": "tab-b"})
    assert first["owner"] is True
    assert second["owner"] is False


def test_the_owner_keeps_ownership_when_it_claims_again(bridge):
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1234567", {})
    _post(bridge, "/claim", {"token": "tab-a"})
    _post(bridge, "/claim", {"token": "tab-b"})
    again, _ = _post(bridge, "/claim", {"token": "tab-a"})
    assert again["owner"] is True


def test_a_new_job_starts_a_fresh_race(bridge):
    """Otherwise the tab that won the last job keeps answering for the next one."""
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "tab-a"})
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/2", {})
    body, _ = _post(bridge, "/claim", {"token": "tab-b"})
    assert body["owner"] is True


def test_nothing_can_be_claimed_when_no_job_is_armed(bridge):
    body, _ = _post(bridge, "/claim", {"token": "tab-a"})
    assert body["owner"] is False


def test_clearing_the_job_releases_the_owner(bridge):
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "tab-a"})
    bridge.clear_job()
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    body, _ = _post(bridge, "/claim", {"token": "tab-b"})
    assert body["owner"] is True


def test_a_tab_without_a_token_never_owns_anything(bridge):
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    body, _ = _post(bridge, "/claim", {"token": ""})
    assert body["owner"] is False
    later, _ = _post(bridge, "/claim", {"token": "tab-a"})
    assert later["owner"] is True, "a blank token must not lock the job out"


def test_the_tab_you_can_see_takes_over_from_a_stale_background_copy(bridge):
    """The agent screenshots the front tab, so the front tab must be the one
    that answers read_form — even if an older copy claimed first."""
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    old, _ = _post(bridge, "/claim", {"token": "stale", "visible": False})
    front, _ = _post(bridge, "/claim", {"token": "front", "visible": True})
    assert old["owner"] is True
    assert front["owner"] is True, "the visible tab must win"
    stale_again, _ = _post(bridge, "/claim", {"token": "stale", "visible": False})
    assert stale_again["owner"] is False


def test_a_hidden_tab_cannot_steal_from_the_visible_one(bridge):
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "front", "visible": True})
    body, _ = _post(bridge, "/claim", {"token": "other", "visible": False})
    assert body["owner"] is False


def test_batch_prepare_keeps_first_come_when_every_tab_is_hidden(bridge):
    """Prepared batches fill background tabs; none is visible, so nothing churns."""
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "a", "visible": False})
    body, _ = _post(bridge, "/claim", {"token": "b", "visible": False})
    assert body["owner"] is False


def test_a_diagnostic_does_not_clobber_the_fill_report(bridge):
    """Both ride the /report route, because a cached service worker knows no
    other POST. The real report must survive a tab explaining itself."""
    _post(bridge, "/report", {"filled": ["email"], "unfilled": ["salary"]})
    _post(bridge, "/report", {"diagnostic": {"why": "url-mismatch",
                                             "href": "https://x/iframe"}})
    assert bridge.state.report == {"filled": ["email"], "unfilled": ["salary"]}
    assert bridge.state.reported.is_set(), "the agent must still see the report"
    assert bridge.state.diagnostics[-1]["why"] == "url-mismatch"


def test_diagnostics_do_not_grow_without_bound(bridge):
    """reCAPTCHA and analytics iframes each explain themselves on every page."""
    for i in range(25):
        _post(bridge, "/report", {"diagnostic": {"why": "url-mismatch", "n": i}})
    assert len(bridge.state.diagnostics) == 10
    assert bridge.state.diagnostics[-1]["n"] == 24, "keep the most recent"


def test_health_surfaces_why_tabs_declined(bridge):
    _post(bridge, "/report", {"diagnostic": {"why": "no-form-controls"}})
    body, _ = _get(bridge, "/health")
    assert json.loads(body)["declined"][-1]["why"] == "no-form-controls"


def test_verify_never_hands_the_job_to_a_tab_serving_an_older_one(bridge):
    """The command loop polls far faster than a fresh tab takes to load.

    An acquiring re-check let the previous application's tab win every race,
    so the tab actually opened for the new job stood down forever.
    """
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "old", "visible": True})
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/2", {})   # next job

    still, _ = _post(bridge, "/claim", {"token": "old", "verify": True})
    assert still["owner"] is False, "the old tab must stop answering"

    fresh, _ = _post(bridge, "/claim", {"token": "new", "visible": True})
    assert fresh["owner"] is True, "the tab opened for this job must win"


def test_verify_confirms_the_real_owner(bridge):
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "mine", "visible": True})
    body, _ = _post(bridge, "/claim", {"token": "mine", "verify": True})
    assert body["owner"] is True


def test_verify_fails_once_the_job_is_cleared(bridge):
    """Tabs must stop answering between applications, not linger."""
    bridge.set_job("https://boards.greenhouse.io/acme/jobs/1", {})
    _post(bridge, "/claim", {"token": "mine", "visible": True})
    bridge.clear_job()
    body, _ = _post(bridge, "/claim", {"token": "mine", "verify": True})
    assert body["owner"] is False
