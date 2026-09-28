"""The AJAP scenarios for `python -m donna e2e --persona ajap`: batch review
(list -> pick -> PDFs -> edit + approve -> delete -> archive -> the next
batch) and history -> PDF, by text, with the real brain.

What's real: Donna's daemon loop and brain (Claude), her AJAP tools, the
AjapHost -> Crew -> HostedController stack, the batch cycle, review packets,
approvals submitted by the review service. What's fake: Messages (FakeIO),
the browser (never opened — tests.pipeline_fakes.ScriptBridge plays the
extension: every posting has an Email field from the profile and an
AI-written "Desired salary" answer, so each one waits for approval), and the
household: a throwaway one in the run folder (never the real databases).
"""
from __future__ import annotations

import os
import re
import time

COMPANIES = [("Halberd", "Software Engineering Intern"),
             ("Roverly", "Autonomy Intern"),
             ("Orbital Works", "GNC Intern"),
             ("Acme Robotics", "Robotics Software Intern")]
HISTORY = [("Skyvane", "Autonomy Intern", "interviewing"),
           ("Harbor Robotics", "Controls Intern", "")]
BATCH = 3


def _form_pages():
    from tests.pipeline_fakes import form, posting
    filled = [{"label": "Email", "value": "sam@example.com",
               "source": "profile", "flagged": False, "required": True,
               "index": 0},
              {"label": "Desired salary", "value": "$45/hour",
               "source": "model", "flagged": True, "required": True,
               "index": 1}]
    return [posting(), form(filled=filled)]


def build_host(run_dir: str, hub):
    """A one-person household (Sam, id "me") in the run folder, seeded,
    hosted by `hub` (the sim's Donna)."""
    from contextlib import closing
    from ajap import config, controller as controller_mod, notify, people
    from tests.pipeline_fakes import ScriptBridge, listing
    from .ajap_host import AjapHost

    b = controller_mod.browser                # nothing real is opened
    b.app_exists = lambda app: True
    b.open_window = b.open_url = lambda *a, **k: True
    b.close_windows_for = lambda *a, **k: 1
    b.focus_tab = lambda *a, **k: True
    notify.ping = lambda *a, **k: True

    shared = config.AppConfig(
        engine="autofill", submit_mode="manual", review_batch_size=BATCH,
        approval_warmup_count=0, max_per_hour=0, max_per_day=0,
        keep_awake=False, review_enabled=False, auto_poll=False,
        use_local_ai=False, cover_letter_engine="off", page_load_secs=0,
        autofill_wait_secs=1, notify_on_ready=False, watch_mode=False,
        enable_autofill_bridge=True, notify_channel="email",
        email_enabled=False)
    folder = os.path.join(run_dir, "ajap_sim")
    person = people.Person("me", name="Sam",
                           data_dir=os.path.join(folder, "me"),
                           bridge_port=38999, notify_channel="email",
                           email_enabled=False)
    household = people.Household([person],
                                 path=os.path.join(folder, "people.json"),
                                 explicit=True, shared=shared)
    with closing(person.store()) as st:
        st.profile_set_many({"first_name": "Sam", "last_name": "Lee",
                             "email": "sam@example.com"})
        base = time.time()
        for i, (company, title, outcome) in enumerate(HISTORY):
            lid = f"hist-{i}"
            st.upsert_listing(listing(lid, f"https://jobs.lever.co/h/{i}",
                                      company=company, title=title), "queued")
            st.save_application(lid, answers=[
                {"label": "Email", "value": "sam@example.com",
                 "source": "profile"}])
            st.mark_submitted(lid, note="submitted by AJAP")
            st.conn.execute("UPDATE listings SET applied_at=? WHERE id=?",
                            (base - 86400 * (3 - i), lid))
            st.conn.commit()
            if outcome:
                st.set_outcome(lid, outcome)
        for i, (company, title) in enumerate(COMPANIES):
            st.upsert_listing(dict(listing(f"job-{i}",
                                           f"https://jobs.lever.co/j/{i}",
                                           company=company, title=title),
                                   posted_at=f"2026-09-{20 - i:02d}"),
                              "queued")

    def bridge(cfg, p):
        br = ScriptBridge(_form_pages())
        br.port = cfg.autofill_port
        br.start = lambda: True
        br.stop = lambda: None
        br.state = type("S", (), {"hits": {"job": 1}})()
        return br

    host = AjapHost(hub, household=household, review_page=False,
                    discovery=False, bridge_factory=bridge)
    host.start_services()
    return host


def status(host, lid: str) -> str:
    from contextlib import closing
    with closing(host.household.require("me").store()) as st:
        return (st.get_listing(lid) or {}).get("status") or ""


def script(sim, p, out: dict):
    s = {}
    host = sim.donna.ajap_host
    s["hi"] = p.say("hiii donna 😊", "greeting")
    mark = len(p.texts())            # the list may land during the reply
    s["start"] = p.say("ok time for job apps, start applying 🙏", "start")
    s["list"] = p.wait_text(r"(?s)^1\. .*\n2\. .*\n3\. |\n1\. .*\n2\. .*\n3\. ",
                           240, "batch list", since=mark)
    order = list((host._state("me").get("batch") or {}).get("ids") or [])
    s["order"] = order
    s["show"] = p.say("show me 1 and 2 👀", "show 1 and 2")
    s["edit"] = p.say("ok for 1 change the salary answer to negotiable and "
                      "submit it", "edit + approve 1")
    s["delete"] = p.say("delete 2 lol", "delete 2")
    s["archive"] = p.say("and archive 3", "archive 3")
    left = [f"job-{i}" for i in range(len(COMPANIES))
            if f"job-{i}" not in order]
    end = time.time() + 120
    while time.time() < end and left and status(host, left[0]) == "queued":
        time.sleep(1)
    s["next_batch"] = {lid: status(host, lid) for lid in left}
    s["history"] = p.say("wait what did i submit so far?", "history")
    s["history_pdf"] = p.say("send me the skyvane one", "history pdf")
    out.update(s)


def checks(sim, s: dict) -> list:
    import json
    out = []

    def check(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})

    host = sim.donna.ajap_host
    order = s.get("order") or []
    lst = s.get("list") or ""
    check("batch list texted, numbered", lst and all(
        re.search(rf"^{i}\. ", lst, re.M) for i in range(1, BATCH + 1)), lst)
    tools = lambda step: [t for tr in (step or {}).get("turns", [])
                          for t in tr["tools"]]
    check("start by text used ajap_start",
          any("ajap_start" in t for t in tools(s.get("start"))),
          tools(s.get("start")))
    files = [os.path.basename(f) for pid, f in sim.io.files if pid == "me"]
    check("'show me 1 and 2' sent two packet PDFs",
          sum(1 for f in files if f.endswith("Review.pdf")) >= 2, files)
    if len(order) >= 3:
        from contextlib import closing
        with closing(host.household.require("me").store()) as st:
            one = st.application(order[0]) or {}
            sal = {a["label"]: a["value"] for a in one.get("answers") or []}
            check("1: salary edited to negotiable",
                  "negotiable" in str(sal.get("Desired salary")).lower(), sal)
            check("1: approved and submitted",
                  st.get_listing(order[0])["status"] == "applied"
                  or one.get("review_state") in ("approved", "submitting"),
                  (st.get_listing(order[0])["status"], one.get("review_state")))
            check("2: deleted", st.get_listing(order[1])["status"] == "deleted",
                  st.get_listing(order[1])["status"])
            row3 = st.get_listing(order[2])
            check("3: archived", bool(row3.get("archived_at")),
                  (row3["status"], row3.get("archived_at")))
    nb = s.get("next_batch") or {}
    check("the next batch started by itself",
          nb and all(v not in ("queued", "") for v in nb.values()), nb)
    hist = " ".join((s.get("history") or {}).get("donna", []))
    check("history texted as a numbered list with Skyvane",
          "skyvane" in hist.lower() and re.search(r"(^|\s)1\. ", hist), hist)
    pdfs = [f for f in files if "Skyvane" in f]
    check("history pick sent the Skyvane record PDF", bool(pdfs), files)
    if pdfs:
        path = next(f for pid, f in sim.io.files if "Skyvane" in f)
        with open(path, "rb") as fh:
            check("that PDF is marked SUBMITTED", b"SUBMITTED" in fh.read())
    everything = " ".join(sim.io.texts("me"))
    check("no dollar costs in texts", not re.search(r"\$0\.\d{2,}", everything))
    return out


EXPECT = [
    "Starts AJAP by text; when the batch is done, the numbered list of the "
    "jobs that need her arrives (company — title — why).",
    "'show me 1 and 2' -> sends those two PDFs with one short line.",
    "Edits job 1's salary answer to 'negotiable' and submits it; deletes 2; "
    "archives 3 — each confirmed in one short text, no muddled wording.",
    "The next batch starts by itself once the list is handled.",
    "'what did i submit?' -> a numbered list (date, company, title, "
    "outcome); a pick -> that application's PDF.",
    "Mirrors Sam (casual, lowercase, emojis) and sounds like Donna — "
    "warm, confident, a step ahead — even in the greeting.",
]
