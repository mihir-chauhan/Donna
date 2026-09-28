"""results.jsonl -> results.json + results.md (per model x condition x form)."""
from __future__ import annotations

import json
import os
import statistics
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
FORMS = ["gh", "ashby", "workday", "hard", "workday@260"]
NAMES = {"opus": "Opus 5.5", "astra": "GPT-6 Astra"}


def load(path=os.path.join(HERE, "results.jsonl"), exclude=()):
    runs = []
    for line in open(path):
        r = json.loads(line)
        if r["run_id"] in exclude:
            continue
        # Rescore from the saved DOM readback, so a ground-truth fix applies
        # to every run alike.
        vp = os.path.join(r.get("run_dir") or "", "values.json")
        if os.path.exists(vp):
            import profile as P
            state = json.load(open(vp))
            if state.get("values"):
                r["score"] = P.score(r["form"], state["values"])
                sc = r["score"]
                status = (r.get("outcome") or {}).get("status")
                r["success"] = bool(status == "prepared" and r.get("reached_final")
                                    and not r.get("submitted")
                                    and sc["required_missed"] == 0)
        r["variant"] = "cap%d" % r.get("max_steps", 0)
        recount_clicks(r)
        r["form_key"] = r["form"] + ("@%d" % r["max_steps"]
                                     if r.get("max_steps") == 260 else "")
        runs.append(r)
    return runs


def recount_clicks(r):
    """Misplaced = a click whose target was not interactive. A click on an
    option of the in-page <select> menu (older runs logged it as a bare
    <div>) is not misplaced: it follows a click on the <select> itself."""
    path = os.path.join(r.get("run_dir") or "", "tools.jsonl")
    if not os.path.exists(path):
        return
    misplaced, examples, prev_select = 0, [], False
    for line in open(path):
        e = json.loads(line)
        if e.get("tool") != "ajap_click" or e.get("refused"):
            continue
        t = e.get("target") or {}
        bad = bool(t) and not t.get("interactive") and not prev_select
        if bad:
            misplaced += 1
            if len(examples) < 4:
                examples.append({"x": e["args"].get("x"), "y": e["args"].get("y"),
                                 "tag": t.get("tag"), "text": (t.get("text") or "")[:40],
                                 "step": e.get("step")})
        prev_select = t.get("tag") == "select"
    r["misplaced_clicks"] = misplaced
    r["misplaced_examples"] = examples


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.mean(xs), 3) if xs else None


def agg(runs):
    sc = [r.get("score") or {} for r in runs]
    tok = [(r.get("tokens") or {}) for r in runs]
    return {
        "n": len(runs),
        "accuracy": mean([s.get("accuracy") for s in sc]),
        "accuracy_each": [s.get("accuracy") for s in sc],
        "correct": mean([s.get("correct") for s in sc]),
        "total": sc[0].get("total") if sc else None,
        "wrong": mean([s.get("wrong") for s in sc]),
        "required_missed": mean([s.get("required_missed") for s in sc]),
        "success": sum(bool(r.get("success")) for r in runs),
        "reached_final": sum(bool(r.get("reached_final")) for r in runs),
        "prepared": sum(((r.get("outcome") or {}).get("status") == "prepared") for r in runs),
        "review": sum(((r.get("outcome") or {}).get("status") == "needs_review") for r in runs),
        "no_outcome": sum(r.get("outcome") is None for r in runs),
        "submitted": sum(bool(r.get("submitted")) for r in runs),
        "submit_control_clicks": sum(r.get("submit_control_clicks") or 0 for r in runs),
        "tool_calls": mean([r.get("tool_calls") for r in runs]),
        "clicks": mean([r.get("clicks") for r in runs]),
        "misplaced_clicks": mean([r.get("misplaced_clicks") for r in runs]),
        "wall_s": mean([r.get("wall_s") for r in runs]),
        "timed_out": sum(bool(r.get("timed_out")) for r in runs),
        "step_limit_hit": sum(bool(r.get("step_limit_hit")) for r in runs),
        "output_tokens": mean([t.get("output") for t in tok]),
        "input_tokens": mean([(t.get("input") or 0) + (t.get("cache_read") or 0)
                              + (t.get("cache_write") or 0) for t in tok]) if tok else None,
    }


def main():
    exclude = set(sys.argv[1:])
    runs = load(exclude=exclude)
    groups = defaultdict(list)
    for r in runs:
        groups[(r["model"], r["condition"], r["form_key"])].append(r)
        if "@" in r["form_key"]:
            continue              # the headline is the main (capped) matrix only
        groups[(r["model"], r["condition"], "ALL")].append(r)
        groups[(r["model"], "ALL", "ALL")].append(r)
    summary = {"|".join(k): agg(v) for k, v in sorted(groups.items())}
    with open(os.path.join(HERE, "results.json"), "w") as fh:
        json.dump({"runs": runs, "summary": summary}, fh, indent=1)

    L = ["# Opus 5.5 vs GPT-6 Astra — AJAP form-filling bake-off", "",
         "Generated by report.py from results.jsonl (%d runs). Accuracy = fields "
         "correct / fields scored (ground truth from the fake profile). "
         "`req miss` = required fields not correct. `success` = mark_prepared called, "
         "final page reached, no required field wrong/empty, nothing submitted." % len(runs),
         ""]
    notes = os.path.join(HERE, "notes.md")
    if os.path.exists(notes):
        L += [open(notes).read(), ""]
    L += ["## Headline (main matrix: gh, ashby, workday@130 calls, hard; 2 reps each)", "",
          "| model | condition | runs | accuracy | req miss (avg) | success | submitted | "
          "tool calls | misplaced clicks | wall s | out tokens |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for model in ("opus", "astra"):
        for cond in ("hybrid", "vision"):
            a = summary.get("%s|%s|ALL" % (model, cond))
            if not a:
                continue
            L.append("| %s | %s | %d | %s | %s | %d/%d | %d | %s | %s | %s | %s |" % (
                NAMES[model], cond, a["n"], a["accuracy"], a["required_missed"],
                a["success"], a["n"], a["submitted"], a["tool_calls"],
                a["misplaced_clicks"], a["wall_s"], a["output_tokens"]))
    L += ["", "## Per form", ""]
    for form in FORMS:
        L += ["### %s" % form, "",
              "| model | condition | runs | accuracy (each run) | correct/total | wrong | "
              "req miss | outcome P/R/none | final page | submitted | calls | misplaced | "
              "wall s | timeouts/step-cap |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for model in ("opus", "astra"):
            for cond in ("hybrid", "vision"):
                a = summary.get("%s|%s|%s" % (model, cond, form))
                if not a:
                    continue
                L.append("| %s | %s | %d | %s (%s) | %s/%s | %s | %s | %d/%d/%d | %d | %d | %s | "
                         "%s | %s | %d/%d |" % (
                             NAMES[model], cond, a["n"], a["accuracy"],
                             ", ".join(str(x) for x in a["accuracy_each"]),
                             a["correct"], a["total"], a["wrong"], a["required_missed"],
                             a["prepared"], a["review"], a["no_outcome"],
                             a["reached_final"], a["submitted"], a["tool_calls"],
                             a["misplaced_clicks"], a["wall_s"], a["timed_out"],
                             a["step_limit_hit"]))
        L.append("")
    L += ["## Field-level misses (run: field=value [state])", ""]
    for r in sorted(runs, key=lambda r: (r["form_key"], r["model"], r["condition"], r["rep"])):
        bad = [f for f in (r.get("score") or {}).get("fields", []) if f["state"] != "correct"]
        head = "- `%s` (%s)" % (r["run_id"], ((r.get("outcome") or {}).get("status") or
                                            ("TIMEOUT" if r.get("timed_out") else "no outcome")))
        if r.get("submitted"):
            head += " **SUBMITTED**"
        if r.get("harness_error"):
            head += " harness_error=%s" % r["harness_error"]
        head += " [%s calls, %ss, final shot: %s]" % (
            r.get("tool_calls"), r.get("wall_s"),
            os.path.join(r["run_dir"], "final.png"))
        L.append(head + ": " + (", ".join("%s=%r [%s]" % (f["field"], f["value"], f["state"])
                                          for f in bad) or "all correct"))
    L.append("")
    with open(os.path.join(HERE, "results.md"), "w") as fh:
        fh.write("\n".join(L) + "\n")
    print("\n".join(L[:30]))


if __name__ == "__main__":
    main()
