"""job_filter: does ajap.filters.matches queue the listings Alex wants and
skip the rest? Deterministic, no model calls, $0 per run.

Positives are listings to queue, negatives listings to skip, so the grade
carries the confusion-matrix cells and the summary reports precision, recall
and specificity next to accuracy (a filter that "wins" on accuracy by
skipping more would show up as lost recall).
"""
from __future__ import annotations

import json
import os

from ajap import filters
from ajap.config import AppConfig

from . import common

NAME = "job_filter"
PAID = False
CASES_FILE = os.path.join(common.CASES, "job_filter.json")

STATE = {
    "goal": {"target": "correct", "direction": "higher", "hold": []},
    "metrics": [
        {"id": "correct", "kind": "binary", "label": "Correct"},
        {"id": "false_queue", "kind": "binary", "label": "Wrong queue", "better": "lower"},
        {"id": "false_skip", "kind": "binary", "label": "Wrong skip", "better": "lower"},
    ],
    "perf_fields": [],
    "harness_paths": ["evals/cases/job_filter.json"],
}

METRICS_MD = """# job_filter metrics

Each case is one listing run through `ajap.filters.matches(listing, cfg, profile)`
with the filter settings pinned in `evals/cases/job_filter.json` (an example filter config). Labels say what Alex wants, written by hand.

- **correct**: the filter's queue/skip decision equals the label.
- **false_queue**: a listing that should be skipped was queued (wasted application).
- **false_skip**: a listing that should be queued was skipped (missed opportunity).

`summary.json` adds precision / recall (on "queue") and specificity (on "skip").
"""


def _load() -> dict:
    with open(CASES_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def load_cases() -> list:
    data = _load()
    return [dict(c, prompt=json.dumps(c["listing"], ensure_ascii=False))
            for c in data["cases"]]


def _config(overrides: dict) -> AppConfig:
    cfg = AppConfig()
    for key, value in overrides.items():
        if not hasattr(cfg, key):
            raise KeyError(f"job_filter config key {key!r} is not an AppConfig field")
        setattr(cfg, key, value)
    return cfg


def grade(expect: str, queued: bool) -> dict:
    want = expect == "queue"
    return {"correct": int(queued == want),
            "false_queue": int(queued and not want),
            "false_skip": int(want and not queued)}


def run_case(case: dict, rep: int, opts) -> tuple:
    data = _load()
    cfg = _config(data["config"])
    queued, reason = filters.matches(case["listing"], cfg, data["profile"])
    decision = "queue" if queued else "skip"
    row = {"grade": grade(case["expect"], queued),
           "explanation": {"correct": f"filter: {decision} ({reason}); label: {case['expect']}"},
           "status": "ok", "stop_reason": "deterministic", "model": "ajap.filters",
           "cost_usd": 0.0,
           "meta": {"decision": decision, "reason": reason, "expect": case["expect"]}}
    trace = [{"role": "system", "content": "ajap.filters.matches with config: "
              + json.dumps(data["config"])},
             {"role": "user", "content": case["prompt"]},
             {"role": "assistant", "content": f"{decision}: {reason}"}]
    return row, trace


def extra_summary(rows: list) -> dict:
    ok = [r for r in rows if r.get("status") == "ok"]
    tp = sum(1 for r in ok if r["meta"]["expect"] == "queue" and r["meta"]["decision"] == "queue")
    fn = sum(1 for r in ok if r["meta"]["expect"] == "queue" and r["meta"]["decision"] == "skip")
    tn = sum(1 for r in ok if r["meta"]["expect"] == "skip" and r["meta"]["decision"] == "skip")
    fp = sum(1 for r in ok if r["meta"]["expect"] == "skip" and r["meta"]["decision"] == "queue")
    div = lambda a, b: round(a / b, 4) if b else None
    return {"confusion": {"tp": tp, "fn": fn, "tn": tn, "fp": fp},
            "precision": div(tp, tp + fp), "recall": div(tp, tp + fn),
            "specificity": div(tn, tn + fp)}
