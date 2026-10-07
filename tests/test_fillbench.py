"""The form-fill benchmark's own plumbing (bakeoff/fillbench), offline.

No browser, no network, no model: what is checked here is what would make the
benchmark lie — the extension's content script no longer injectable, a bridge
that could press Submit, a Jev answer that is not an option on the page, a
report that averages the wrong runs.
"""
import json

import pytest

from bakeoff.fillbench import detbridge, jevanswer, report


class FakeCDP:
    def __init__(self):
        self.sent, self.evaluated = [], []
        self.calls = 0

    def send(self, method, params=None, timeout=30.0):
        self.sent.append(method)
        return {}

    def evaluate(self, expr, await_promise=False, timeout=30.0):
        self.evaluated.append(expr)
        return None


class FakeChrome:
    def __init__(self):
        self.cdp = FakeCDP()

    def connect(self, on_binding=None):
        return self.cdp


def _bridge(tmp_path, **kw):
    resume = tmp_path / "Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    profile = {"first_name": "Avery", "last_name": "Chen",
               "email": "avery.chen@example.com"}
    return detbridge.CDPBridge(FakeChrome(), None, profile, str(resume), **kw)


def test_content_script_is_still_injectable():
    """The harness swaps the extension's polling start for an export. If
    content.js is reshaped, this fails here rather than as an empty benchmark."""
    src = detbridge.injected_source()
    assert "window.__ajapHarness" in src
    assert "setTimeout(tick, 800);" not in src
    for fn in ("readForm()", "fillOne(", "pageState()", "clickControl(", "run()"):
        assert fn in src


def test_bridge_never_submits(tmp_path):
    bridge = _bridge(tmp_path)
    result = bridge.run_command("submit", {})
    assert result["clicked"] is None and "never submits" in result["error"]
    assert bridge.cdp.evaluated == []        # the page was not even asked


def test_bridge_plans_with_ajaps_own_fieldmap(tmp_path):
    bridge = _bridge(tmp_path)
    fields = [{"idx": 0, "label": "First Name", "type": "text", "tag": "input",
               "autocomplete": "given-name", "required": True},
              {"idx": 1, "label": "Favourite colour", "type": "text", "tag": "input"}]
    reply = bridge._answer({"type": "plan", "payload": {"fields": fields}})
    assert reply["ok"]
    actions = reply["data"]["actions"]
    assert [(a["idx"], a["value"]) for a in actions] == [(0, "Avery")]
    assert [u["idx"] for u in reply["data"]["unfilled"]] == [1]
    assert bridge.hits["plan"] == 1


def test_bridge_serves_only_the_resume(tmp_path):
    bridge = _bridge(tmp_path)
    doc = bridge._answer({"type": "file", "payload": {"kind": "resume"}})
    assert doc["ok"] and doc["data"]["name"] == "Resume.pdf"
    assert not bridge._answer({"type": "file", "payload": {"kind": "transcript"}})["ok"]
    assert not bridge._answer({"type": "something_new"})["ok"]
    assert bridge.unknown == ["something_new"]


def test_jev_arm_refuses_the_final_submit_and_nothing_else():
    from bakeoff.fillbench.jevarm import is_submit_click
    for label in ("Submit application", "Submit Application", "Submit",
                  "Open Submit application"):
        assert is_submit_click({"kind": "click", "label": label}), label
    for label in ("Next", "Save and Continue", "Apply for this job", "LinkedIn",
                  "Open Country *"):
        assert not is_submit_click({"kind": "click", "label": label}), label
    # Typing into a box or picking an option never sends a form.
    assert not is_submit_click({"kind": "fill", "label": "Submit"})
    assert not is_submit_click({"kind": "select", "label": "Submit → Yes"})


def test_env_file_is_read_like_a_shell_would():
    from bakeoff.fillbench.envfile import read_env
    env = read_env("# keys\nexport TYPESAFE_API_KEY='abc=123'\n"
                   'TYPESAFE_MODEL="jev-latest"\nEMPTY=\n\nTEXT_MODEL = mercury \n')
    assert env == {"TYPESAFE_API_KEY": "abc=123", "TYPESAFE_MODEL": "jev-latest",
                   "TEXT_MODEL": "mercury"}


# ---------------------------------------------------------------- Jev answers

class Scripted(jevanswer.JevAnswerer):
    """A JevAnswerer whose model replies are given, not fetched."""

    def __init__(self, replies, **kw):
        super().__init__({"email": "avery.chen@example.com", "gpa": "3.8"}, **kw)
        self.replies, self.asked = list(replies), []

    def _ask(self, state, criteria, rules):
        self.asked.append((state, criteria))
        self.calls += 1
        choice, confidence = self.replies.pop(0)
        return {"choice": choice, "confidence": confidence}


class Claude:
    def __init__(self):
        self.fields = []

    def answer(self, field):
        self.fields.append(field["label"])
        return {"answer": "from claude", "confidence": "low"}


def test_an_option_answer_is_one_of_the_pages_options():
    jev = Scripted([("o1", 0.97)])
    reply = jev.answer({"label": "Are you Hispanic/Latino?",
                        "options": ["Yes", "No", "Decline"]})
    assert reply["answer"] == "No" and reply["engine"] == "jev"
    _, criteria = jev.asked[0]
    assert set(criteria.values()) >= {"Yes", "No", "Decline"} and "none" in criteria


def test_a_text_answer_is_one_of_the_applicants_facts():
    jev = Scripted([("gpa", 0.96)])
    assert jev.answer({"label": "GPA", "type": "text"})["answer"] == "3.8"


def test_a_confident_none_is_final_even_with_claude_behind():
    claude = Claude()
    jev = Scripted([("none", 0.98)], fallback=claude)
    assert jev.answer({"label": "Middle Name", "type": "text"}) is None
    assert claude.fields == []


def test_an_unsure_answer_goes_to_claude_not_onto_the_form():
    claude = Claude()
    jev = Scripted([("o0", 0.41)], fallback=claude)
    reply = jev.answer({"label": "Veteran Status", "options": ["A", "B"]})
    assert reply["answer"] == "from claude" and jev.fallbacks == 1
    assert Scripted([("o0", 0.41)]).answer(
        {"label": "Veteran Status", "options": ["A", "B"]}) is None


def test_essays_never_go_to_jev():
    claude = Claude()
    jev = Scripted([], fallback=claude)
    reply = jev.answer({"label": "Why do you want to work here?", "type": "textarea"})
    assert reply["answer"] == "from claude" and jev.asked == []
    assert Scripted([]).answer({"label": "Why us?", "kind": "textarea"}) is None


def test_an_api_failure_is_no_answer():
    class Down(jevanswer.JevAnswerer):
        def _ask(self, *a):
            raise RuntimeError("Model provider returned HTTP 503")
    assert Down({}).answer({"label": "GPA", "type": "text"}) is None


# --------------------------------------------------------------------- report

def _row(arm, form, wall, correct, total=4, **kw):
    score = {"correct": correct, "total": total, "accuracy": correct / total,
             "wrong": 0, "required_missed": total - correct}
    return dict({"arm": arm, "form": form, "wall_s": wall, "score": score,
                 "reached_final": True, "submitted": False}, **kw)


def test_report_takes_the_median_per_form_and_arm(tmp_path):
    rows = [_row("det", "gh", 3.0, 3), _row("det", "gh", 9.0, 4),
            _row("det", "gh", 4.0, 4), _row("jev", "gh", 1.0, 1),
            _row("det", "ashby", 2.0, 4),
            dict(_row("det", "gh", 99.0, 0), harness_error="boom")]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    table = report.summarize(report.load(str(path)))
    assert table[("gh", "det")]["runs"] == 3          # the crashed run is out
    assert table[("gh", "det")]["wall_median"] == 4.0
    assert table[("gh", "det")]["correct"] == pytest.approx(3.7, abs=0.05)
    assert table[("gh", "jev")]["accuracy"] == 0.25
    text = report.render(report.load(str(path)), report.load_all(str(path)))
    assert "across all 6 runs on file: 0." in text
    assert "1 run(s) crashed" in text


def test_a_submission_by_a_crashed_run_still_counts(tmp_path):
    """The run that sent an application and then fell over is out of the
    averages, never out of the submission count."""
    rows = [_row("det", "gh", 3.0, 4),
            dict(_row("jev", "gh", 1.0, 0), harness_error="boom", submitted=True),
            dict(_row("jev_oracle", "gh", 1.0, 4), submitted=True, actions=19)]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    every = report.load_all(str(path))
    assert report.submissions(every) == 2
    assert "across all 3 runs on file: 2." in report.render(
        report.load(str(path)), every)
