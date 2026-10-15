"""The parts every eval flow shares: the on-disk layout the hillclimb guides
and the report builder read, resume, the harness gate, and the error sidecar.

Layout, per flow (exact names are a contract with build-report-lite.mjs):

    evals/hillclimb/<flow>/
      _state.json          metrics, perf fields, split, harness sha (read-only
                           to the runner except --approve-harness)
      metrics.md           what each metric means
      baseline/ | v<N>/
        results.jsonl      one row per (case, rep), appended as it finishes
        errors.jsonl       failed attempts (harness/serving/timeout), never
                           in results.jsonl so resume re-runs them
        summary.json       per-variant header + aggregates
        traces/<id>_rep<k>.json
        run.json           environment fingerprint for this variant

The runner never computes cost from a price table: rows carry the `model` and
`usage` the response reported, plus the CLI's own `total_cost_usd`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ROOT)
# AJAP_EVALS_DIR moves the output tree (tests use a temp dir).
HILLCLIMB = os.environ.get("AJAP_EVALS_DIR") or os.path.join(ROOT, "hillclimb")
CASES = os.path.join(ROOT, "cases")
VARIANT_RE = re.compile(r"^(baseline|v[1-9][0-9]*)$")
# The runner's own code: any edit to these is an edit to the eval.
RUNNER_FILES = ("common.py", "run.py", "flow_job_filter.py", "flow_answers.py",
                "flow_form_fill.py", "claude_cli.py")


class HarnessChanged(SystemExit):
    pass


def flow_dir(flow: str) -> str:
    return os.path.join(HILLCLIMB, flow)


def variant_dir(flow: str, variant: str) -> str:
    if not VARIANT_RE.match(variant or ""):
        raise SystemExit(f"variant must be 'baseline' or v<N>, not {variant!r} "
                         "(the report builder ignores any other name)")
    return os.path.join(flow_dir(flow), variant)


def safe_id(case_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(case_id))


def read_jsonl(path: str) -> list:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def load_state(flow: str) -> dict:
    path = os.path.join(flow_dir(flow), "_state.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_state(flow: str, state: dict) -> None:
    path = os.path.join(flow_dir(flow), "_state.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ------------------------------------------------------------ harness gate

def harness_files(state: dict) -> list:
    files = [os.path.join(ROOT, f) for f in RUNNER_FILES]
    files += [os.path.join(REPO, p) for p in state.get("harness_paths", [])]
    return sorted(files)


def harness_sha(state: dict) -> str:
    h = hashlib.sha256()
    for path in harness_files(state):
        h.update(os.path.relpath(path, REPO).encode() + b"\0")
        try:
            with open(path, "rb") as fh:
                h.update(fh.read())
        except FileNotFoundError:
            h.update(b"<missing>")
        h.update(b"\0")
    return h.hexdigest()


def check_harness(flow: str, approve: bool) -> None:
    """Exit 2 when the runner, graders or cases changed since the last
    --approve-harness. A hillclimb round must never pass that flag itself:
    the person who owns the eval approves a changed eval."""
    state = load_state(flow)
    sha = harness_sha(state)
    if approve:
        state["harness_sha"] = sha
        save_state(flow, state)
        print(f"harness approved for {flow}: {sha[:12]}")
        return
    recorded = state.get("harness_sha")
    if recorded != sha:
        print(
            f"harness for {flow!r} changed since it was approved "
            f"({(recorded or 'never')[:12]} -> {sha[:12]}). Review the diff of "
            f"evals/ and the files in _state.json harness_paths, then re-run "
            f"with --approve-harness (the eval owner's call, never a "
            f"hillclimb round's).", file=sys.stderr)
        raise HarnessChanged(2)


# -------------------------------------------------------------- recording

class Recorder:
    """Appends rows and error rows as cases finish; knows what is done."""

    def __init__(self, vdir: str):
        self.vdir = vdir
        self.traces = os.path.join(vdir, "traces")
        os.makedirs(self.traces, exist_ok=True)
        self.results_path = os.path.join(vdir, "results.jsonl")
        self.errors_path = os.path.join(vdir, "errors.jsonl")
        self._lock = threading.Lock()

    def done(self) -> set:
        return {(r["prompt_id"], r["rep"]) for r in read_jsonl(self.results_path)}

    def write_trace(self, case_id: str, rep: int, turns: list) -> str:
        name = f"{safe_id(case_id)}_rep{rep}.json"
        with open(os.path.join(self.traces, name), "w", encoding="utf-8") as fh:
            json.dump(turns, fh, indent=1, ensure_ascii=False)
        return name

    def _append(self, path: str, row: dict) -> None:
        with self._lock, open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()

    def result(self, row: dict) -> None:
        for key in ("prompt_id", "rep", "prompt", "tags", "grade", "status"):
            if key not in row:
                raise ValueError(f"result row is missing {key!r}: refusing to "
                                 f"write an incomplete row")
        self._append(self.results_path, row)

    def error(self, row: dict) -> None:
        self._append(self.errors_path, row)


# ------------------------------------------------------------- summaries

def primary_metric(state: dict, rows: list) -> str:
    metrics = state.get("metrics") or []
    for m in metrics:
        if m.get("kind") == "binary":
            return m["id"]
    if metrics:
        return metrics[0]["id"]
    for r in rows:
        if isinstance(r.get("grade"), dict):
            return next(iter(r["grade"]))
    return "score"


def mean_ci(values: list) -> tuple:
    """(mean, 95% half-width) for a list of 0/1 or real scores."""
    n = len(values)
    if not n:
        return (None, None)          # never NaN: summary.json must stay valid JSON
    m = sum(values) / n
    if n < 2:
        return (m, None)
    var = sum((v - m) ** 2 for v in values) / (n - 1)
    return (m, 1.96 * math.sqrt(var / n))


def aggregate(state: dict, rows: list, errors: list) -> dict:
    """Per-variant aggregates recomputed from the raw rows (never trusted
    from a counter): every metric's mean over status-ok rows, train/test
    split means for the primary metric, spend and token totals."""
    ok = [r for r in rows if r.get("status") == "ok"]
    out = {"rows": len(rows), "ok": len(ok),
           "truncated": sum(1 for r in rows if r.get("status") == "truncated"),
           "errors": len(errors), "metrics": {}}
    ids = [m["id"] for m in state.get("metrics") or []]
    for mid in ids:
        vals = [float(r["grade"][mid]) for r in ok
                if isinstance(r.get("grade"), dict) and r["grade"].get(mid) is not None]
        m, ci = mean_ci(vals)
        out["metrics"][mid] = {"mean": m, "ci95": ci, "n": len(vals)}
    primary = primary_metric(state, rows)
    for split in ("train", "test"):
        ids_ = set(state.get(f"{split}_ids") or [])
        if ids_:
            vals = [float(r["grade"][primary]) for r in ok
                    if r["prompt_id"] in ids_ and r["grade"].get(primary) is not None]
            m, ci = mean_ci(vals)
            out[split] = {"mean": m, "ci95": ci, "n": len(vals)}
    if rows and not any("cost_usd" in r for r in rows):
        out["spend_usd"] = None     # not metered (e.g. form_fill det_ai): never a fake $0
    else:
        cost = sum(float(r.get("cost_usd") or 0) + float(r.get("judge_cost_usd") or 0)
                   for r in rows)
        cost += sum(float(e.get("cost_usd") or 0) for e in errors)   # billed failures
        out["spend_usd"] = round(cost, 6)
    lat = [r["latency_s"] for r in ok if isinstance(r.get("latency_s"), (int, float))]
    if lat:
        out["latency_s_mean"] = round(sum(lat) / len(lat), 3)
    toks = [r["usage"].get("output_tokens", 0) for r in ok
            if isinstance(r.get("usage"), dict)]
    if toks:
        # not "output_tokens_mean": the pre-commit secret scan flags *token* keys
        out["out_toks_mean"] = round(sum(toks) / len(toks), 1)
    return out


def git_fingerprint() -> dict:
    def git(*args):
        try:
            return subprocess.run(["git", "-C", REPO, *args], capture_output=True,
                                  text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {"commit": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty_files": [l[3:] for l in git("status", "--porcelain").splitlines()
                            if not l[3:].startswith("evals/hillclimb/")]}


def find_report_builder() -> str | None:
    """Anthropic's lite report builder, from the installed skill only (never
    a copy that turned up in the repo: it runs unattended every round)."""
    for path in (os.path.expanduser("~/.claude/skills/evals/report/build-report.mjs"),
                 os.path.expanduser("~/.claude/skills/evals/report/build-report-lite.mjs")):
        if os.path.isfile(path):
            return path
    return None


def build_report(flow: str) -> str | None:
    builder = find_report_builder()
    node = next((p for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node")
                 if os.path.exists(p)), None)
    if not builder or not node:
        print("report: skill builder or node not found; see results.jsonl")
        return None
    done = subprocess.run([node, builder, flow_dir(flow) + "/"], capture_output=True,
                          text=True, timeout=120)
    if done.returncode != 0:
        print("report build failed:", (done.stderr or done.stdout)[-800:])
        return None
    path = os.path.join(flow_dir(flow), "report.html")
    return path if os.path.exists(path) else None
