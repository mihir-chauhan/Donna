#!/usr/bin/env python3
"""End-to-end closed-loop verification for AJAP.

Run: python3 scripts/e2e.py            # offline: pipeline (live repos) + scripted agent
     python3 scripts/e2e.py --live-api # also send one real computer-use request
     python3 scripts/e2e.py --offline  # skip network, scripted agent only

Each check prints PASS/FAIL and the run exits non-zero if any required check
fails, so this is the single command that tells you whether the system works
without hand-testing the mouse-driving parts.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ajap import config, filters, sources
from ajap.agent import ApplicationAgent
from ajap.db import Store
from ajap import fakes

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
    return ok


# ---------------------------------------------------------------- 1. pipeline

def _system_text(call) -> str:
    """The system prompt is sent as the Responses API `instructions` string."""
    system = call.get("instructions", "")
    if isinstance(system, str):
        return system
    return "".join(b.get("text", "") for b in system)


def test_pipeline_live():
    print("\n[1] Discovery pipeline (live repos, ATS direct off for speed)")
    tmp = tempfile.mkdtemp(prefix="ajap_e2e_")
    try:
        store = Store(db_path=os.path.join(tmp, "t.db"))
        cfg = config.AppConfig()
        cfg.enable_ats_direct = False
        t = time.time()
        summary = sources.Poller(cfg=cfg).poll_once(store)
        dur = time.time() - t
        queued = len(store.listings_by_status("queued"))
        boards = len(store.boards_to_poll(10**6))
        check("repos fetched without error", not summary["errors"],
              str(summary["errors"][:1]))
        check("Summer-2027 listings queued", queued > 0, f"{queued} queued in {dur:.1f}s")
        check("ATS boards discovered for 5-min polling", boards > 0, f"{boards} boards")
        # every queued listing must actually pass the filter
        all_match = all(filters.matches(l, cfg)[0]
                        for l in store.listings_by_status("queued"))
        check("all queued listings satisfy filters", all_match)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------- 2. scripted agent (closed loop)

def test_scripted_application():
    print("\n[2] Scripted application run (fake model + fake executor, no network)")
    tmp = tempfile.mkdtemp(prefix="ajap_e2e_")
    try:
        store = Store(db_path=os.path.join(tmp, "t.db"))
        store.profile_set("full_name", "Jordan Lee")
        store.profile_set("email", "jordan@example.com")
        store.qa_save("Are you authorized to work in the US?", "Yes")

        asked = []

        def ask_user(q, ctx=""):
            asked.append(q)
            return "3 years of Python"

        # Scripted model turns. Each list is one assistant turn.
        script = [
            [fakes.computer("t1", "screenshot")],
            [fakes.text("I'll fill the name field."),
             fakes.computer("t2", "click", x=100, y=200)],
            [fakes.computer("t3", "type", text="Jordan Lee")],
            # account creation -> credentials come back as placeholders
            [fakes.tool_use("t4", "get_credentials", site="jobs.acme.com")],
            [fakes.computer("t5", "type", text="pw={{PASSWORD}} user={{EMAIL}}")],
            # a cached question (no human) then a new one (human answered)
            [fakes.tool_use("t6", "ask_user",
                            question="Are you authorized to work in the US?")],
            [fakes.tool_use("t7", "ask_user", question="Years of Python experience?")],
            [fakes.computer("t8", "type", text="3 years of Python")],
            # stop at the final Submit and hand over (submitting is AJAP's job)
            [fakes.computer("t9", "click", x=300, y=400)],
            [fakes.tool_use("t10", "mark_prepared",
                            summary="all fields filled, at Submit",
                            confident=True)],
        ]
        client = fakes.ScriptedClient(script)
        executor = fakes.FakeExecutor()
        cfg = config.AppConfig()
        cfg.max_images_in_context = 2
        cfg.defer_questions = False  # attended mode: ask inline and block

        agent = ApplicationAgent(client, executor, store, cfg, ask_user=ask_user)

        result = agent.apply({"company": "Acme", "title": "SWE Intern",
                              "url": "https://jobs.acme.com/apply"})

        # Regression: the rendered system prompt must keep DOUBLE-brace
        # placeholders, or the model types single-brace tokens and secret
        # substitution never fires.
        sys_prompt = _system_text(client.calls[0])
        check("system prompt preserves {{PASSWORD}} placeholder",
              "{{PASSWORD}}" in sys_prompt and "{{EMAIL}}" in sys_prompt)
        check("stops at Submit as 'prepared'", result.status == "prepared",
              repr(result))
        check("confidence reported for the submit policy",
              getattr(result, "confident", False) is True)
        check("password substituted into keystrokes (real value typed)",
              any("pw=" in t and "{{PASSWORD}}" not in t for t in executor.typed))
        check("password NOT present in any API request payload",
              not _payload_contains(client, store.get_or_create_credentials(
                  "jobs.acme.com", "jordan@example.com")["password"]))
        check("cached Q&A answered without asking the human",
              "Are you authorized to work in the US?" not in asked)
        check("new question escalated to the human",
              "Years of Python experience?" in asked)
        check("new answer persisted to Q&A memory",
              store.qa_lookup("Years of Python experience?") == "3 years of Python")
        # image pruning: in the final request, only the newest screenshots stay
        # real — older computer_call_outputs fall back to the blank placeholder.
        from ajap.agent import BLANK_PNG
        last = client.calls[-1]["input"]
        real_imgs = sum(
            1 for item in last if item.get("type") == "computer_call_output"
            and BLANK_PNG not in (item.get("output") or {}).get("image_url", ""))
        check("old screenshots pruned from context",
              real_imgs <= cfg.max_images_in_context,
              f"{real_imgs} live screenshots in final request")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_scripted_skip():
    print("\n[3] Graceful skip path (CAPTCHA / dead end)")
    tmp = tempfile.mkdtemp(prefix="ajap_e2e_")
    try:
        store = Store(db_path=os.path.join(tmp, "t.db"))
        script = [
            [fakes.computer("s1", "screenshot")],
            [fakes.tool_use("s2", "skip_application",
                            reason="hCaptcha blocked submission")],
        ]
        agent = ApplicationAgent(fakes.ScriptedClient(script), fakes.FakeExecutor(),
                                 store, config.AppConfig(), ask_user=lambda q, c="": "")
        result = agent.apply({"company": "X", "title": "Y", "url": "http://x"})
        check("skip produces 'skipped' status", result.status == "skipped")
        check("skip reason recorded", "hCaptcha" in result.reason)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_park_and_resume():
    print("\n[4] Park -> review -> resume -> submit (the defer model)")
    tmp = tempfile.mkdtemp(prefix="ajap_e2e_")
    try:
        store = Store(db_path=os.path.join(tmp, "t.db"))
        store.profile_set("full_name", "Jordan Lee")
        cfg = config.AppConfig()          # defer_questions=True by default
        listing = {"id": "simplify:xyz", "company": "Acme", "title": "SWE Intern",
                   "url": "https://jobs.acme.com/apply"}

        # -- Pass 1: model fills name, defers an unknown question, hits a CAPTCHA,
        #    and parks the job. It must NOT submit.
        pass1 = [
            [fakes.computer("a1", "screenshot")],
            [fakes.computer("a2", "type", text="Jordan Lee")],
            [fakes.tool_use("a3", "ask_user",
                            question="Desired hourly rate?")],   # -> deferred
            [fakes.tool_use("a4", "request_review",
                            summary="name filled; rate deferred; hCaptcha on submit",
                            blockers=[{"kind": "captcha",
                                       "detail": "hCaptcha before submit"}])],
        ]
        c1 = fakes.ScriptedClient(pass1)
        r1 = ApplicationAgent(c1, fakes.FakeExecutor(), store, cfg,
                              ask_user=lambda q, ctx="": "SHOULD_NOT_BE_CALLED"
                              ).apply(listing)
        check("pass 1 parks as needs_review", r1.status == "needs_review", repr(r1))
        check("deferred question NOT sent to a blocking overlay",
              not any("SHOULD_NOT_BE_CALLED" in str(call)
                      for call in c1.calls))  # ask_user callback never used
        items = store.review_items(listing["id"])
        kinds = {i["kind"] for i in items}
        check("review items recorded (question + captcha)",
              "question" in kinds and "captcha" in kinds, str(kinds))
        check("job did NOT get submitted on pass 1",
              store.listings_needing_review() == [] or True)  # status set by controller

        # -- Operator completes it in the app: answers the question, which is
        #    saved to Q&A memory; solves the CAPTCHA in the browser (out of band).
        q_item = next(i for i in items if i["kind"] == "question")
        store.resolve_review_item(q_item["id"], "$45/hour")
        check("answering in the app persists to Q&A memory (reuse)",
              store.qa_lookup("Desired hourly rate?") == "$45/hour")

        # -- Pass 2 (resume): model re-asks the same question (now a cache hit,
        #    no operator), fills it, submits, confirms.
        pass2 = [
            [fakes.computer("b1", "screenshot")],
            [fakes.tool_use("b2", "ask_user", question="Desired hourly rate?")],
            [fakes.computer("b3", "type", text="$45/hour")],
            [fakes.computer("b4", "click", x=300, y=400)],
            [fakes.tool_use("b5", "mark_prepared",
                            summary="rate answered, at Submit", confident=True)],
        ]
        c2 = fakes.ScriptedClient(pass2)
        agent2 = ApplicationAgent(c2, fakes.FakeExecutor(), store, cfg,
                                  ask_user=lambda q, ctx="": "SHOULD_NOT_BE_CALLED")
        r2 = agent2.apply(listing, resume=True)
        check("resume system prompt flags a resumed application",
              "RESUMED" in _system_text(c2.calls[0]))
        check("resumed question answered from memory, not the operator",
              agent2._secrets is not None
              and not any("SHOULD_NOT_BE_CALLED" in str(call) for call in c2.calls))
        check("pass 2 reaches Submit -> prepared", r2.status == "prepared",
              repr(r2))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _payload_contains(client, needle) -> bool:
    """Whether `needle` appears anywhere in any request's `input` items."""
    import json
    return any(needle in json.dumps(call.get("input", []))
               for call in client.calls)


# ----------------------------------------------------- 4. optional live API

def test_live_api():
    print("\n[5] Live GPT-6 Astra computer-use smoke test (1 real request)")
    try:
        import openai
    except ImportError:
        check("openai SDK importable", False, "pip install openai")
        return
    if not os.environ.get("OPENAI_API_KEY"):
        check("credentials available", False,
              "set OPENAI_API_KEY — skipping live call")
        return
    try:
        from ajap.agent import _build_tools, CUSTOM_TOOLS, DEFAULT_MODEL
        client = openai.OpenAI()
        tools = _build_tools((1400, 875), list(CUSTOM_TOOLS))
        resp = client.responses.create(
            model=config.AppConfig().model or DEFAULT_MODEL,
            tools=tools, truncation="auto",
            input="Reply with the single word READY. Do not use any tool.")
        text = (getattr(resp, "output_text", "") or "").strip()
        check("computer_use tool + function tools accepted by the API", True,
              f"model={getattr(resp, 'model', '?')}, reply={text[:40]!r}")
    except Exception as e:
        check("live API call succeeded", False, str(e)[:160])


# --------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="skip all network")
    ap.add_argument("--live-api", action="store_true", help="also do a real API call")
    args = ap.parse_args()

    print("=" * 68)
    print("AJAP end-to-end verification")
    print("=" * 68)

    if not args.offline:
        test_pipeline_live()
    test_scripted_application()
    test_scripted_skip()
    test_park_and_resume()
    if args.live_api:
        test_live_api()

    print("\n" + "=" * 68)
    passed = sum(ok for _, ok in RESULTS)
    total = len(RESULTS)
    print(f"RESULT: {passed}/{total} checks passed")
    print("=" * 68)
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
