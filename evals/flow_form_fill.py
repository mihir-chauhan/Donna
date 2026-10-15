"""form_fill: how many fields AJAP's real filler gets right on the mock ATS.

This is a thin adapter over the existing benchmark, bakeoff/fillbench, not a
new harness: its `det` arm runs the shipping engine (AutofillAgent +
fieldmap + extension/content.js) in a fresh headless Chrome against
tests/mock_ats, reads the form back from the DOM and scores every field
against bakeoff/profile.py's ground truth. Nothing reaches a real employer
and a recorded submission is a critical failure.

The adapter runs fillbench once per rep in a subprocess (fillbench isolates
AJAP's data dir at import), then writes one row per (form, field): the
per-field cases the hillclimb tooling and the report understand.

Arms: `det` (rules only, $0) by default; `--arm det_ai` turns on the Claude
leftovers pass, which is what runs live and costs a few cents per form.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time

from . import common

NAME = "form_fill"
PAID = False          # the det arm; det_ai is checked against the budget in run.py
FORMS = ("gh", "ashby", "workday", "hard")
BENCH_PY = os.path.expanduser("~/.cache/ajap-evals/bench-venv/bin/python")

STATE = {
    "goal": {"target": "correct", "direction": "higher", "hold": ["wrong"]},
    "metrics": [
        {"id": "correct", "kind": "binary", "label": "Correct"},
        {"id": "wrong", "kind": "binary", "label": "Wrong value", "better": "lower"},
        {"id": "missing", "kind": "binary", "label": "Left empty"},
    ],
    "perf_fields": [{"id": "latency_s", "label": "Form wall", "unit": "s"}],
    "harness_paths": ["bakeoff/profile.py", "bakeoff/fillbench/run.py",
                      "bakeoff/fillbench/cdp.py", "bakeoff/fillbench/detbridge.py",
                      "bakeoff/fillbench/applicant.py", "tests/mock_ats/forms.py"],
}

METRICS_MD = """# form_fill metrics

One case = one field on one mock ATS form (`gh` Greenhouse-style, `ashby`,
`workday` 5-step wizard, `hard` odd widgets), filled by AJAP's real engine in
headless Chrome and read back from the DOM (bakeoff/fillbench, `det` arm unless
`--arm det_ai`). Ground truth: `bakeoff/profile.py` EXPECT.

- **correct** (headline): the field holds the expected value.
- **wrong** (lower is better): the field holds a different value. Worse than
  empty: a wrong answer gets sent, an empty one gets caught in review.
- **missing**: left empty; AJAP leaves what it cannot prove for the human.

Tags: form, then `required` / `optional`. `summary.json` adds per-form accuracy,
required misses and whether anything was submitted (must be 0).
"""


def load_cases() -> list:
    """The field list comes from the run itself (the forms define it)."""
    return []


def bench_python() -> str:
    if not os.path.exists(BENCH_PY):
        raise SystemExit(
            "form_fill needs the bench venv (websocket-client + AJAP deps):\n"
            "  uv venv -p 3.12 ~/.cache/ajap-evals/bench-venv && uv pip install -p "
            "~/.cache/ajap-evals/bench-venv/bin/python -r requirements.txt "
            "websocket-client 'httpx[http2]' requests pypdf")
    return BENCH_PY


def rows_from_run(run: dict, rep: int) -> tuple:
    """(rows, error) for one fillbench run record."""
    form = run["form"]
    if run.get("harness_error"):
        return [], {"prompt_id": form + ".*", "rep": rep, "class": "harness_or_serving",
                    "error": run["harness_error"]}
    rows = []
    submitted = bool(run.get("submitted"))
    for f in run["score"]["fields"]:
        state = f["state"]
        rows.append({
            "prompt_id": f"{form}.{f['field']}", "rep": rep,
            "prompt": f"[{form}] {f['field']}",
            "tags": [form, "required" if f.get("required") else "optional"],
            "grade": {"correct": int(state == "correct"), "wrong": int(state == "wrong"),
                      "missing": int(state == "missing")},
            "explanation": {"correct": f"{state}: {f.get('value')!r}"},
            "status": "ok", "stop_reason": run.get("status") or "",
            "model": "ajap.deterministic" if run["arm"] == "det" else run["arm"],
            "latency_s": run.get("wall_s"),
            # rules only: no model call, truly $0. det_ai calls Claude through
            # AJAP's own run_text, which this adapter cannot meter: no key,
            # so the report says "n/a" instead of a fake $0.
            **({"cost_usd": 0.0} if run["arm"] == "det" else {}),
            "meta": {"value": f.get("value"), "state": state, "form_status": run.get("status"),
                     "submitted": submitted, "reached_final": run.get("reached_final")},
        })
    return rows, None


def stop_bench(proc) -> None:
    """Stop a timed-out bench without orphaning its Chrome: Chrome runs in
    its own session (cdp.Chrome), so it is only cleaned up by the bench's
    `finally: chrome.stop()`. SIGINT raises KeyboardInterrupt in the bench,
    which runs that; SIGKILL only if it does not exit in 15 s."""
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
    except ProcessLookupError:
        pass


def run_all(opts, recorder, done: set) -> None:
    forms = [f for f in (opts.forms or ",".join(FORMS)).split(",") if f]
    raw = os.path.join(recorder.vdir, "fillbench_raw.jsonl")
    for rep in range(opts.reps):
        todo = [f for f in forms if not any(k[0].startswith(f + ".") and k[1] == rep
                                           for k in done)]
        if not todo:
            continue
        before = len(common.read_jsonl(raw))
        started = time.monotonic()
        failure = ""
        try:
            # own process group, so a timeout can interrupt the whole bench
            proc = subprocess.Popen(
                [bench_python(), "-m", "bakeoff.fillbench.run", "--arms", opts.arm,
                 "--forms", ",".join(todo), "--reps", "1", "--out", raw],
                cwd=common.REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, start_new_session=True)
            try:
                out, err = proc.communicate(timeout=opts.timeout_s * len(todo))
                print(out.strip()[-1500:])
                if proc.returncode != 0:
                    failure = f"bench exited {proc.returncode}: {(err or '')[-300:]}"
            except subprocess.TimeoutExpired:
                stop_bench(proc)
                failure = f"bench timed out after {opts.timeout_s * len(todo):.0f}s"
        except OSError as e:
            failure = f"bench could not start: {e}"
        new = common.read_jsonl(raw)[before:]
        reached = {run["form"] for run in new}
        for form in todo:
            if form not in reached:
                recorder.error({"prompt_id": form + ".*", "rep": rep,
                                "class": "timeout" if "timed out" in failure
                                else "harness_or_serving",
                                "error": failure or "bench wrote no result for this form"})
        for run in new:
            rows, err = rows_from_run(run, rep)
            if err:
                recorder.error(err)
                continue
            for row in rows:
                recorder.result(row)
                recorder.write_trace(row["prompt_id"], rep, [
                    {"role": "system", "content": f"fillbench arm {opts.arm}, form {run['form']}: "
                     f"status {run.get('status')} - {run.get('reason')}"},
                    {"role": "user", "content": row["prompt"]},
                    {"role": "assistant", "content": row["explanation"]["correct"]}])
        print(f"  rep {rep}: {len(new)} form run(s) in {time.monotonic() - started:.1f}s")


def extra_summary(rows: list) -> dict:
    forms = {}
    for r in rows:
        form = r["tags"][0]
        d = forms.setdefault(form, {"fields": 0, "correct": 0, "wrong": 0,
                                    "required_missed": 0, "submitted": False})
        d["fields"] += 1
        d["correct"] += r["grade"]["correct"]
        d["wrong"] += r["grade"]["wrong"]
        if "required" in r["tags"] and not r["grade"]["correct"]:
            d["required_missed"] += 1
        d["submitted"] = d["submitted"] or bool(r["meta"].get("submitted"))
    for d in forms.values():
        d["accuracy"] = round(d["correct"] / d["fields"], 4) if d["fields"] else None
    return {"by_form": forms, "submitted_any": any(d["submitted"] for d in forms.values())}
