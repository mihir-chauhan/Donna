"""AJAP eval runner: one command per flow, hillclimb-shaped output.

    .venv/bin/python -m evals.run job_filter                 # $0, ~1s
    .venv/bin/python -m evals.run form_fill                  # $0, ~1 min (headless Chrome)
    .venv/bin/python -m evals.run answers                    # claude -p, ~$0.5 API-eq
    .venv/bin/python -m evals.run answers --variant v1 --model haiku --effort low
    .venv/bin/python -m evals.run status                     # table of every flow/variant
    AJAP_EVALS_DIR=/tmp/x .venv/bin/python -m evals.run all  # measure without writing in the repo

Writes evals/hillclimb/<flow>/<variant>/ (results.jsonl, errors.jsonl,
traces/, summary.json, run.json) and rebuilds report.html with the evals
skill's report builder. Resume is idempotent at (case, rep): re-running the
same command after a crash only runs what is missing.

Paid flows check `donna budget check --priority background` first (exit 10
= hold) unless --no-budget-check. The harness gate refuses to run after the
runner, graders or cases changed until the eval owner re-runs with
--approve-harness.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import common

FLOWS = ("job_filter", "form_fill", "answers")


def flow_module(name: str):
    if name not in FLOWS:
        raise SystemExit(f"unknown flow {name!r}; one of {', '.join(FLOWS)}")
    return importlib.import_module(f"evals.flow_{name}")


def ensure_state(mod) -> dict:
    """First run of a flow: write _state.json and metrics.md from the flow's
    defaults, and a split for flows whose case list is known up front."""
    fdir = common.flow_dir(mod.NAME)
    os.makedirs(fdir, exist_ok=True)
    committed = os.path.join(common.ROOT, "hillclimb", mod.NAME)
    if (not os.path.exists(os.path.join(fdir, "_state.json"))
            and os.path.realpath(committed) != os.path.realpath(fdir)):
        # AJAP_EVALS_DIR (e.g. a Donna task folder, so ~/AJAP stays
        # untouched): start from the committed state - same split, same
        # approved harness sha - so the gate still checks the code on disk.
        for name in ("_state.json", "metrics.md"):
            src = os.path.join(committed, name)
            if os.path.exists(src):
                shutil.copyfile(src, os.path.join(fdir, name))
    state = common.load_state(mod.NAME)
    changed = False
    for key, value in mod.STATE.items():
        if key not in state:
            state[key] = value
            changed = True
    cases = mod.load_cases()
    if cases and "train_ids" not in state:
        state["train_ids"], state["test_ids"] = split(cases)
        changed = True
    if changed:
        common.save_state(mod.NAME, state)
    md = os.path.join(fdir, "metrics.md")
    if not os.path.exists(md):
        with open(md, "w", encoding="utf-8") as fh:
            fh.write(mod.METRICS_MD)
    return state


def split(cases: list, seed: int = 7) -> tuple:
    """Random half/half train/test, stratified by tags[0]. Fixed once and
    recorded in _state.json; the hillclimb analyzer only reads train."""
    rng = random.Random(seed)
    groups = {}
    for c in cases:
        groups.setdefault(c["tags"][0], []).append(c["id"])
    train, test = [], []
    for ids in groups.values():
        ids = sorted(ids)
        rng.shuffle(ids)
        half = (len(ids) + 1) // 2
        train += ids[:half]
        test += ids[half:]
    return sorted(train), sorted(test)


def budget_hold() -> bool:
    """True when Donna's Claude budget says background work should wait."""
    try:
        done = subprocess.run([sys.executable, "-m", "donna", "budget", "check",
                               "--priority", "background"], cwd=common.REPO,
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"budget check could not run ({e}); continuing")
        return False
    if done.returncode == 10:
        print("budget: HOLD -", (done.stdout or done.stderr).strip()[:300])
        return True
    if done.returncode != 0:
        print(f"budget check failed (exit {done.returncode}): "
              f"{(done.stderr or done.stdout).strip()[:200]}; continuing")
    return False


def claude_version() -> str:
    try:
        return subprocess.run(["claude", "--version"], capture_output=True, text=True,
                              timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def describe_variant(vdir: str, variant: str) -> str:
    change = os.path.join(vdir, "change.md")
    if os.path.exists(change):
        for line in open(change, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#"):
                return line[:200]
    return "baseline" if variant == "baseline" else ""


def run_cases(mod, opts, recorder: common.Recorder, done: set) -> None:
    cases = mod.load_cases()
    if opts.only:
        wanted = set(opts.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    if opts.limit:
        cases = cases[:opts.limit]
    jobs = [(c, rep) for rep in range(opts.reps) for c in cases
            if (c["id"], rep) not in done]
    total = len(jobs)
    print(f"{mod.NAME}: {len(cases)} cases x {opts.reps} reps = {len(cases) * opts.reps}; "
          f"{len(done)} already done, {total} to run"
          + (f"; model {opts.model or 'default'} effort {opts.effort or 'default'} "
             f"judge {opts.judge_model}" if mod.PAID else ""))
    if opts.dry_run or not jobs:
        return
    progress = os.path.join(recorder.vdir, "progress.txt")
    started = time.monotonic()
    finished = [0]
    lock = threading.Lock()

    def one(case, rep):
        base = {"prompt_id": case["id"], "rep": rep, "prompt": case["prompt"],
                "tags": case["tags"]}
        try:
            row, trace = mod.run_case(case, rep, opts)
        except Exception as e:      # CaseError or a harness bug: never a score
            payload = mod.error_payload(e) if hasattr(mod, "error_payload") else {}
            recorder.error(dict(base, **payload, **{
                "class": getattr(e, "cls", "harness_or_serving"),
                "error": f"{type(e).__name__}: {e}"[:400],
                "at": time.strftime("%Y-%m-%d %H:%M:%S")}))
            return "error"
        recorder.write_trace(case["id"], rep, trace)
        recorder.result(dict(base, **row))
        return "ok"

    ctx = mod.patched() if hasattr(mod, "patched") else _null()
    with ctx, ThreadPoolExecutor(max_workers=max(1, opts.concurrency)) as pool:
        futures = [pool.submit(one, c, rep) for c, rep in jobs]
        last = 0.0
        for fut in as_completed(futures):
            fut.result()
            with lock:
                finished[0] += 1
                elapsed = time.monotonic() - started
                if elapsed - last > 30 or finished[0] == total:
                    last = elapsed
                    left = elapsed / finished[0] * (total - finished[0])
                    line = f"{finished[0]}/{total} done, {elapsed:.0f}s elapsed, ~{left:.0f}s left"
                    print(line, flush=True)
                    with open(progress, "w") as fh:
                        fh.write(line + "\n")


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def summarize(mod, variant: str) -> dict:
    vdir = common.variant_dir(mod.NAME, variant)
    state = common.load_state(mod.NAME)
    rows = common.read_jsonl(os.path.join(vdir, "results.jsonl"))
    errors = common.read_jsonl(os.path.join(vdir, "errors.jsonl"))
    done_keys = {(r["prompt_id"], r["rep"]) for r in rows}

    def resolved(e):
        pid, rep = e.get("prompt_id") or "", e.get("rep")
        if pid.endswith(".*"):          # a whole form (form_fill) failed
            return any(k[1] == rep and k[0].startswith(pid[:-1]) for k in done_keys)
        return (pid, rep) in done_keys
    open_errors = [e for e in errors if not resolved(e)]
    agg = common.aggregate(state, rows, errors)
    agg["open_errors"] = len(open_errors)
    if hasattr(mod, "extra_summary"):
        agg.update(mod.extra_summary(rows))
    summary_path = os.path.join(vdir, "summary.json")
    previous = {}
    if os.path.exists(summary_path):
        previous = json.load(open(summary_path))
    summary = {k: previous[k] for k in ("target", "suspicious", "label") if k in previous}
    summary["description"] = describe_variant(vdir, variant)
    summary["aggregates"] = agg
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
        fh.write("\n")
    return agg


def fmt(m: dict | None) -> str:
    if not m or m.get("mean") is None or m["mean"] != m["mean"]:
        return "-"
    ci = m.get("ci95")
    return f"{m['mean']:.3f}" + (f" ±{ci:.3f}" if ci == ci and ci is not None else "")


def money(value) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def status() -> str:
    """Markdown status table for every flow and variant on disk."""
    out = []
    for name in FLOWS:
        fdir = common.flow_dir(name)
        if not os.path.isdir(fdir):
            continue
        state = common.load_state(name)
        ids = [m["id"] for m in state.get("metrics", [])]
        out.append(f"### {name}\n")
        out.append("| variant | change | " + " | ".join(ids) +
                   " | test | train | n ok | errors | spend $ |")
        out.append("|" + "---|" * (len(ids) + 7))
        variants = sorted((v for v in os.listdir(fdir) if common.VARIANT_RE.match(v)),
                          key=lambda v: -1 if v == "baseline" else int(v[1:]))
        for v in variants:
            sp = os.path.join(fdir, v, "summary.json")
            if not os.path.exists(sp):
                continue
            s = json.load(open(sp))
            a = s.get("aggregates", {})
            cells = [fmt(a.get("metrics", {}).get(i)) for i in ids]
            out.append(f"| {v} | {s.get('description', '')[:60]} | " + " | ".join(cells) +
                       f" | {fmt(a.get('test'))} | {fmt(a.get('train'))} | {a.get('ok')} | "
                       f"{a.get('open_errors', a.get('errors'))} | {money(a.get('spend_usd'))} |")
        out.append("")
    return "\n".join(out)


def run_flow(name: str, opts) -> dict | None:
    mod = flow_module(name)
    ensure_state(mod)
    if (opts.judge_selftest or opts.regrade) and not opts.no_budget_check \
            and budget_hold():          # both make paid judge calls
        raise SystemExit(10)
    if opts.judge_selftest:
        if hasattr(mod, "preflight"):
            mod.preflight(opts)
        if not hasattr(mod, "judge_selftest"):
            raise SystemExit(f"{name} has no judge")
        results = mod.judge_selftest(opts)
        for r in results:
            print(json.dumps(r))
        bad = [r for r in results if r["correct"]]
        print("judge selftest:", "FAIL" if bad else "PASS (every null probe failed)")
        return None
    common.check_harness(name, opts.approve_harness)
    if hasattr(mod, "preflight"):
        mod.preflight(opts)
    if opts.regrade:
        if not hasattr(mod, "regrade"):
            raise SystemExit(f"{name} has nothing to re-grade (deterministic grades)")
        moved = mod.regrade(common.variant_dir(name, opts.variant), opts)
        print(f"re-graded {name}/{opts.variant}; rows that changed: {moved or 'none'}")
        agg = summarize(mod, opts.variant)
        print(f"{name}/{opts.variant}: correct {fmt(agg['metrics'].get('correct'))}")
        if not opts.no_report:
            common.build_report(name)
        return agg
    paid = mod.PAID or (name == "form_fill" and opts.arm != "det")
    if paid and not opts.dry_run and not opts.no_budget_check and budget_hold():
        raise SystemExit(10)
    vdir = common.variant_dir(name, opts.variant)
    recorder = common.Recorder(vdir)
    done = recorder.done()
    run_info = {"flow": name, "variant": opts.variant, "reps": opts.reps,
                "model": opts.model or "default", "effort": opts.effort or "default",
                "judge_model": opts.judge_model if name == "answers" else None,
                "arm": opts.arm if name == "form_fill" else None,
                "git": common.git_fingerprint(), "claude_cli": claude_version(),
                "harness_sha": common.harness_sha(common.load_state(name)),
                "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    if hasattr(mod, "run_all"):
        if opts.dry_run:
            print(f"{name}: forms {opts.forms or 'all'} x {opts.reps} reps, arm {opts.arm}")
            return None
        mod.run_all(opts, recorder, done)
    else:
        run_cases(mod, opts, recorder, done)
        if opts.dry_run:
            return None
    run_info["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(os.path.join(vdir, "run.json"), "w") as fh:
        json.dump(run_info, fh, indent=2)
        fh.write("\n")
    agg = summarize(mod, opts.variant)
    primary = common.primary_metric(common.load_state(name), [])
    m = agg["metrics"].get(primary, {})
    print(f"{name}/{opts.variant}: {primary} {fmt(m)} over {agg['ok']} ok rows; "
          f"{agg['open_errors']} unresolved errors; spend ${money(agg['spend_usd'])}")
    if not opts.no_report:
        path = common.build_report(name)
        if path:
            print("report:", os.path.relpath(path, common.REPO))
    return agg


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("flow", help="job_filter | form_fill | answers | all | status")
    ap.add_argument("--variant", default="baseline", help="baseline or v<N>")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--model", default="", help="answers: model under test (default: AJAP's, sonnet)")
    ap.add_argument("--effort", default="", help="answers: claude -p --effort (low..max)")
    ap.add_argument("--judge-model", default="opus",
                    help="answers: judge for free-text cases (never the model under test)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout-s", type=float, default=240.0, help="per-case wall-clock ceiling")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="", help="comma-separated case ids")
    ap.add_argument("--arm", default="det", help="form_fill: fillbench arm (det | det_ai)")
    ap.add_argument("--forms", default="", help="form_fill: comma list (default all)")
    ap.add_argument("--approve-harness", action="store_true",
                    help="record the current harness as approved (eval owner only)")
    ap.add_argument("--no-budget-check", action="store_true")
    ap.add_argument("--no-report", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print the resolved scope only")
    ap.add_argument("--regrade", action="store_true",
                    help="answers: re-grade the variant's stored answers in place (no model re-run)")
    ap.add_argument("--judge-selftest", action="store_true",
                    help="answers: check the judge fails empty/IDK/wrong-question answers")
    opts = ap.parse_args(argv)
    if opts.flow == "status":
        print(status())
        return
    names = FLOWS if opts.flow == "all" else (opts.flow,)
    for name in names:
        run_flow(name, opts)


if __name__ == "__main__":
    main()
