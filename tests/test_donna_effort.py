"""Effort per background job (settings.job_effort, llm.effort_for): each
call Donna makes on her own gets a deliberate effort level, config.json can
retune one, and anything unknown falls back to the model's default."""
import json
import os

import pytest

from donna import llm, proactive, reflect, settings as settingsmod


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    return str(tmp_path / "donna")


def _config(root, **kw):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "config.json"), "w") as fh:
        json.dump(kw, fh)


def test_every_default_is_a_real_level():
    s = settingsmod.Settings()
    assert set(s.job_effort) >= {"triage", "picks", "style", "call_summary",
                                 "reflect", "anticipate", "briefing"}
    for job in s.job_effort:
        assert llm.effort_for(job, s) in llm.EFFORTS


def test_sorting_jobs_are_low_and_the_briefing_is_high():
    s = settingsmod.Settings()
    assert llm.effort_for("triage", s) == "low"
    assert llm.effort_for("reflect", s) == "medium"
    assert llm.effort_for("briefing", s) == "high"


def test_config_json_retunes_one_job(root):
    _config(root, job_effort={"triage": "Medium", "reflect": "max"})
    assert llm.effort_for("triage") == "medium"
    assert llm.effort_for("reflect") == "max"
    assert llm.effort_for("briefing") is None       # the whole dict is replaced


def test_unknown_or_bad_levels_mean_model_default(root):
    s = settingsmod.Settings()
    s.job_effort = {"triage": "turbo", "picks": None, "style": ""}
    for job in ("triage", "picks", "style", "never-heard-of-it"):
        assert llm.effort_for(job, s) is None
    s.job_effort = None
    assert llm.effort_for("triage", s) is None


def test_text_passes_effort_to_the_sdk(monkeypatch):
    seen = {}

    def run(prompt, system, **kw):
        seen.update(kw)
        return llm.Result(text="ok")
    monkeypatch.setattr(llm, "run", run)
    assert llm.text("p", "s", model="m", effort="low") == "ok"
    assert seen["effort"] == "low" and seen["max_turns"] == 1


def test_run_sets_effort_on_the_options(monkeypatch):
    import claude_agent_sdk
    got = []

    async def fake_query(prompt, options):
        got.append(getattr(options, "effort", None))
        return
        yield  # pragma: no cover
    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    llm.run("hi", "sys", model="m", effort="low")
    llm.run("hi", "sys", model="m")
    assert got == ["low", None]


def test_mail_triage_runs_at_low_effort(root, monkeypatch):
    seen = {}

    def run(prompt, system, **kw):
        seen.update(kw)
        return llm.Result(text='{"m1": {"level": "skip"}}')
    monkeypatch.setattr(llm, "run", run)
    out = proactive.triage([{"id": "m1", "from": "x", "addr": "x@y", "subject": "s",
                             "at": "now", "preview": "p"}])
    assert out == {"m1": {"level": "skip"}}
    assert seen["effort"] == "low"


def test_reflect_uses_the_configured_effort(root, monkeypatch):
    _config(root, job_effort={"reflect": "high"})
    seen = {}

    def text(prompt, system, model="", timeout=0, **kw):
        seen.update(kw)
        return "{}"
    monkeypatch.setattr(llm, "text", text)
    from donna import kb
    k = kb.KnowledgeBase("me", root)
    k.add_message("user", "remember I like oat milk")
    reflect.reflect(k, "claude-sonnet-5-5")
    assert seen["effort"] == "high"
