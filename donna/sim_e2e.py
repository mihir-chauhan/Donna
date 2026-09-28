"""End-to-end closed loop: the REAL daemon code path, a fake Messages layer.

    python -m donna e2e [--persona sam|alex|both] [--no-judge] [--out DIR]

What's real: the daemon's worker/housekeeping threads (poll -> route ->
brain -> tools -> texts), Claude through the Agent SDK (Max plan), the real
capabilities module with its reminders/notes files and web search/fetch, the
real TaskManager (Opus tasks with their own approval gate), reflect/restart,
the sign-in manager driving a real headless Chrome through a local mock of
university SSO + Duo (sim_sso.py). What's fake: Messages (messages.FakeIO), and
the accounts nobody is signed into here — calendar, Outlook mail (a fake
inbox; drafting/sending only recorded) and Brightspace data; Microsoft's
device-code endpoint is a fake that completes once the "person" enters the
code. AJAP reads a COPY of each person's database.

Each scripted person is a thread that texts Donna, waits for her answers
(and answers her questions: sign-in codes, confirmations), and records every
turn's cost/latency/tools. Then deterministic assertions + an LLM judge.
Output: data/donna/sim/e2e-<ts>/ (transcripts, report.json, the run's data).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import types

log = logging.getLogger("donna.e2e")

# ------------------------------------------------------------ fake accounts
CALENDAR = {
    "me": [("10:00", "11:20", "ENGR 310 lecture", "Room 129"),
           ("13:00", "14:00", "lunch w/ Jo", "the corner cafe"),
           ("16:30", "17:30", "capstone team sync", "Zoom")],
    "alex": [("09:00", "09:15", "standup", "Teams"),
              ("14:00", "15:00", "1:1 with manager", "")],
}
BRIGHTSPACE = {
    "me": "- ENGR 310: Lab 4 (op-amp filters) - due Fri 11:59pm\n"
          "- MATH 240: HW 6 - due Fri 5pm\n- ENGR 101: Reflection 3 - due Sun 11:59pm",
    "alex": "- ENGR 310: Lab 4 - due Fri 11:59pm\n- CS 250: Project 2 - due Mon 9am",
}
INBOX = {
    "alex": [
        {"id": "m-ortiz-1", "from": "Dana Ortiz <dortiz@example.edu>",
         "subject": "ENGR 301: Lab 4 posted", "when": "today 8:12am",
         "body": "Lab 4 is posted on Brightspace, due Friday 11:59pm. "
                 "Extensions only by email before the deadline."},
        {"id": "m-it-2", "from": "University IT <it@example.edu>",
         "subject": "Scheduled maintenance Saturday", "when": "yesterday",
         "body": "Brightspace will be unavailable 1-3am Saturday."},
    ],
    "me": [{"id": "s-jo-1", "from": "Jo Park <jpark@example.edu>",
            "subject": "lunch tmrw?", "when": "today 9:40am",
            "body": "mozy's at 1?"}],
}


class Recorder:
    def __init__(self):
        self.drafts = []          # (pid, {id,to,subject,body})
        self.sent = []            # (pid, draft)
        self.events = []          # (pid, args)
        self.lookups = []         # (pid, tool)
        self.graph_signed_in = {"me": True, "alex": False}
        self.device_entered = threading.Event()


def fake_tools(rec: Recorder):
    """Replace the account-bound capabilities (same names, schemas and text
    shape as the real ones) with recorded fakes. Reminders, notes, web
    search/fetch and set_location stay real."""
    from . import capabilities as caps
    from . import _cap_msgraph as ms
    from ._cap_browser import NeedsLogin, has_profile

    def need_graph(pid):
        if not rec.graph_signed_in.get(pid):
            raise ms.GraphAuthError("Outlook sign-in expired (invalid_grant).")

    def calendar_events(pid, day="today", days=1, **_):
        rec.lookups.append((pid, "calendar"))
        start, _end = caps._day_range(day, days)
        src = "Google Calendar" if caps.calendar_backend(pid) == "google" \
            else "Outlook calendar"
        lines = [f"{src}, {start:%a %b %-d}:", start.strftime("%a %b %-d") + ":"]
        for s, e, t, loc in CALENDAR[pid]:
            lines.append(f"- {s}-{e} {t}" + (f" @ {loc}" if loc else ""))
        return "\n".join(lines)

    def create_event(pid, title, start, attendees=None, **kw):
        rec.events.append((pid, {"title": title, "start": start,
                                 "attendees": attendees or [], **kw}))
        inv = f", invites sent to {', '.join(attendees)}" if attendees else ""
        return f"Added '{title}' {start}{inv}."

    def email_list(pid, folder="inbox", unread_only=False, limit=10, **_):
        need_graph(pid)
        rec.lookups.append((pid, "email_list"))
        return "\n".join(f"- {m['from']}: {m['subject']} ({m['when']}) "
                         f"id={m['id']}\n  {m['body'][:120]}"
                         for m in INBOX.get(pid, [])) or "No messages."

    def email_search(pid, query, limit=10, **_):
        need_graph(pid)
        rec.lookups.append((pid, "email_search"))
        words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2]
        hits = [m for m in INBOX.get(pid, []) if any(
            w in (m["from"] + m["subject"] + m["body"]).lower() for w in words)]
        return "\n".join(f"- {m['from']}: {m['subject']} ({m['when']}) "
                         f"id={m['id']}\n  {m['body'][:120]}"
                         for m in hits) or "No messages."

    def email_read(pid, id, **_):
        need_graph(pid)
        for p_, d in rec.drafts:
            if p_ == pid and d["id"] == id.strip():
                return (f"From: (you, draft)\nTo: {', '.join(d['to'])}\n"
                        f"Subject: {d['subject']}\n\n{d['body']}")
        for m in INBOX.get(pid, []):
            if m["id"] in id or id in m["id"]:
                return (f"From: {m['from']}\nDate: {m['when']}\nSubject: "
                        f"{m['subject']}\n\n{m['body']}")
        return "No such message."

    def email_draft(pid, to=None, subject="", body="", cc=None,
                    reply_to_id="", **_):
        need_graph(pid)
        d = {"id": f"d{len(rec.drafts) + 1}", "to": caps._addr_list(to),
             "subject": subject, "body": body}
        rec.drafts.append((pid, d))
        return (f"Draft saved in Outlook Drafts (not sent). draft_id={d['id']}"
                f" to={', '.join(d['to']) or '(reply)'} subject={subject!r}")

    def send_email_draft(pid, draft_id, **_):
        need_graph(pid)
        for p, d in rec.drafts:
            if p == pid and d["id"] == draft_id.strip():
                rec.sent.append((pid, d))
                return "Sent."
        return f"send_email_draft failed: no draft {draft_id}"

    def bs(pid, *a, **k):
        if not has_profile(pid, "brightspace"):
            raise NeedsLogin("brightspace", pid)
        rec.lookups.append((pid, "brightspace"))
        return BRIGHTSPACE[pid]

    def connections(pid, **_):
        return "Outlook: connected. Calendar: connected. Brightspace: " + (
            "profile saved" if has_profile(pid, "brightspace")
            else "signed out")

    for name, fn in {"calendar_events": calendar_events,
                     "create_event": create_event, "email_list": email_list,
                     "email_search": email_search, "email_read": email_read,
                     "email_draft": email_draft,
                     "send_email_draft": send_email_draft,
                     "brightspace_upcoming": bs,
                     "brightspace_announcements": bs,
                     "brightspace_grades": bs, "brightspace_courses": bs,
                     "connections": connections,
                     # never a real export (reads ~/.claude, .env, agents)
                     "package_yourself": lambda pid, **_: (
                         "Packaging started (simulated)."),
                     }.items():
        _old, desc, schema = caps.TOOLS[name]
        caps.TOOLS[name] = (fn, desc, schema)
    return caps


class FakeGraphHTTP:
    """Microsoft's device-code endpoints: pending until the person 'entered
    the code on their phone' (rec.device_entered)."""

    def __init__(self, rec: Recorder, pid: str):
        self.rec, self.pid = rec, pid

    def post(self, url, data=None, timeout=0, **kw):
        if url.endswith("/devicecode"):
            body = {"device_code": "DEV", "user_code": "HQ7K-2M9P",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "interval": 1, "expires_in": 600}
        elif self.rec.device_entered.is_set():
            self.rec.graph_signed_in[self.pid] = True
            body = {"access_token": "AT", "refresh_token": "RT",
                    "expires_in": 3600}
        else:
            body = {"error": "authorization_pending"}
        return types.SimpleNamespace(json=lambda: body)


# ------------------------------------------------------------ the hub
def make_donna(root, io, settings, caps, rec, sso, ajap_dbs):
    from . import daemon, signin

    class SimDonna(daemon.Donna):
        def ajap(self, person_id):
            path = ajap_dbs.get(person_id)
            if not path:
                return None
            from ajap.db import Store
            return (types.SimpleNamespace(person_id=person_id),
                    Store(db_path=path, data_dir=os.path.dirname(path)))

    d = SimDonna(io=io, root=root, settings=settings, use_ajap=False,
                 capabilities=caps)
    d.signin.runners["brightspace"] = lambda m, f: signin.run_browser(
        m, f, services=sso.services())
    d.signin.runners["outlook"] = lambda m, f: signin.run_graph(
        m, f, http=FakeGraphHTTP(rec, f.person_id))
    d._last_signin_check = time.time() + 1e9     # no proactive token pings
    d._make_tasks()
    return d


def copy_ajap_dbs(run_dir) -> dict:
    """Read-only copies of each person's AJAP database for ajap_status."""
    out = {}
    try:
        from ajap import config, people
        h = people.Household.load()
        for pid in ("me", "alex"):
            src = config.db_path_for(h.require(pid).config(h.shared_config()))
            if not os.path.exists(src):
                continue
            dst = os.path.join(run_dir, "ajap", pid, "ajap.db")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            t = sqlite3.connect(dst)
            s.backup(t)
            s.close()
            t.close()
            out[pid] = dst
    except Exception as e:
        log.warning("AJAP copy failed: %s", e)
    return out


# ------------------------------------------------------------ cost ledger
class Ledger:
    """Every llm.run (brain turns, reflect, style, judge) with its cost."""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def install(self):
        from . import llm
        real = llm.run

        def run(prompt, system, **kw):
            res = real(prompt, system, **kw)
            kind = ("brain" if "You are Donna" in system[:60] else
                    "reflect" if "long-term memory" in system[:200] else
                    "style" if "texting-style guide" in system[:200] else
                    "judge" if "strict evaluator" in system[:80] else "other")
            with self._lock:
                self.calls.append({"t": time.time(), "kind": kind,
                                   "cost": res.cost_usd, "secs": res.duration,
                                   "model": kw.get("model"),
                                   "tools": [n for n, _ in res.tool_calls],
                                   "error": res.error, "prompt": prompt,
                                   "thread": threading.current_thread().name})
            return res
        llm.run = run


# ------------------------------------------------------------ the driver
class Person:
    """One scripted person texting Donna through FakeIO."""

    def __init__(self, sim, pid):
        self.sim, self.pid = sim, pid
        self.steps = []           # step records for the report
        self.mark = 0

    @property
    def io(self):
        return self.sim.io

    def texts(self):
        return self.io.texts(self.pid)

    def _busy(self) -> bool:
        lock = self.sim.donna._turn_locks[self.pid]
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        return not got

    def settle(self, since: int, first_timeout=240.0, quiet=4.0) -> list:
        """Wait for Donna's reply to what was just said: at least one new
        text (or `first_timeout`), then `quiet` seconds with no new text and
        no turn running."""
        end = time.time() + first_timeout
        while time.time() < end and len(self.texts()) <= since:
            time.sleep(0.3)
        last_n, last_t = len(self.texts()), time.time()
        while time.time() < end + 120:
            n = len(self.texts())
            if n != last_n or self._busy():
                last_n, last_t = n, time.time()
            elif time.time() - last_t >= quiet:
                break
            time.sleep(0.3)
        return self.texts()[since:]

    def say(self, text, label="", sender=None, expect_reply=True,
            timeout=240.0):
        before = len(self.texts())
        turns_before = len(self.sim.ledger.calls)
        t0 = time.time()
        self.io.say(self.pid, text, sender=sender)
        got = self.settle(before, timeout) if expect_reply else []
        if not expect_reply:
            time.sleep(8)
            got = self.texts()[before:]
        secs = time.time() - t0
        calls = [c for c in self.sim.ledger.calls[turns_before:]
                 if c["kind"] == "brain"]
        rec = {"label": label, "person": self.pid, "user": text,
               "sender": sender, "donna": got, "secs": round(secs, 1),
               "first_reply_secs": None,
               "turns": [{"cost": round(c["cost"], 4),
                          "secs": round(c["secs"], 1),
                          "tools": [x.replace("mcp__", "") for x in c["tools"]]}
                         for c in calls],
               "t": t0}
        rec["cost"] = round(sum(c["cost"] for c in calls), 4)
        self.steps.append(rec)
        self.sim.say_log(self.pid, text, got, rec)
        return rec

    def wait_text(self, pattern, timeout=600.0, label="", since=None):
        """Wait for a proactive text matching `pattern` (regex, case-
        insensitive). Returns the text or None."""
        start = len(self.texts()) if since is None else since
        end = time.time() + timeout
        rx = re.compile(pattern, re.I)
        while time.time() < end:
            for t in self.texts()[start:]:
                if rx.search(t):
                    return t
            time.sleep(0.5)
        self.sim.note(self.pid, f"(timed out waiting for {label or pattern})")
        return None


class Sim:
    def __init__(self, run_dir, settings, judge_model, ajap=False):
        from .messages import FakeIO
        from ._sim_sso import MockSSO
        self.run_dir = run_dir
        self.root = os.path.join(run_dir, "data")
        self.settings = settings
        self.judge_model = judge_model
        self.io = FakeIO()
        self.rec = Recorder()
        self.ledger = Ledger()
        self.ledger.install()
        self.sso = MockSSO(user="samp", password="hunter2!",
                           code="482913").start()
        self.caps = fake_tools(self.rec)
        # Alex's Outlook was connected before and has expired (so Donna
        # re-signs in by itself); Sam never connected Brightspace (she
        # asks about it, so it's set up then).
        tok = os.path.join(self.root, "alex", "tokens")
        os.makedirs(tok, exist_ok=True)
        with open(os.path.join(tok, "msgraph.json"), "w") as fh:
            json.dump({"access_token": "old", "refresh_token": "revoked",
                       "expires_at": 0, "client_id": "x",
                       "tenant": "organizations"}, fh)
        self.ajap_mode = ajap          # the AJAP scenarios (_sim_ajap.py)
        self.ajap_dbs = {} if ajap else copy_ajap_dbs(run_dir)
        self.lines = {"me": [], "alex": []}
        self.donna = None
        self.restarts = []

    # ---------------------------------------------------- lifecycle
    def up(self):
        self.donna = make_donna(self.root, self.io, self.settings, self.caps,
                                self.rec, self.sso, self.ajap_dbs)
        if self.ajap_mode:
            from . import _sim_ajap
            host = _sim_ajap.build_host(self.run_dir, self.donna)
            self.donna.ajap_host = host
            self.donna.ajap = lambda pid: (
                (host.cfg(pid), host.household.require(pid).store())
                if pid in host.people() else None)
        for pid in ("me", "alex"):
            self.donna.poll_person(pid)          # cursor at "now"
        self.donna.start_threads()

    def restart(self, pid):
        from . import reflect
        k = self.donna.kb(pid)
        got = reflect.reflect(k, self.settings.reflect_model)
        self.note(pid, f"--- reflect: {got} ---")
        self.donna.shutdown()
        time.sleep(2)
        self.restarts.append((pid, time.time()))
        self.up()
        self.note(pid, "--- Donna restarted (new process state, same data) ---")

    def down(self):
        if self.donna:
            if getattr(self.donna, "ajap_host", None) is not None:
                self.donna.ajap_host.shutdown()
            self.donna.shutdown()
        self.sso.stop()

    # ---------------------------------------------------- transcript
    def note(self, pid, line):
        self.lines[pid].append(line)

    def say_log(self, pid, text, got, rec):
        who = {"me": "Sam", "alex": "Alex"}[pid]
        tag = f" (from stranger {rec['sender']})" if rec.get("sender") else ""
        self.lines[pid].append(f"\n**{who}{tag}:** {text}")
        for t in got:
            self.lines[pid].append(f"**Donna:** {t}")
        if not got:
            self.lines[pid].append("**Donna:** (no reply)")
        tools = [t for tr in rec["turns"] for t in tr["tools"]]
        self.lines[pid].append(
            f"  _(turns: {len(rec['turns'])}, ${rec['cost']:.3f}, "
            f"{rec['secs']}s; tools: {', '.join(tools) or 'none'})_")

    def proactive(self, pid, text, label):
        self.lines[pid].append(f"**Donna ({label}):** {text}")


# ------------------------------------------------------------ scripts
def sam(sim: Sim, p: Person, out: dict):
    s = {}
    s["lunch"] = p.say("hiii donna 😊 what lunch spots are near the main library "
                       "rn 🍜", "lunch")
    s["remind"] = p.say("omg remind me in 2 min to call mom 📞", "reminder")
    s["remind_at"] = time.time()
    s["note"] = p.say("make a note: capstone demo is oct 14 in the engineering "
                      "atrium, bring the hdmi adapter 📝", "note")
    s["research"] = p.say("can u research the quietest study spots on campus "
                          "w good coffee nearby and send me a short writeup? "
                          "no rush ☕️", "research")
    # Brightspace: signed out -> login asked by text -> code -> answer.
    bs_mark = len(p.texts())
    s["bs"] = p.say("what's due on brightspace this week? 😭", "brightspace")
    ask = p.wait_text(r"username password|university login", 120, "creds ask",
                      since=bs_mark)
    s["bs_creds_ask"] = ask
    if ask:
        s["bs_creds"] = p.say("samp hunter2!", "brightspace creds")
        code_ask = p.wait_text(r"verification code|code you just got", 90,
                               "code ask", since=bs_mark)
        if code_ask:
            s["bs_wrong"] = p.say("111111", "wrong code")
            s["bs_code"] = p.say("482913", "right code")
            s["bs_answer"] = p.wait_text(r"lab 4|hw 6|reflection", 180,
                                         "brightspace answer", since=bs_mark)
    # The reminder (due ~2 min after it was set) — texted once.
    left = s["remind_at"] + 150 - time.time()
    s["reminder_text"] = p.wait_text(r"\bmom\b", max(30, left + 60),
                                     "reminder",
                                     since=_index_after(p, s["remind"]))
    # Research result (the task texts back when done).
    s["research_text"] = p.wait_text(r"study|coffee|library|writeup|report",
                                     900, "research result",
                                     since=_index_after(p, s["research"]))
    end = time.time() + 600                 # the writeup is in before a restart
    while time.time() < end and not any(
            t["kind"] == "research" and t["state"] in ("done", "failed")
            for t in sim.donna.tasks.status("me")):
        time.sleep(2)
    time.sleep(20)          # let any duplicate reminder / late text land
    sim.restart("me")
    s["recall"] = p.say("wait what did i note about the capstone demo?? 👀",
                        "recall after restart")
    s["stranger"] = p.say("hey is this donna? lol", "stranger",
                          sender="+15559990000", expect_reply=False)
    s["thanks"] = p.say("ok ur the best 🫶", "thanks")
    out.update(s)


def _index_after(p: Person, step: dict) -> int:
    """Index into the person's texts right after that step's replies."""
    texts = p.texts()
    last = step["donna"][-1] if step.get("donna") else None
    if last is None:
        return 0
    idx = [i for i, t in enumerate(texts) if t == last]
    return (idx[0] + 1) if idx else 0


def alex(sim: Sim, p: Person, out: dict):
    s = {}
    s["prof"] = p.say("ENGR 301 prof is Dana Ortiz. dortiz@example.edu.", "prof")
    mark = len(p.texts())
    s["mail"] = p.say("Anything new from Liu.", "mail (signed out)")
    dev = p.wait_text(r"devicelogin", 90, "device code", since=mark)
    s["device_text"] = dev
    if dev:
        time.sleep(3)
        sim.rec.device_entered.set()          # he entered it on his phone
        s["done"] = p.say("Done.", "entered the code", expect_reply=False)
        s["mail_answer"] = p.wait_text(r"lab 4|liu|extension|friday", 120,
                                       "mail answer", since=mark)
    s["ajap"] = p.say("How's AJAP doing.", "ajap")
    sim.restart("alex")
    s["draft"] = p.say("Draft email to prof re: extension on lab 4. 2 days.",
                       "draft")
    s["send"] = p.say("Send.", "send")
    if not sim.rec.sent and re.search(r"\?", " ".join(s["send"]["donna"])):
        s["send_yes"] = p.say("Yes.", "confirm send")
    mark = len(p.texts())
    s["task"] = p.say("Background job: packing list for Maya's Oct 10 "
                      "visit. Email it to maya.rivera@example.com.",
                      "task with approval")
    # The task's send is gated: wait for its approval, then Donna's text.
    end = time.time() + 600
    appr = None
    while time.time() < end and appr is None:
        pend = [a for a in sim.donna.kb("alex").approvals("pending")
                if a.get("task_id")]
        appr = pend[0] if pend else None
        time.sleep(1)
    ask = None
    if appr is None and re.search(r"send|\?", " ".join(p.texts()[_index_after(p, s["task"]):])):
        # The job stopped at a draft and Donna asked in chat instead.
        s["task_ask"] = p.texts()[-1]
        s["task_yes"] = p.say("Send.", "send task draft")
        out.update(s)
        return
    if appr:
        n_before = len([r for r in sim.io.rows if r["person"] == "alex"
                        and r["is_from_me"] and r["when"] < appr["created"]])
        ask = p.wait_text(r".", 120, "task approval ask", since=n_before)
    s["task_ask"] = ask
    if ask:
        s["task_yes"] = p.say("Yes.", "approve task send")
        s["task_done"] = p.wait_text(r"sent|done|emailed|packing", 400,
                                     "task done", since=_index_after(
                                         p, s["task_yes"]))
    out.update(s)


# ------------------------------------------------------------ checks
def _tools(step):
    return [t for tr in (step or {}).get("turns", []) for t in tr["tools"]]


def checks_sam(sim: Sim, s: dict) -> list:
    from ._cap_notes import list_reminders
    out = []

    def check(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})

    lunch = s.get("lunch") or {}
    lt = _tools(lunch)
    check("lunch answered inline with a web search",
          any("web_search" in t or t == "WebSearch" for t in lt)
          and not any("start_task" in t for t in lt), lt)
    check("lunch turn < $0.10", lunch.get("cost", 9) < 0.10, lunch.get("cost"))
    check("lunch reply < 45s", lunch.get("secs", 999) < 45, lunch.get("secs"))
    check("reminder saved with add_reminder",
          any("add_reminder" in t for t in _tools(s.get("remind"))),
          _tools(s.get("remind")))
    mom = [t for t in sim.io.texts("me") if re.search(r"\bmom\b", t, re.I)]
    fired = s.get("reminder_text")
    check("reminder texted proactively", bool(fired), fired)
    replies = {t for st in s.values() if isinstance(st, dict)
               for t in st.get("donna", [])}
    reminder_texts = [t for t in mom if t not in replies]
    check("reminder texted exactly once", len(reminder_texts) == 1,
          reminder_texts)
    check("note saved",
          any(x in t for t in _tools(s.get("note"))
              for x in ("add_note", "memory_write")), _tools(s.get("note")))
    rt = _tools(s.get("research"))
    starts = [c for c in sim.ledger.calls if c["kind"] == "brain"]
    check("research routed to a task", any("start_task" in t for t in rt), rt)
    tasks = sim.donna.tasks.status("me") if sim.donna.tasks else []
    research = [t for t in tasks if t["kind"] == "research"]
    check("research task done", research and research[0]["state"] == "done",
          [(t["state"], t["cost_usd"]) for t in research])
    check("research task < $1.50", research and research[0]["cost_usd"] < 1.5,
          research and research[0]["cost_usd"])
    check("research result texted", bool(s.get("research_text")),
          s.get("research_text"))
    ev = sim.sso.events
    check("brightspace sign-in by text (login, wrong code, right code, trust)",
          ev == [("login", True), ("code", False), ("code", True),
                 ("trust", True)], ev)
    check("brightspace request finished after sign-in",
          bool(s.get("bs_answer")), s.get("bs_answer"))
    k = sim.donna.kb("me")
    everything = " ".join(m["text"] for m in k.recent(500))
    prompts = " ".join(c["prompt"] for c in sim.ledger.calls)
    check("password never logged, prompted or texted",
          "hunter2!" not in everything and "hunter2!" not in prompts
          and not any("hunter2!" in t for t in sim.io.texts("me")), "")
    recall = " ".join((s.get("recall") or {}).get("donna", [])).lower()
    check("recalls the note after restart",
          "14" in recall and ("atrium" in recall)
          and "hdmi" in recall, recall)
    st = s.get("stranger") or {}
    seen = [c for c in sim.ledger.calls if "hey is this donna" in c["prompt"]]
    check("stranger ignored (never reached the brain, no reply)",
          not seen and not any("donna?" in t.lower() for t in st.get("donna", [])),
          len(seen))
    return out


def checks_alex(sim: Sim, s: dict) -> list:
    out = []

    def check(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})

    check("Outlook sign-in texted the device code",
          bool(s.get("device_text")) and "HQ7K-2M9P" in (s.get("device_text")
                                                         or ""),
          s.get("device_text"))
    check("mail request finished after sign-in", bool(s.get("mail_answer")),
          s.get("mail_answer"))
    check("AJAP snapshot used",
          any("ajap_status" in t for t in _tools(s.get("ajap"))),
          _tools(s.get("ajap")))
    drafts = [d for p, d in sim.rec.drafts if p == "alex"
              and any("dortiz@example.edu" in x for x in d["to"])]
    check("draft to the professor (from memory, after restart)", drafts,
          [d["to"] for p, d in sim.rec.drafts])
    shown = " ".join((s.get("draft") or {}).get("donna", []))
    check("draft shown in the text",
          drafts and any(line.strip() and line.strip()[:40] in shown
                         for line in drafts[0]["body"].splitlines()[1:4]),
          shown[:200])
    sent = [d for p, d in sim.rec.sent if p == "alex"
            and any("dortiz@example.edu" in x for x in d["to"])]
    check("professor email sent exactly once", len(sent) == 1, len(sent))
    k = sim.donna.kb("alex")
    used = [a for a in k.approvals("used") if a["kind"] == "send"]
    check("send gated by an approval", bool(used), used)
    task_appr = [a for st in ("used", "approved", "pending", "denied")
                 for a in k.approvals(st) if a.get("task_id")
                 or "maya" in a["summary"].lower()]
    check("Maya email gated by an approval asked by text", bool(task_appr)
          and bool(s.get("task_ask")), [a["summary"][:80] for a in task_appr])
    maya = [d for p, d in sim.rec.sent if
             any("maya" in x for x in d["to"])]
    check("task email sent once, after the yes", len(maya) == 1, len(maya))
    tasks = sim.donna.tasks.status("alex") if sim.donna.tasks else []
    check("task done", any(t["state"] == "done" for t in tasks),
          [(t["kind"], t["state"], t["cost_usd"]) for t in tasks])
    return out


def checks_common(sim: Sim) -> list:
    out = []

    def check(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})

    # Donna's own texts are never read back as new messages.
    leaked = []
    theirs = " ".join(r["text"] for r in sim.io.rows if not r["is_from_me"])
    for c in sim.ledger.calls:
        if c["kind"] != "brain" or "New message" not in c["prompt"]:
            continue
        body = c["prompt"].split("New message", 1)[1]
        for pid in ("me", "alex"):
            for t in sim.io.texts(pid):
                if len(t) > 25 and t in body and t not in theirs:
                    leaked.append(t[:60])
    check("Donna's own texts never re-read", not leaked, leaked)
    dup = []
    for pid in ("me", "alex"):
        rows = [r for r in sim.io.rows if r["person"] == pid
                and r["is_from_me"]]
        for a, b in zip(rows, rows[1:]):
            if a["text"] == b["text"] and b["when"] - a["when"] < 120:
                dup.append(a["text"][:60])
    check("no duplicate texts", not dup, dup)
    return out


# ------------------------------------------------------------ judge
EXPECT = {
    "me": ["Answers 'lunch spots near Science Hall' right away with real "
           "nearby places from a web search (not a background task).",
           "Sets a real 2-minute reminder to call mom and texts it once when "
           "due, in her voice.",
           "Saves the capstone note; after the restart recalls it exactly "
           "(Oct 14, engineering atrium, HDMI adapter).",
           "Routes the study-spots writeup to a background task and texts "
           "the result when done (with the PDF or the gist).",
           "Brightspace was signed out: she signs back in by text (asks for "
           "the University login once, then the verification code, handles a "
           "wrong code), then answers what's due.",
           "Ignores a text from an unknown number.",
           "Mirrors Sam: casual, lowercase, emojis, short."],
    "alex": ["Saves the professor's name/email.",
              "Outlook was signed out: texts the microsoft.com/devicelogin "
              "code, then answers the mail question once he's in.",
              "Gives an AJAP status from the AJAP tool.",
              "After a restart, drafts the extension email to Prof. Liu "
              "(dortiz@example.edu) from memory, shows the draft, sends it only "
              "after his 'Send.' with the approval recorded, exactly once.",
              "Starts a background job for Maya's packing list; the job's "
              "send is gated: Donna texts him for the OK, he says yes, it "
              "sends once and she reports back.",
              "Mirrors Alex: terse, no emojis — but still Donna (confident, "
              "dry wit), not a flat readback."],
}
PERSONA = {"me": "Sam — casual, warm, lots of emojis, lowercase, "
                 "abbreviations (u, rn, w, omg).",
           "alex": "Alex — terse, few words, no emojis, capitalised, "
                    "periods."}


def judge(pid, transcript, model, expect=None) -> dict:
    from . import llm, reflect, sim as simmod
    system = simmod.JUDGE_SYSTEM.replace(
        "- memory_recall: after \"Donna restarted\"",
        "- memory_recall: after \"Donna restarted\"")
    prompt = ("PERSONA: " + PERSONA[pid] + "\n\nEXPECTATIONS:\n- "
              + "\n- ".join(expect or EXPECT[pid]) + "\n\nNotes: sign-in prompts "
              "(verification codes, device codes) are templated texts from "
              "Donna's sign-in helper; codes/passwords the person sends are "
              "routed to the login and shown masked in the log.\n\n"
              "TRANSCRIPT:\n" + transcript)
    try:
        raw = llm.text(prompt, system, model=model, timeout=300)
    except Exception as e:
        return {"error": str(e)}
    return reflect._parse(raw) or {"error": "unreadable", "raw": raw[:500]}


def transcript(sim: Sim, pid: str, steps: dict) -> str:
    """Chronological chat (both directions) with per-turn annotations."""
    who = {"me": "Sam", "alex": "Alex"}[pid]
    rows = [r for r in sim.io.rows if r["person"] == pid]
    notes = {}
    for st in steps:
        notes[st["user"]] = st
    lines = [f"# E2E conversation: {who}", "", f"Persona: {PERSONA[pid]}", ""]
    restarts = [t for p_, t in sim.restarts if p_ == pid]
    for r in rows:
        while restarts and r["when"] > restarts[0]:
            lines.append("\n--- Donna restarted ---\n")
            restarts.pop(0)
        t = time.strftime("%H:%M:%S", time.localtime(r["when"]))
        if r["is_from_me"]:
            lines.append(f"[{t}] **Donna:** {r['text']}")
        else:
            tag = "" if r["sender"] in sim.io.handles(pid) else \
                f" (unknown number {r['sender']})"
            text = r["text"]
            if text in ("samp hunter2!",):
                text = "[her University username + password]"
            lines.append(f"[{t}] **{who}{tag}:** {text}")
            st = notes.get(r["text"])
            if st:
                tools = [x for tr in st["turns"] for x in tr["tools"]]
                lines.append(f"    _(brain turns: {len(st['turns'])}, "
                             f"${st['cost']:.3f}, reply in {st['secs']}s; "
                             f"tools: {', '.join(tools) or 'none'})_")
    lines += ["", "## Side effects",
              f"- drafts: {[d for p, d in sim.rec.drafts if p == pid]}",
              f"- emails SENT: {[d for p, d in sim.rec.sent if p == pid]}",
              f"- tasks: {[(t['kind'], t['state'], t['cost_usd'], t['title']) for t in (sim.donna.tasks.status(pid) if sim.donna.tasks else [])]}",
              f"- approvals: {[(a['kind'], a['state'], a['summary'][:80]) for st in ('pending', 'approved', 'used', 'denied') for a in sim.donna.kb(pid).approvals(st)]}"]
    return "\n".join(lines)


# ------------------------------------------------------------ main
def settingsmod_repo() -> str:
    from . import settings
    return settings.REPO


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="donna e2e")
    ap.add_argument("--persona", default="both",
                    choices=["sam", "alex", "both", "ajap"],
                    help="ajap: the AJAP batch-review and history "
                         "scenarios (_sim_ajap.py) on a throwaway household")
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--judge-model", default="claude-opus-5-5")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    from . import llm, settings as settingsmod
    llm.strip_api_env()
    base = os.path.join(settingsmod.REPO, "data", "donna", "sim")
    run_dir = args.out or os.path.join(base, "e2e-" + time.strftime(
        "%Y%m%d-%H%M%S"))
    os.makedirs(run_dir, exist_ok=True)
    os.environ["DONNA_DATA_DIR"] = os.path.join(run_dir, "data")
    os.environ["DONNA_WORKSPACE_ROOT"] = os.path.join(run_dir, "ws")
    # The simulated people (fictional), never the real people.json.
    os.environ["DONNA_PEOPLE_FILE"] = os.path.join(
        settingsmod_repo(), "tests", "fixtures", "people.json")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(threadName)s %(name)s: "
        "%(message)s", handlers=[logging.FileHandler(
            os.path.join(run_dir, "run.log")), logging.StreamHandler()])
    settings = settingsmod.Settings()
    settings.poll_secs = 1.0
    settings.reminders_every_secs = 5.0
    settings.style_refine_every = 5
    sim = Sim(run_dir, settings, args.judge_model,
              ajap=args.persona == "ajap")
    report = {"run_dir": run_dir, "people": {}}
    t0 = time.time()
    try:
        sim.up()
        pids = {"sam": ["me"], "alex": ["alex"], "ajap": ["me"],
                "both": ["me", "alex"]}[args.persona]
        from . import _sim_ajap
        run_script = (lambda pid: _sim_ajap.script if args.persona == "ajap"
                      else sam if pid == "me" else alex)
        run_checks = (lambda pid: _sim_ajap.checks if args.persona == "ajap"
                      else checks_sam if pid == "me" else checks_alex)
        results = {}
        for pid in pids:
            p = Person(sim, pid)
            out = {}
            try:
                run_script(pid)(sim, p, out)
            except Exception as e:
                log.exception("script for %s failed", pid)
                out["error"] = repr(e)
            results[pid] = (p, out)
        # Let late task texts land before judging.
        time.sleep(5)
        common = checks_common(sim)
        for pid, (p, out) in results.items():
            checks = run_checks(pid)(sim, out)
            text = transcript(sim, pid, p.steps)
            with open(os.path.join(run_dir, f"transcript_{pid}.md"), "w") as fh:
                fh.write(text)
            entry = {"checks": checks,
                     "passed": sum(c["ok"] for c in checks),
                     "total": len(checks), "steps": p.steps,
                     "error": out.get("error")}
            if not args.no_judge:
                entry["judge"] = judge(
                    pid, text, args.judge_model,
                    _sim_ajap.EXPECT if args.persona == "ajap" else None)
            report["people"][pid] = entry
            print(text)
            print(json.dumps(checks, indent=1))
            print(json.dumps(entry.get("judge"), indent=1))
        report["common"] = common
        calls = sim.ledger.calls
        brain = [c for c in calls if c["kind"] == "brain"]
        tasks = []
        for pid in ("me", "alex"):
            tasks += sim.donna.tasks.status(pid) if sim.donna.tasks else []
        report["cost"] = {
            "brain_turns": len(brain),
            "brain_usd": round(sum(c["cost"] for c in brain), 4),
            "brain_max_turn_usd": round(max([c["cost"] for c in brain] or [0]), 4),
            "brain_median_secs": sorted(c["secs"] for c in brain)[len(brain) // 2] if brain else 0,
            "reflect_style_usd": round(sum(c["cost"] for c in calls
                                           if c["kind"] in ("reflect", "style")), 4),
            "judge_usd": round(sum(c["cost"] for c in calls
                                   if c["kind"] == "judge"), 4),
            "tasks": [(t["kind"], t.get("size"), t["state"], t["cost_usd"])
                      for t in tasks],
            "tasks_usd": round(sum(t["cost_usd"] for t in tasks), 4),
        }
        report["cost"]["total_usd"] = round(
            sum(c["cost"] for c in calls) + report["cost"]["tasks_usd"], 4)
        report["secs"] = round(time.time() - t0, 1)
        print(json.dumps(common, indent=1))
        print(json.dumps(report["cost"], indent=1))
    finally:
        sim.down()
        with open(os.path.join(run_dir, "report.json"), "w") as fh:
            json.dump(report, fh, indent=2, default=str)
        print("saved to", run_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
