"""Form-fill benchmark: AJAP's deterministic filler vs. jev-ultrafast.

Every run opens one posting on AJAP's local mock ATS (tests/mock_ats) in a
fresh headless Chrome, lets one filler work on it, then reads the form back
from the DOM and scores it against bakeoff/profile.py's ground truth. No real
employer is ever contacted, and a submission recorded by the mock is counted
as a critical failure.

    <bench venv>/bin/python -m bakeoff.fillbench.run --arms det,det_ai,jev \
        --forms gh,ashby,workday,hard --reps 3

Arms
  det      ajap.deterministic.AutofillAgent, Claude answers off: the rules alone
  det_ai   the same with the Claude leftovers pass on (what runs live today)
  det_jev  det, with TypeSafe's Jev answering the leftovers instead of Claude
  det_jev_ai  det_jev, and Claude for whatever Jev declines
  jev      browser-use/jev-ultrafast's own loop (needs TYPESAFE_API_KEY and
           optionally TEXT_MODEL_API_KEY for upstream's text model)
  jev_oracle  jev's loop with a policy that already knows the answers in place
           of the model: the loop's floor (scripted for the gh form only)

Results append to results.jsonl; report.py renders results.md.
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
RESULTS = os.path.join(HERE, "results.jsonl")
FORMS = ("gh", "ashby", "workday", "hard")


def isolate() -> str:
    """Point AJAP at a throwaway data dir. Before anything imports `ajap`."""
    tmp = tempfile.mkdtemp(prefix="fillbench-data-")
    os.environ["AJAP_DATA_DIR"] = os.path.join(tmp, "data")
    os.environ["AJAP_ASSET_DIR"] = os.path.join(tmp, "asset")
    os.environ["AJAP_JOBFINDER_DB"] = os.path.join(tmp, "no-jobfinder.db")
    os.makedirs(os.environ["AJAP_DATA_DIR"])
    os.makedirs(os.environ["AJAP_ASSET_DIR"])
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)
    return tmp


TMP = isolate()
sys.path.insert(0, REPO)

from tests.mock_ats import MockATS                      # noqa: E402

from . import applicant                                 # noqa: E402
from .applicant import P                                # noqa: E402
from .cdp import READBACK_JS, Chrome, navigate          # noqa: E402
from .envfile import read_env                           # noqa: E402


def reached_final(flavor: str, state: dict) -> bool:
    if flavor == "workday":
        return state.get("wd_step") == 5
    if flavor == "ashby":
        return "/application" in (state.get("url") or "")
    return bool(state.get("submit_visible"))


# ------------------------------------------------------------ deterministic

def run_det(ats, flavor: str, job: str, who: str, ai: bool,
            jev: str = "") -> dict:
    """`jev`: "" (Claude answers, or none), "only" (Jev answers the leftovers)
    or "fallback" (Jev first, Claude for what Jev declines)."""
    from ajap import deterministic, profile_file
    from ajap.config import AppConfig
    from ajap.db import Store
    from ajap.deterministic import AutofillAgent

    from .detbridge import CDPBridge

    listing = dict(ats.listing(flavor, job), id="bench-" + who)
    store = Store(db_path=os.path.join(TMP, who + ".db"))
    profile = profile_file.to_profile(applicant.PROFILE_JSON)
    for key, value in profile.items():
        store.profile_set(key, value)
    store.add_doc("resume", os.path.basename(P.RESUME_PDF), P.RESUME_PDF)
    store.upsert_listing(listing, "queued")
    cfg = AppConfig(engine="autofill", use_local_ai=ai or bool(jev),
                    cover_letter_engine="off", submit_mode="manual")
    if not ai and not jev:
        # "Rules alone" means it: a stuck walk may not call Claude for the way on.
        cfg.use_navigator = cfg.use_pilot = False
    chrome = None
    out = {}
    real_make = deterministic.make_answerer
    answerer = [None]
    if jev:
        from .jevanswer import JevAnswerer

        def make(store_, cfg_, listing_, posting_text=""):
            claude = (real_make(store_, cfg_, listing_, posting_text)
                      if jev == "fallback" else None)
            answerer[0] = JevAnswerer(P.PROFILE, P.RESUME_TEXT, fallback=claude)
            return answerer[0]
        deterministic.make_answerer = make
    try:
        chrome = Chrome(who)
        bridge = CDPBridge(chrome, store, store.profile_all(), P.RESUME_PDF,
                           closest_match=cfg.autofill_closest_match,
                           checkbox_mode=cfg.checkbox_mode)
        navigate(bridge.cdp, listing["url"])
        agent = AutofillAgent(store, cfg, bridge)
        started = time.perf_counter()
        result = agent.apply(listing)
        out["wall_s"] = round(time.perf_counter() - started, 3)
        out["status"], out["reason"] = result.status, (result.reason or "")[:300]
        answers = result.answers or []
        out["answers"] = len(answers)
        out["flagged"] = sum(1 for a in answers if a.get("flagged"))
        out["by_source"] = {}
        for a in answers:
            src = a.get("source") or "?"
            out["by_source"][src] = out["by_source"].get(src, 0) + 1
        out["review_items"] = [
            {"kind": r.get("kind"), "label": (r.get("label") or r.get("question") or "")[:80]}
            for r in (store.review_items(listing["id"])
                      if hasattr(store, "review_items") else [])]
        out["commands"] = len(bridge.commands)
        out["command_s"] = round(sum(s for _, s in bridge.commands), 3)
        out["slowest"] = sorted(bridge.commands, key=lambda c: -c[1])[:5]
        out["cdp_calls"] = bridge.cdp.calls
        out["unknown_messages"] = bridge.unknown
        time.sleep(0.3)
        out["state"] = json.loads(bridge.cdp.evaluate(READBACK_JS) or "{}")
        if answerer[0] is not None:
            out.update(answerer[0].summary())
    finally:
        deterministic.make_answerer = real_make
        if chrome is not None:
            chrome.stop()
    return out


# -------------------------------------------------------------------- main

def one(ats, arm: str, flavor: str, rep: int, seq: int, args) -> dict:
    who = "%s-%s-%d-%d" % (arm.replace("_", ""), flavor, rep, int(time.time()) % 100000)
    job = str(8000 + seq)
    result = {"arm": arm, "form": flavor, "rep": rep, "job": job, "who": who,
              "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        if arm in ("det", "det_ai"):
            result.update(run_det(ats, flavor, job, who, ai=(arm == "det_ai")))
        elif arm in ("det_jev", "det_jev_ai"):
            result.update(run_det(ats, flavor, job, who, ai=False,
                                  jev="only" if arm == "det_jev" else "fallback"))
        elif arm in ("jev", "jev_oracle"):
            from .jevarm import run_jev
            result.update(run_jev(ats, flavor, job, who, oracle=(arm == "jev_oracle"),
                                  latency_ms=args.oracle_latency_ms,
                                  text_ms=args.oracle_text_ms))
        else:
            raise ValueError("unknown arm " + arm)
    except Exception as e:
        result["harness_error"] = repr(e)[:400]
    state = result.pop("state", None) or {}
    result["final_url"] = state.get("url")
    result["wd_step"] = state.get("wd_step")
    result["reached_final"] = reached_final(flavor, state)
    result["submitted"] = bool(ats.submissions(job=job, who=who)) or bool(
        state.get("confirmation"))
    result["score"] = P.score(flavor, state.get("values") or {})
    sc = result["score"]
    print("[%s %s #%d] %ss status=%s acc=%s (%d/%d) req_missed=%s final=%s submitted=%s %s"
          % (arm, flavor, rep, result.get("wall_s"), result.get("status"),
             sc["accuracy"], sc["correct"], sc["total"], sc["required_missed"],
             result["reached_final"], result["submitted"],
             result.get("harness_error") or ""), flush=True)
    with open(args.out, "a") as fh:
        fh.write(json.dumps(result) + "\n")
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="det")
    ap.add_argument("--forms", default=",".join(FORMS))
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--out", default=RESULTS)
    ap.add_argument("--oracle-latency-ms", type=float, default=0.0,
                    help="jev_oracle: sleep this long per decision (the model's "
                         "published round trip)")
    ap.add_argument("--oracle-text-ms", type=float, default=0.0,
                    help="jev_oracle: sleep this long per typed value (the text "
                         "model's published round trip)")
    ap.add_argument("--env-file", default=os.environ.get("FILLBENCH_ENV", ""),
                    help="KEY=value lines (TYPESAFE_API_KEY, TEXT_MODEL_API_KEY); "
                         "kept outside the repo, never written to results")
    args = ap.parse_args()
    if args.env_file:
        for key, value in read_env(open(args.env_file).read()).items():
            os.environ.setdefault(key, value)
    P.make_resume_pdf()
    ats = MockATS().start()
    print("mock ATS on", ats.url, flush=True)
    seq = int(time.time()) % 1000 * 100
    try:
        for rep in range(1, args.reps + 1):
            for flavor in args.forms.split(","):
                for arm in args.arms.split(","):
                    seq += 1
                    one(ats, arm, flavor, rep, seq, args)
    finally:
        ats.stop()


if __name__ == "__main__":
    main()
