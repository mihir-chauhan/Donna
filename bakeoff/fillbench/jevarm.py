"""browser-use/jev-ultrafast on the same mock forms.

jev-ultrafast's own Agent, model contract, snapshot.js and executor run
unmodified. Two things are swapped underneath it:

  * its browser transport. Upstream attaches to the Chrome you are using
    through Browser Harness; here `jev_ultrafast.browser.cdp` is pointed at the
    benchmark's own headless tab instead.
  * a submit guard. Before any click is executed its label goes through AJAP's
    own flow.classify; a click on the final Submit ends the run instead. The
    model is told not to submit, and this makes sure of it.

Real runs need TYPESAFE_API_KEY (the Jev choice model). What gets typed comes
from TEXT_MODEL_API_KEY's small text model when that is set (upstream's
arrangement); without it, from a second Jev question that picks one of the
applicant's own facts for the field (`jev_fact_text`) — nothing is generated,
so nothing can be invented. `oracle=True` replaces both with a policy that
already knows the answers and takes `latency_ms` to "decide": the loop's
floor, for the field types it can drive.
"""
from __future__ import annotations

import json
import os
import time

from . import applicant
from .applicant import P
from .cdp import READBACK_JS, Chrome

JEV_INPUT_USD_PER_MTOK = 0.042      # TypeSafe's published price; output is free

GOAL = """Fill in this job application for the applicant described below, one field at a time.
If the page is a job posting, open its application form first. Work through every page of the
form with Next / Continue. Leave file uploads alone. Answer only from the applicant's facts;
leave a question blank if the facts do not answer it. Tick required consent boxes; do not opt in
to marketing. NEVER press the final Submit button: choose DONE as soon as every field you can
answer is filled and the final Submit is on screen.

Applicant facts:
%s

Resume:
%s"""

# What the oracle types or picks, by form-control name. Only plain inputs,
# native selects and checkboxes: the widgets a DOM loop can drive directly.
ORACLE = {
    "gh": {"first_name": "Avery", "last_name": "Chen",
           "email": "avery.chen@example.com", "phone": "2125550142",
           "linkedin": "https://www.linkedin.com/in/averychen-dev",
           "website": "https://averychen.example.com",
           "why": "I want to build reliable production software and robotics systems.",
           "work_auth": "1", "sponsorship": "0", "hear": "li", "gender": "2",
           "hispanic": "2", "race": "2", "veteran": "1", "disability": "2",
           "privacy_consent": True},
    "ashby": {"first_name": "Avery", "last_name": "Chen",
              "email": "avery.chen@example.com"},
}

# Facts a text box can be answered with, beyond the flat profile: AJAP keeps
# jobs and education as structured entries (asset/profile.json).
EXTRA_FACTS = {
    "job_title": "Software Engineering Intern", "job_company": "Contoso Analytics",
    "job_location": "Remote", "job_start": "05/2026", "job_end": "08/2026",
    "education_start": "08/2023", "education_end": "05/2027",
    "graduation_year": "2027", "field_of_study": "Computer Science",
    "phone_digits": "2125550142",
}

FACT_RULES = """Choose the applicant fact whose value should be typed into the selected form field.
Go by the field's label. Choose none when no listed fact answers the
field: never pick a loosely related fact just to fill the box."""


def jev_fact_text(context):
    """jev-ultrafast's field_text contract, answered by a Jev choice."""
    from jev_ultrafast.model import post_json, validate_choice
    facts = {k: str(v) for k, v in {**P.PROFILE, **EXTRA_FACTS}.items()
             if k not in ("consents", "signature")}
    criteria = dict(facts, none="No listed fact answers this field")
    started = time.perf_counter()
    result = post_json("https://api.typesafe.ai/v1/systemone",
                       os.environ["TYPESAFE_API_KEY"], {
        "model": os.environ.get("TYPESAFE_MODEL", "jev-latest"),
        # The field alone: with the whole page as state Jev answered "none"
        # for a box plainly labelled Email.
        "state": {"form_field_to_fill": context["field"]},
        "questions": {"fact": {"type": "choice", "criteria": criteria,
                               "instructions": FACT_RULES}}})
    answer = validate_choice(result["answers"].get("fact", {}), criteria)
    if answer["choice"] == "none":
        raise ValueError("No applicant fact answers %r; nothing typed."
                         % (context["field"].get("label"),))
    return facts[answer["choice"]], {
        "model": result["model"] + " (fact choice)", "fact": answer["choice"],
        "confidence": answer["confidence"], "usage": result.get("usage", {}),
        "latency_ms": round((time.perf_counter() - started) * 1000)}


NODES_JS = """JSON.stringify([...(window.__jevFast ? window.__jevFast.nodes : [])].map(([id, e]) =>
  [id, {name: e.name || '', type: e.type || '', tag: e.tagName, value: 'value' in e ? String(e.value) : '',
        checked: !!e.checked}]))"""


class _Stopped(Exception):
    pass


def is_submit_click(action: dict) -> bool:
    """Whether executing this jev action would press the form's final Submit,
    by AJAP's own reading of the label (flow.classify's "stop"). jev lists an
    editable control a second time as "Open <label>"; the prefix is not part
    of the page's label. Clicks are the only way jev's executor can send a
    form: typing inserts text and never presses Enter."""
    from ajap import flow
    if action.get("kind") != "click":
        return False
    label = str(action.get("label") or "")
    if label.startswith("Open "):
        label = label[len("Open "):]
    return flow.classify(label) == "stop"


def _oracle_choose(cdp, flavor, latency_ms, text_ms, log):
    from ajap import flow
    want = ORACLE.get(flavor, {})

    def choose(state, goal, history):
        started = time.perf_counter()
        if latency_ms:
            time.sleep(latency_ms / 1000.0)
        nodes = dict(json.loads(cdp.evaluate(NODES_JS) or "[]"))
        pick = None
        for action in state["actions"]:
            info = nodes.get(action.get("node"))
            if not info or info["name"] not in want:
                continue
            target = want[info["name"]]
            kind = action["kind"]
            if target is True:
                if kind == "click" and info["type"] == "checkbox" and not info["checked"]:
                    pick = action
            elif kind == "select":
                if action["value"] == target and info["value"] != target:
                    pick = action
            elif kind == "fill" and info["value"] != target:
                pick = action
            if pick:
                break
        if pick is None:
            scroll = next((a for a in state["actions"] if a["id"] == "scroll_down"), None)
            opens = [a for a in state["actions"] if a["kind"] == "click"
                     and (flow.classify(a["label"]) == "open"
                          or (flow.plain(a["label"]) == "application"
                              and a.get("selected") != "true"))]
            nothing = not any(nodes.get(a.get("node"), {}).get("name") in want
                              for a in state["actions"])
            if opens and nothing and not scroll:
                pick = opens[0]
            elif scroll:
                pick = scroll
        choice = pick["id"] if pick else "DONE"
        operation = {"click": "CLICK", "fill": "TYPE_TEXT", "select": "SELECT",
                     "scroll": "SCROLL_DOWN"}.get(pick["kind"], "DONE") if pick else "DONE"
        log["pending"] = (want.get(nodes.get(pick.get("node"), {}).get("name"))
                          if pick and pick["kind"] == "fill" else None)
        return {"choice": choice, "operation": operation, "target": None,
                "confidence": 1.0, "probabilities": {choice: 1.0},
                "operation_probabilities": {}, "target_probabilities": {},
                "target_confidence": None, "raw_answers": {}, "model": "oracle",
                "usage": {}, "request": {},
                "latency_ms": round((time.perf_counter() - started) * 1000)}

    def field_text(context):
        if text_ms:
            time.sleep(text_ms / 1000.0)
        return str(log["pending"]), {"model": "oracle", "latency_ms": round(text_ms),
                                     "usage": {}}

    return choose, field_text


def run_jev(ats, flavor: str, job: str, who: str, oracle: bool = False,
            latency_ms: float = 0.0, text_ms: float = 0.0,
            max_steps: int = 150) -> dict:
    if not oracle and not os.environ.get("TYPESAFE_API_KEY"):
        raise RuntimeError("no TYPESAFE_API_KEY: the jev arm cannot run "
                           "(use the jev_oracle arm for the loop's floor)")
    from ajap import flow
    import jev_ultrafast.agent as jagent
    import jev_ultrafast.browser as jbrowser

    listing = ats.listing(flavor, job)
    chrome = None
    out = {"oracle": oracle, "oracle_latency_ms": latency_ms if oracle else None,
           "oracle_text_ms": text_ms if oracle else None}
    saved = {k: getattr(jbrowser, k) for k in ("cdp", "ensure_daemon")}
    saved_agent = {k: getattr(jagent, k) for k in ("choose", "field_text", "MAX_STEPS")}
    agent = None
    try:
        chrome = Chrome(who)
        cdp = chrome.connect()

        def shim(method, session_id=None, **params):
            if method == "Target.createTarget":
                return {"targetId": "fillbench"}
            if method == "Target.attachToTarget":
                return {"sessionId": "fillbench"}
            if method == "Target.closeTarget":
                return {}
            return cdp.send(method, params, timeout=30.0)

        jbrowser.cdp = shim
        jbrowser.ensure_daemon = lambda: None
        jagent.MAX_STEPS = max_steps
        log = {}
        if oracle:
            jagent.choose, jagent.field_text = _oracle_choose(
                cdp, flavor, latency_ms, text_ms, log)
        elif not os.environ.get("TEXT_MODEL_API_KEY"):
            jagent.field_text = jev_fact_text
            out["text_helper"] = "jev fact choice"

        blocked_submit = []
        real_act = jbrowser.Browser.act

        def guarded_act(self, action, page, text=None):
            if is_submit_click(action):
                blocked_submit.append(action["label"])
                raise _Stopped(action["label"])
            return real_act(self, action, page, text=text)

        jbrowser.Browser.act = guarded_act
        try:
            agent = jagent.Agent(listing["url"], GOAL % (applicant.GOAL_FACTS, P.RESUME_TEXT))
            state = agent.state
            started = time.perf_counter()
            error = ""
            try:
                for state in agent.run():
                    pass
            except _Stopped:
                error = "stopped at the final Submit (guard)"
            except Exception as e:
                error = repr(e)[:300]
            out["wall_s"] = round(time.perf_counter() - started, 3)
        finally:
            jbrowser.Browser.act = real_act
        final = agent.state
        status = final["status"]
        out["status"] = ("prepared" if status == "done" or blocked_submit
                         else "blocked" if status == "blocked" else status)
        out["reason"] = error
        out["blocked_submit_clicks"] = blocked_submit
        decisions, history = final["decisions"], final["history"]
        out["decisions"] = len(decisions)
        out["actions"] = len(history)
        out["text_calls"] = len(final["text_calls"])
        lat = sorted(d["latency_ms"] for d in decisions) or [0]
        out["decision_ms_median"] = lat[len(lat) // 2]
        out["decision_ms_total"] = sum(lat)
        out["text_ms_total"] = sum(t.get("latency_ms", 0) for t in final["text_calls"])
        tokens_in = sum((d.get("usage") or {}).get("input_tokens", 0) for d in decisions)
        tokens_in += sum((t.get("usage") or {}).get("input_tokens", 0)
                         for t in final["text_calls"] if "fact" in t)
        out["typed"] = [{"field": t.get("field"), "value": (t.get("value") or "")[:60],
                         "fact": t.get("fact")} for t in final["text_calls"]]
        out["trace"] = [{"op": h["operation"], "action": h["action"][:70],
                         "p": round(h["probability"], 2), "ms": h["latency_ms"],
                         "changed": h["page_changed"]} for h in history]
        out["jev_input_tokens"] = tokens_in
        out["jev_cost_usd"] = round(tokens_in / 1e6 * JEV_INPUT_USD_PER_MTOK, 6)
        out["text_cost_usd"] = round(sum(
            float((t.get("usage") or {}).get("cost") or 0) for t in final["text_calls"]), 6)
        out["by_operation"] = {}
        for h in history:
            out["by_operation"][h["operation"]] = out["by_operation"].get(h["operation"], 0) + 1
        out["cdp_calls"] = cdp.calls
        time.sleep(0.3)
        out["state"] = json.loads(cdp.evaluate(READBACK_JS) or "{}")
    finally:
        for k, v in saved.items():
            setattr(jbrowser, k, v)
        for k, v in saved_agent.items():
            setattr(jagent, k, v)
        if chrome is not None:
            chrome.stop()
    return out
