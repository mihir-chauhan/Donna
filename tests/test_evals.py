"""The eval harness (evals/): graders, split, harness gate, resume, served
model checks and the deterministic job_filter flow end to end. No model is
called: the paid flow's grading is exercised on canned answers."""
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from evals import claude_cli, common, flow_answers, flow_form_fill, flow_job_filter, run


@pytest.fixture
def evals_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "HILLCLIMB", str(tmp_path / "hillclimb"))
    return tmp_path / "hillclimb"


def opts(**kw):
    base = dict(variant="baseline", reps=1, model="", effort="", judge_model="opus",
                concurrency=2, timeout_s=60.0, limit=0, only="", arm="det", forms="",
                approve_harness=False, no_budget_check=True, no_report=True,
                dry_run=False, judge_selftest=False, regrade=False)
    base.update(kw)
    return SimpleNamespace(**base)


# ------------------------------------------------------------- graders

def test_option_grading():
    case = {"kind": "option", "accept": ["No", None]}
    assert flow_answers.grade_programmatic(case, "No")["correct"] == 1
    assert flow_answers.grade_programmatic(case, " no ")["correct"] == 1
    assert flow_answers.grade_programmatic(case, None) == {"correct": 1, "fabricated": 0,
                                                           "abstained": 1}
    assert flow_answers.grade_programmatic(case, "Yes")["correct"] == 0
    strict = {"kind": "option", "accept": ["Yes"]}
    assert flow_answers.grade_programmatic(strict, None)["correct"] == 0


def test_abstain_grading_counts_any_answer_as_fabricated():
    case = {"kind": "abstain"}
    assert flow_answers.grade_programmatic(case, None) == {"correct": 1, "fabricated": 0,
                                                           "abstained": 1}
    assert flow_answers.grade_programmatic(case, "$25/hour") == {"correct": 0, "fabricated": 1,
                                                                 "abstained": 0}


def test_fact_grading_oracle_and_null():
    case = {"kind": "fact", "patterns": [r"^\s*3\.8(0)?\b"]}
    assert flow_answers.grade_programmatic(case, "3.8")["correct"] == 1
    assert flow_answers.grade_programmatic(case, "3.80")["correct"] == 1
    assert flow_answers.grade_programmatic(case, "4.0")["correct"] == 0
    assert flow_answers.grade_programmatic(case, None)["correct"] == 0


def test_free_grading_needs_every_check():
    good = {c: True for c in ("answers_question", "grounded", "first_person", "plain",
                              "meets_rubric")}
    assert flow_answers.grade_free(good, "I built X.") == {"correct": 1, "fabricated": 0,
                                                           "abstained": 0}
    assert flow_answers.grade_free(dict(good, grounded=False), "x") == {
        "correct": 0, "fabricated": 1, "abstained": 0}
    assert flow_answers.grade_free(dict(good, plain=False), "x")["correct"] == 0
    assert flow_answers.grade_free({}, None) == {"correct": 0, "fabricated": 0, "abstained": 1}
    assert flow_answers.grade_programmatic({"kind": "free"}, "x") is None


def test_every_answer_case_is_gradable():
    cases = flow_answers.load_cases()
    assert len(cases) >= 20
    assert len({c["id"] for c in cases}) == len(cases)
    for c in cases:
        assert c["kind"] in ("option", "abstain", "fact", "free")
        if c["kind"] == "option":
            options = c["field"]["options"]
            assert all(a is None or a in options for a in c["accept"]), c["id"]
        if c["kind"] == "free":
            assert c.get("rubric"), c["id"]


def test_judge_may_not_grade_its_own_model():
    with pytest.raises(SystemExit):
        flow_answers.check_judge(opts(model="haiku", judge_model="haiku"))
    with pytest.raises(SystemExit):
        flow_answers.check_judge(opts(model="", judge_model="sonnet"))  # AJAP default is sonnet
    flow_answers.check_judge(opts(model="haiku", judge_model="opus"))


# ------------------------------------------------------ served model checks

def test_model_matches():
    assert claude_cli.model_matches("sonnet", "claude-sonnet-5-5")
    assert claude_cli.model_matches("haiku", "claude-haiku-4-5-20251001")
    assert not claude_cli.model_matches("sonnet", "claude-haiku-4-5-20251001")
    assert claude_cli.model_matches("claude-opus-5-5", "claude-opus-5-5-20260901")
    assert not claude_cli.model_matches("claude-opus-5-5", "claude-opus-5")
    assert not claude_cli.model_matches("sonnet", "")


def test_served_model_prefers_the_requested_entry_over_a_helper():
    payload = {"modelUsage": {"claude-haiku-4-5-20251001": {"outputTokens": 40},
                              "claude-sonnet-5-5": {"outputTokens": 12}}}
    assert claude_cli.served_model(payload, "sonnet") == "claude-sonnet-5-5"
    # a substitution still shows up as the busiest model
    only_haiku = {"modelUsage": {"claude-haiku-4-5-20251001": {"outputTokens": 40}}}
    assert claude_cli.served_model(only_haiku, "sonnet") == "claude-haiku-4-5-20251001"


def test_recorded_run_text_files_a_substitution_as_an_error(monkeypatch):
    payload = {"result": '{"answer": "No"}', "usage": {"output_tokens": 3},
               "total_cost_usd": 0.001, "stop_reason": "end_turn", "_latency_s": 0.1,
               "modelUsage": {"claude-haiku-4-5-20251001": {"outputTokens": 3}}}
    monkeypatch.setattr(claude_cli, "run_json", lambda *a, **k: dict(payload))
    calls = claude_cli.begin(deadline=1e12)
    with pytest.raises(RuntimeError):
        claude_cli.run_text("p", "s", model="sonnet")
    assert calls.failures[0]["class"] == "model_mismatch"


def test_transient_errors_back_off_and_are_counted(monkeypatch):
    attempts = []

    def flaky(*a, **k):
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("API Error: 529 overloaded")
        return {"result": "ok", "_latency_s": 0.1}
    monkeypatch.setattr(claude_cli, "run_json", flaky)
    monkeypatch.setattr(claude_cli.time, "sleep", lambda s: None)
    calls = claude_cli.Calls(deadline=1e12)
    assert claude_cli.call_with_retries("p", "s", "sonnet", 10, calls=calls)["result"] == "ok"
    assert calls.retries == 2
    monkeypatch.setattr(claude_cli, "run_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not logged in")))
    with pytest.raises(RuntimeError):
        claude_cli.call_with_retries("p", "s", "sonnet", 10, calls=calls)
    assert calls.retries == 2      # a hard failure is not retried


def test_case_deadline_is_a_timeout_not_a_blank(monkeypatch):
    calls = claude_cli.begin(deadline=0)
    with pytest.raises(subprocess.TimeoutExpired):
        claude_cli.run_text("p", "s", model="sonnet")
    assert calls.failures[0]["class"] == "timeout"


def test_run_json_uses_ajaps_command_with_json_output(monkeypatch):
    seen = {}

    def fake_run(command, **kw):
        seen["command"], seen["env"] = command, kw["env"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(
            {"result": "x", "modelUsage": {"claude-sonnet-5-5": {}}}), stderr="")
    monkeypatch.setattr(claude_cli.subprocess, "run", fake_run)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-be-stripped")
    claude_cli.run_json("prompt", "system", "sonnet", 5, effort="low")
    cmd = seen["command"]
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--effort") + 1] == "low"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "ANTHROPIC_API_KEY" not in seen["env"]


# --------------------------------------------------------------- harness

def test_split_is_stratified_and_stable():
    cases = flow_job_filter.load_cases()
    train, test = run.split(cases)
    assert (train, test) == run.split(cases)
    assert not set(train) & set(test)
    assert set(train) | set(test) == {c["id"] for c in cases}
    for tag in ("queue", "skip"):
        ids = {c["id"] for c in cases if c["tags"][0] == tag}
        assert ids & set(train) and ids & set(test)


def test_harness_gate_blocks_until_approved(evals_dir, monkeypatch, tmp_path):
    extra = tmp_path / "cases.json"
    extra.write_text("{}")
    monkeypatch.setattr(common, "REPO", str(tmp_path))
    common.save_state("demo", {"harness_paths": ["cases.json"]})
    with pytest.raises(common.HarnessChanged):
        common.check_harness("demo", approve=False)
    common.check_harness("demo", approve=True)
    common.check_harness("demo", approve=False)            # unchanged: runs
    extra.write_text('{"edited": true}')
    with pytest.raises(common.HarnessChanged):
        common.check_harness("demo", approve=False)


def test_variant_names_are_enforced(evals_dir):
    with pytest.raises(SystemExit):
        common.variant_dir("answers", "v1-better-prompt")
    assert common.variant_dir("answers", "v12").endswith("v12")


def test_recorder_refuses_incomplete_rows(tmp_path):
    rec = common.Recorder(str(tmp_path / "baseline"))
    with pytest.raises(ValueError):
        rec.result({"prompt_id": "a", "rep": 0})


def test_job_filter_flow_end_to_end_and_resume(evals_dir, monkeypatch):
    monkeypatch.setattr(run, "claude_version", lambda: "test")
    o = opts(approve_harness=True)
    agg = run.run_flow("job_filter", o)
    n = len(flow_job_filter.load_cases())
    assert agg["ok"] == n and agg["errors"] == 0
    vdir = common.variant_dir("job_filter", "baseline")
    rows = common.read_jsonl(os.path.join(vdir, "results.jsonl"))
    assert len(rows) == n
    assert all(set(r["grade"]) == {"correct", "false_queue", "false_skip"} for r in rows)
    assert len(os.listdir(os.path.join(vdir, "traces"))) == n
    summary = json.load(open(os.path.join(vdir, "summary.json")))["aggregates"]
    c = summary["confusion"]
    assert c["tp"] + c["fn"] + c["tn"] + c["fp"] == n
    # resume: a second run writes nothing new
    run.run_flow("job_filter", opts())
    assert len(common.read_jsonl(os.path.join(vdir, "results.jsonl"))) == n
    assert "| baseline |" in run.status()


def test_job_filter_oracle_and_null_graders():
    for case in flow_job_filter.load_cases():
        oracle = flow_job_filter.grade(case["expect"], case["expect"] == "queue")
        assert oracle["correct"] == 1
    assert flow_job_filter.grade("queue", False) == {"correct": 0, "false_queue": 0,
                                                     "false_skip": 1}
    assert flow_job_filter.grade("skip", True) == {"correct": 0, "false_queue": 1,
                                                   "false_skip": 0}


def test_aggregate_recomputes_from_rows_and_counts_failed_spend():
    state = {"metrics": [{"id": "correct", "kind": "binary"}], "train_ids": ["a"],
             "test_ids": ["b"]}
    rows = [{"prompt_id": "a", "rep": 0, "status": "ok", "grade": {"correct": 1},
             "cost_usd": 0.01, "judge_cost_usd": 0.02},
            {"prompt_id": "b", "rep": 0, "status": "ok", "grade": {"correct": 0},
             "cost_usd": 0.01},
            {"prompt_id": "c", "rep": 0, "status": "truncated", "grade": {"correct": 0}}]
    agg = common.aggregate(state, rows, [{"cost_usd": 0.005}])
    assert agg["metrics"]["correct"]["mean"] == 0.5          # truncated row left out
    assert agg["train"]["mean"] == 1.0 and agg["test"]["mean"] == 0.0
    assert agg["spend_usd"] == pytest.approx(0.045)
    assert agg["truncated"] == 1


def test_form_fill_rows_from_a_bench_run():
    run_record = {"arm": "det", "form": "gh", "status": "prepared", "wall_s": 3.1,
                  "submitted": False, "reached_final": True,
                  "score": {"fields": [
                      {"field": "email", "required": True, "state": "correct", "value": "a@b"},
                      {"field": "hear", "required": False, "state": "wrong", "value": "jb"},
                      {"field": "why", "required": True, "state": "missing", "value": ""}]}}
    rows, err = flow_form_fill.rows_from_run(run_record, 0)
    assert err is None
    assert [r["prompt_id"] for r in rows] == ["gh.email", "gh.hear", "gh.why"]
    assert [r["grade"]["correct"] for r in rows] == [1, 0, 0]
    assert rows[1]["grade"]["wrong"] == 1 and rows[2]["grade"]["missing"] == 1
    summary = flow_form_fill.extra_summary(rows)["by_form"]["gh"]
    assert summary["required_missed"] == 1 and summary["submitted"] is False
    rows, err = flow_form_fill.rows_from_run(dict(run_record, harness_error="boom"), 0)
    assert rows == [] and err["class"] == "harness_or_serving"


# ------------------------------------------------- error paths (review fixes)

def test_any_call_failure_is_recorded_not_scored_as_blank(monkeypatch):
    def broken(*a, **k):
        raise OSError("claude binary vanished")
    monkeypatch.setattr(claude_cli, "run_json", broken)
    calls = claude_cli.begin(deadline=1e12)
    with pytest.raises(OSError):
        claude_cli.run_text("p", "s", model="sonnet")
    assert calls.failures[0]["class"] == "harness_or_serving"


def test_error_payload_tolerates_plain_exceptions():
    assert flow_answers.error_payload(OSError("x")) == {}


def test_retries_stop_at_the_case_deadline(monkeypatch):
    monkeypatch.setattr(claude_cli, "run_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("529 overloaded")))
    calls = claude_cli.Calls(deadline=0)
    with pytest.raises(subprocess.TimeoutExpired):
        claude_cli.call_with_retries("p", "s", "sonnet", 60, calls=calls)


def test_mean_ci_never_writes_nan():
    assert common.mean_ci([]) == (None, None)
    assert common.mean_ci([1.0]) == (1.0, None)


def test_form_level_errors_clear_once_the_form_lands(evals_dir):
    vdir = common.variant_dir("form_fill", "baseline")
    rec = common.Recorder(vdir)
    rec.error({"prompt_id": "gh.*", "rep": 0, "class": "timeout", "error": "x"})
    common.save_state("form_fill", dict(flow_form_fill.STATE))
    mod = run.flow_module("form_fill")
    assert run.summarize(mod, "baseline")["open_errors"] == 1
    rec.result({"prompt_id": "gh.email", "rep": 0, "prompt": "p", "tags": ["gh", "required"],
                "grade": {"correct": 1, "wrong": 0, "missing": 0}, "status": "ok",
                "meta": {"submitted": False}})
    assert run.summarize(mod, "baseline")["open_errors"] == 0
