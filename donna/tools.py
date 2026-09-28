"""Donna's own in-process tools (an SDK MCP server named "donna"):

  memory_search / memory_read / memory_write   her knowledge base
  text_now / send_file                          reach the person mid-turn
  play_on_call                                  play a file into a live call
  ajap_status / ajap_start / ajap_pause / ajap_resume / ajap_stop /
  ajap_command                                  the job-application bot
  start_task / task_status / task_reply / cancel_task   long work (tasks.py)
  task_log                                      a task's full log (taskctx.py)
  request_approval / resolve_approval           spending & sending-to-others
  file_instagram_find                           file a reel / find (insights.py)

Each tool is bound to one person: a turn for one person can only touch
that person's memory, tasks and approvals.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

from . import insights
from . import kb as kbmod
from . import persons
from . import reflect as reflectmod

log = logging.getLogger("donna.tools")


# A tool result has to fit the SDK's message buffer and the context: long
# ones are cut, with a note.
MAX_TOOL_TEXT = 60_000


def _ok(text) -> dict:
    text = str(text)
    if len(text) > MAX_TOOL_TEXT:
        text = (text[:MAX_TOOL_TEXT] + f"\n…(cut: {len(text):,} characters in "
                "all — ask for a part if you need more)")
    return {"content": [{"type": "text", "text": text}]}


def _err(text) -> dict:
    return {"content": [{"type": "text", "text": str(text)}], "is_error": True}


def parse_approval_id(value, person_id: str) -> int | None:
    """'me-3' / '3' / 3 -> 3, only for this person's approvals."""
    text = str(value or "").strip()
    if "-" in text:
        pid, _, num = text.rpartition("-")
        if pid != person_id:
            return None
        text = num
    try:
        return int(text)
    except ValueError:
        return None


def resolve_approval(hub, person_id: str, approval_id, approved: bool,
                     note: str = "") -> str:
    """Record their decision and hand it to the task that asked, if any."""
    kb = hub.kb(person_id)
    n = parse_approval_id(approval_id, person_id)
    row = kb.approval(n) if n is not None else None
    if not row:
        return f"No approval {approval_id} for {persons.get(person_id).name}."
    if row["state"] != "pending":
        return f"Approval {person_id}-{n} is already {row['state']}."
    kb.set_approval(n, "approved" if approved else "denied", note or "")
    if row.get("task_id") and getattr(hub, "tasks", None) is not None:
        try:
            hub.tasks.resolve_approval(f"{person_id}-{n}", bool(approved),
                                       note or "")
        except Exception as e:
            log.warning("task approval hand-off failed: %s", e)
            return f"Recorded, but the task didn't take it: {e}"
        # The task acts on it; the gate must not also let a chat call use it.
        if approved:
            kb.set_approval(n, "used", note or "")
            kb.set("task_handoff", {"ts": time.time(), "kind": row["kind"],
                                    "task_id": row["task_id"],
                                    "approval": f"{person_id}-{n}"})
        return (f"{'Approved' if approved else 'Declined'} — passed to the "
                "background task, which carries it out itself (don't do it "
                "yourself). It reports back when done.")
    if approved:
        return ("Approved. Go ahead and do it now (the gated tool will "
                "let one call of this kind through).")
    return "Declined. Don't do it."


def to_pdf(path: str) -> str:
    """A text/markdown/html file as a formatted PDF next to it."""
    import os
    from ._task_pdf import html_to_pdf, markdown_file_to_pdf
    base, ext = os.path.splitext(path)
    if ext.lower() == ".html":
        return html_to_pdf(path, base + ".pdf")
    return markdown_file_to_pdf(path)


def write_pdf(workspace: str, title: str, markdown: str) -> str:
    """Markdown -> <workspace>/docs/<slug>.pdf (a readable file name)."""
    import os
    import re
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:50] or "document"
    d = os.path.join(workspace, "docs")
    os.makedirs(d, exist_ok=True)
    md = os.path.join(d, slug + ".md")
    with open(md, "w", encoding="utf-8") as fh:
        fh.write(markdown)
    return to_pdf(md)


def launch_task(hub, person_id: str, kind: str, brief: str,
                size: str = "small") -> str:
    """Start a background task with the context every task gets (the recent
    chat and their notes). The start_task tool and the Live Manager site
    both end here. Returns the task id."""
    tm = getattr(hub, "tasks", None)
    if tm is None:
        raise RuntimeError("the task runner isn't available")
    kb = hub.kb(person_id)
    context = "\n".join(f"{m['role']}: {m['text'][:500]}"
                        for m in kb.recent(12) if m["role"] != "event")
    context += "\n\nNOTES:\n" + "\n".join(v[:1500]
                                          for v in kb.all_notes().values())
    return tm.start_task(person_id, kind, brief,
                         persons.get(person_id).workspace, context, size=size)


def build(hub, person_id: str, brain=None) -> list:
    from claude_agent_sdk import tool

    kb = hub.kb(person_id)
    p = persons.get(person_id)

    # -------------------------------------------------------- memory
    @tool("memory_search", "Search everything you know about "
          f"{p.name}: long-term notes, their reminder/notes files, every "
          "past background task (what it did, commands, results), and the "
          "full history of your texts (with dates). Use for 'what did we "
          "decide about X', 'when did I say…', 'what did that task do', "
          "anything not in context.",
          {"query": str})
    async def memory_search(args):
        q = str(args.get("query") or "")
        lines = []
        for h in kb.search_docs(q, limit=6):
            if f"{os.sep}task_history{os.sep}" in h["path"]:
                lines.append(f"[past task {h['title'][:-3]}; task_log it for "
                             f"more] {h['snippet']}")
            else:
                lines.append(f"[note {h['title']}] {h['snippet']}")
        for m in kb.search_messages(q, limit=10):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["ts"]))
            who = {"user": p.name, "donna": "Donna"}.get(m["role"], "note")
            lines.append(f"[{when}] {who}: {m['text'][:400]}")
        return _ok("\n".join(lines) or "Nothing found.")

    @tool("memory_read", "Read one long-term note by topic (people, "
          "preferences, projects, school, schedule, jobs, ideas, health, "
          "places, misc, or 'index' for the list).", {"topic": str})
    async def memory_read(args):
        text = kb.read_note(args.get("topic") or "index")
        return _ok(text or f"No note '{args.get('topic')}' yet. Topics: "
                   + ", ".join(kb.topics()))

    @tool("memory_write", "Save something durable about them to long-term "
          "memory, under a topic. mode 'append' adds one dated fact; "
          "'replace' rewrites the whole note (give full markdown).",
          {"type": "object", "properties": {
              "topic": {"type": "string"},
              "content": {"type": "string"},
              "mode": {"type": "string", "enum": ["append", "replace"]}},
           "required": ["topic", "content"]})
    async def memory_write(args):
        topic = reflectmod.resolve_topic(args.get("topic"), kb.topics())
        if topic is None:   # topics are a fixed schema: new ones land in misc
            for fact in reflectmod.note_facts(args.get("content") or ""):
                kb.append_note("misc", fact)
            return _ok("Saved to misc (no new topics; existing: "
                       + ", ".join(kb.topics()) + ").")
        if args.get("mode") == "replace":
            kb.write_note(topic, args.get("content") or "")
        else:
            kb.append_note(topic, args.get("content") or "")
        return _ok(f"Saved to {topic}.")

    # -------------------------------------------------------- reaching them
    @tool("text_now", f"Text {p.name} right now, mid-turn (a quick heads-up "
          "before something slow). Your final reply is texted anyway — don't "
          "use this for the answer itself.", {"text": str})
    async def text_now(args):
        text = str(args.get("text") or "").strip()
        if not text:
            return _err("empty text")
        hub.send(person_id, text)
        if brain is not None:
            brain.sent_now.append(text)
        return _ok("Sent.")

    @tool("send_file", f"Send {p.name} a file (PDF, image, deck…) as an "
          "iMessage attachment. Give an absolute path. Prefer PDFs: a .md, "
          ".txt or .html file is turned into a PDF first.",
          {"path": str})
    async def send_file(args):
        import asyncio
        import os
        path = str(args.get("path") or "")
        if path.lower().endswith((".md", ".markdown", ".txt", ".html")) \
                and os.path.isfile(path):
            try:
                path = await asyncio.to_thread(to_pdf, path)
            except Exception as e:
                log.info("PDF conversion failed (%s); sending as is", e)
        ok, detail = hub.send_file(person_id, path)
        return _ok("Sent.") if ok else _err(f"Not sent: {detail}")

    @tool("play_on_call", f"Play an audio (or video) file into the live "
          f"FaceTime call so {p.name} hears it: mp3, m4a, wav, aiff, mp4… "
          "Give an absolute path; optional start (seconds in) and seconds "
          "(how much). It plays after what you've already said; talking "
          "over it stops it. Only works during a call; otherwise send_file.",
          {"type": "object", "properties": {
              "path": {"type": "string"},
              "start": {"type": "number"},
              "seconds": {"type": "number"}},
           "required": ["path"]})
    async def play_on_call(args):
        import asyncio
        from . import calls
        sess = calls.live_session(person_id)
        if sess is None:
            return _err(f"No live call with {p.name} right now. Send it with "
                        "send_file instead.")
        path = os.path.expanduser(str(args.get("path") or ""))
        try:
            secs = await asyncio.to_thread(
                sess.play_file, path, float(args.get("start") or 0),
                float(args["seconds"]) if args.get("seconds") else None)
        except (ValueError, OSError) as e:
            return _err(f"Couldn't play it: {e}")
        return _ok(f"Playing {os.path.basename(path)} into the call now "
                   f"({secs:.0f}s, after anything you're already saying). "
                   "Don't talk over it: keep any words short, they come "
                   "after the clip.")

    @tool("send_document", f"Send {p.name} something long (a writeup, list, "
          "plan, long draft, table) as a nicely formatted PDF attachment. "
          "Give a short title and the content as markdown (headings, "
          "bullets, bold, links). Then text them a 1-3 line summary.",
          {"type": "object", "properties": {
              "title": {"type": "string"},
              "markdown": {"type": "string"}},
           "required": ["title", "markdown"]})
    async def send_document(args):
        import asyncio
        title = str(args.get("title") or "Document").strip()
        body = str(args.get("markdown") or "")
        if not body.lstrip().startswith("#"):
            body = f"# {title}\n\n{body}"
        try:
            pdf = await asyncio.to_thread(write_pdf, p.workspace, title, body)
        except Exception as e:
            return _err(f"Couldn't make the PDF: {e}")
        ok, detail = hub.send_file(person_id, pdf)
        return _ok(f"Sent {os.path.basename(pdf)}.") if ok else \
            _err(f"Not sent: {detail}")

    # -------------------------------------------------------- AJAP
    def _host():
        return getattr(hub, "ajap_host", None)

    async def _host_call(name, *a):
        import asyncio
        host = _host()
        if host is None:
            return _err("AJAP isn't running inside Donna here, so its queue "
                        "can't be started or stopped by text.")
        try:
            return _ok(await asyncio.to_thread(getattr(host, name),
                                               person_id, *a))
        except Exception as e:
            log.warning("AJAP %s failed: %s", name, e)
            return _err(f"AJAP {name} failed: {e}")

    @tool("ajap_status", f"{p.name}'s job applications (AJAP): whether the "
          "queue is running/paused/stopped and what it's doing now, what was "
          "applied to today/this week, the queue, what waits on them (with "
          "Q/C/A reply codes), failures.", {})
    async def ajap_status(args):
        import asyncio
        from ajap import assistant
        host = _host()

        def build():
            got = hub.ajap(person_id)
            if not got:
                return None
            cfg, store = got
            try:
                ctl = host.controller(person_id) if host is not None else None
                snap = assistant.snapshot(cfg, store, ctl)
            finally:
                store.close()
            if host is not None:
                snap = host.status(person_id) + "\n" + snap
            return snap
        snap = await asyncio.to_thread(build)
        return _ok(snap) if snap else _err("AJAP isn't set up for them.")

    @tool("ajap_start", "Start (or keep going) their AJAP queue: it fills "
          "and — per their submit mode, pacing and the first-applications "
          "approval warm-up — submits applications, in background Chrome "
          "windows on their own profile. 'limit' = how many applications "
          "this run should get through (\"apply to 5 today\" -> 5); omit "
          "for no limit. Also resumes a paused run.",
          {"type": "object", "properties": {
              "limit": {"type": "integer", "minimum": 1}}})
    async def ajap_start(args):
        return await _host_call("start", int(args.get("limit") or 0))

    @tool("ajap_pause", "Pause their AJAP queue (the job in flight stops "
          "where it is; resume picks it up).", {})
    async def ajap_pause(args):
        return await _host_call("pause")

    @tool("ajap_resume", "Resume their paused AJAP queue.", {})
    async def ajap_resume(args):
        return await _host_call("resume")

    @tool("ajap_stop", "Stop their AJAP queue (\"stop\", \"stop for "
          "tonight\", \"no more apps today\"). Approvals they send still "
          "get submitted.", {})
    async def ajap_stop(args):
        return await _host_call("stop")

    @tool("ajap_command", "Skip one queued AJAP job at a company (it won't "
          "be applied to). Approving a submission is them replying "
          "'A<n> approve'.",
          {"type": "object", "properties": {
              "command": {"type": "string", "enum": ["skip"]},
              "company": {"type": "string"}},
           "required": ["command", "company"]})
    async def ajap_command(args):
        got = hub.ajap(person_id)
        if not got:
            return _err("AJAP isn't set up for them.")
        cfg, store = got
        from ajap import assistant
        company = str(args.get("company") or "")
        try:
            line = assistant.run_command(
                store, {"type": "skip", "company": company},
                f"skip {company}", None)
        finally:
            store.close()
        return _ok(line or "Nothing done.")

    # -------------------------------------------------------- tasks
    def _tm():
        tm = getattr(hub, "tasks", None)
        if tm is None:
            raise RuntimeError("the task runner isn't available")
        return tm

    @tool("start_task", "Start long-running work in the background (runs "
          "on a stronger model with full access to this Mac): kind "
          "'project' (build/deploy code, or change a repo, Donna's code or this "
          "Mac's setup: the only kind that may ship changes), 'research' "
          "(a written report), 'deck' (pitch deck/slides), 'general' (the "
          "last three are read-only outside their own folder). NOT for questions a web "
          "search or two answers — answer those yourself now. size 'small' "
          "(default: a short writeup, a quick build) or 'large' (only when "
          "they want something thorough/deep). Brief it fully: goal, "
          "constraints, what to deliver, anything they told you. If they "
          "want something emailed/sent, the brief says to send it (with "
          "the email tools): the system pauses and asks them for the OK "
          "before anything goes out, so don't tell the task to hold off. "
          "Returns a task id; the result comes back to you to text them.",
          {"type": "object", "properties": {
              "kind": {"type": "string", "enum": ["project", "research",
                                                  "deck", "general"]},
              "size": {"type": "string", "enum": ["small", "large"]},
              "brief": {"type": "string"}},
           "required": ["kind", "brief"]})
    async def start_task(args):
        try:
            tid = launch_task(hub, person_id, args.get("kind") or "general",
                              str(args.get("brief") or ""),
                              str(args.get("size") or "small"))
        except Exception as e:
            return _err(f"Couldn't start it: {e}")
        return _ok(f"Started task {tid}.")

    @tool("claude_budget", "How much of the Claude plan limit is used today "
          "and this week, the budget level and which free models are set up. "
          "Use when they ask about usage, limits or tokens.",
          {"type": "object", "properties": {}})
    async def claude_budget(args):
        try:
            from . import budget
            return _ok(await asyncio.to_thread(budget.report, None, False,
                                               False))
        except Exception as e:
            return _err(f"budget unavailable: {type(e).__name__}: {e}")

    @tool("free_model_key", "Save an API key they sent for a free model "
          "provider (cerebras, groq, gemini, openrouter) and test it. The key "
          "is only ever sent to that provider.",
          {"type": "object", "properties": {
              "provider": {"type": "string", "enum": [
                  "cerebras", "groq", "gemini", "openrouter"]},
              "key": {"type": "string"}},
           "required": ["provider", "key"]})
    async def free_model_key(args):
        try:
            from . import freellm
            name = str(args.get("provider") or "").lower()
            return _ok(await asyncio.to_thread(
                freellm.replace_key, name, str(args.get("key") or "")))
        except Exception as e:
            return _err(f"not saved: {e}")

    @tool("task_status", "Status of their tasks (all, or one task_id).",
          {"type": "object", "properties": {"task_id": {"type": "string"}}})
    async def task_status(args):
        try:
            rows = _tm().status(person_id, args.get("task_id") or None)
        except Exception as e:
            return _err(str(e))
        if isinstance(rows, list):
            # Their Max plan covers it: no dollar figures in anything texted.
            rows = [{k: v for k, v in r.items() if k != "cost_usd"}
                    if isinstance(r, dict) else r for r in rows]
        return _ok(rows or "No tasks.")

    @tool("task_log", "Read what one of their background tasks actually did "
          "(running or finished, any age): every command it ran, what came "
          "back, errors, files written, what it said. task: its id, or words "
          "from its name/folder (\"thesis\"). grep: only lines containing "
          "it. tail: last N lines (default 150; 0 = all). outputs: include "
          "tool output (default true).",
          {"type": "object", "properties": {
              "task": {"type": "string"}, "grep": {"type": "string"},
              "tail": {"type": "integer"}, "outputs": {"type": "boolean"}},
           "required": ["task"]})
    async def task_log(args):
        import asyncio
        from . import taskctx
        tm = getattr(hub, "tasks", None)
        t = await asyncio.to_thread(taskctx.find, tm, person_id,
                                    str(args.get("task") or ""))
        if t is None:
            return _err("No task or past session matches that. task_status "
                        "lists them; memory_search finds older work.")
        tail = args.get("tail")
        text = await asyncio.to_thread(
            taskctx.render, t, taskctx._logs_dir(tm),
            str(args.get("grep") or ""), 150 if tail is None else int(tail),
            args.get("outputs") is not False)
        return _ok(text)

    @tool("task_reply", "Pass their answer/instructions to a running task.",
          {"task_id": str, "text": str})
    async def task_reply(args):
        try:
            _tm().reply(person_id, str(args.get("task_id")),
                        str(args.get("text") or ""))
        except Exception as e:
            return _err(str(e))
        return _ok("Passed on.")

    @tool("cancel_task", "Cancel one of their tasks.", {"task_id": str})
    async def cancel_task(args):
        try:
            _tm().cancel(person_id, str(args.get("task_id")))
        except Exception as e:
            return _err(str(e))
        return _ok("Cancelled.")

    # -------------------------------------------------------- approvals
    @tool("request_approval", "Record that something needs their yes "
          "first — ONLY for spending money (kind 'spend') or sending an "
          "email/message to someone other than them (kind 'send'). Then ask "
          "them in your reply.",
          {"type": "object", "properties": {
              "kind": {"type": "string", "enum": ["spend", "send"]},
              "summary": {"type": "string",
                          "description": "what exactly, to whom, how much"}},
           "required": ["kind", "summary"]})
    async def request_approval(args):
        kind = args.get("kind") if args.get("kind") in ("spend", "send") \
            else "spend"
        n = kb.add_approval(kind, str(args.get("summary") or ""))
        return _ok(f"Approval {person_id}-{n} is waiting. Ask them now.")

    @tool("resolve_approval", "Record their yes/no to a pending approval "
          "(ids like 'me-3').",
          {"type": "object", "properties": {
              "approval_id": {"type": "string"},
              "approved": {"type": "boolean"},
              "note": {"type": "string"}},
           "required": ["approval_id", "approved"]})
    async def resolve(args):
        if person_id in getattr(hub, "_live_turn", ()):
            return _err("Not recorded: a yes or no typed on the Live Manager "
                        "site doesn't count for spending or sending. Tell "
                        "them to reply by text.")
        return _ok(resolve_approval(hub, person_id, args.get("approval_id"),
                                    bool(args.get("approved")),
                                    str(args.get("note") or "")))

    # -------------------------------------------------------- accounts
    @tool("sign_in", "Connect (or reconnect) one of their accounts by text: "
          "'brightspace', 'outlook' (Microsoft 365 mail + calendar) or "
          "'google' (Google Calendar). Use when they ask to hook one up or said yes "
          "to connecting it. A sign-in helper then texts them for whatever "
          "it needs (login, code, link) and finishes their request after.",
          {"type": "object", "properties": {
              "service": {"type": "string",
                          "enum": ["brightspace", "outlook", "google"]}},
           "required": ["service"]})
    async def sign_in(args):
        mgr = getattr(hub, "signin", None)
        if mgr is None:
            return _err("Sign-in isn't available here.")
        svc = str(args.get("service") or "")
        fn = getattr(hub, "current_request", None)
        req = fn(person_id) if callable(fn) else ""
        return _ok(mgr.needed(person_id, svc, request=req, force=True))

    # -------------------------------------------------------- call them
    @tool("call_me", f"FaceTime Audio call {p.name} right now and talk "
          "live (you pick up the conversation on the call, with your "
          "tools). Use when they ask you to call them ('call me', 'call me "
          "back'), or they say they tried calling you. It rings within "
          "seconds, retries for a few minutes if they miss it, and any text "
          "from them stops it. why: what the call is about, in a few words.",
          {"type": "object", "properties": {"why": {"type": "string"}}})
    async def call_me(args):
        if p.id not in (hub.settings.call_people or []):
            return _err(f"FaceTime calls aren't set up for {p.name}.")
        why = str(args.get("why") or "they asked you to call").strip()
        call_now = getattr(hub.escalator, "call_now", None)
        if call_now is None:            # new code waits for the idle restart
            return _err("Calling out loads at my next restart (a minute or "
                        "two). Say so and try again shortly.")
        got = call_now(
            person_id, why[:200],
            greeting=f"Hey {p.name}, it's Donna, calling like you asked. "
                     "What's up?")
        if got in ("calling", "already calling"):
            return _ok(f"FaceTime call to {p.name}: {got}. It rings in a few "
                       "seconds; tell them it's coming.")
        return _err(f"Can't call: {got}.")

    # -------------------------------------------------------- workout calls
    @tool("workout_calls", "Donna's calls before each session on their "
          "training calendar (settings.workout_calendar): show status and which call "
          "style was used each day, turn them on/off, or set the style: "
          "'drill' (tough-love drill sergeant), 'calm' (warm, honest, why it "
          "matters) or 'alternate' (day by day). Use when they say which "
          "style they prefer, or to stop/start the workout calls. Turning "
          "them on needs them to have asked for it.",
          {"type": "object", "properties": {
              "enabled": {"type": "boolean"},
              "style": {"type": "string",
                        "enum": ["drill", "calm", "alternate"]}}})
    async def workout_calls(args):
        from . import workouts
        s = hub.settings
        updates = {}
        if args.get("style"):
            updates["workout_call_style"] = str(args["style"])
        if args.get("enabled") is not None:
            updates["workout_calls"] = bool(args["enabled"])
        for k, v in updates.items():
            setattr(s, k, v)
        if updates and getattr(hub, "root", None):
            workouts.save_config(hub.root, **updates)
        esc = hub.escalator
        return _ok(("Saved. " if updates else "") + esc.workouts.status(person_id))

    # -------------------------------------------------------- Instagram
    @tool("file_instagram_find", "File a reel/post they shared on Instagram "
          "(or one you found) where it belongs. kind: dj_transition (saved "
          "to their DJ project if one is set up, else notes), claude_tech / "
          "idea / tech (one-line summary to notes), project (to that "
          "project's insights file; give project: one of "
          + ", ".join(insights.projects()) + "), ability (something you could add to "
          "yourself). reel: the reel id or URL from the message.",
          {"type": "object", "properties": {
              "kind": {"type": "string", "enum": list(insights.KINDS)},
              "summary": {"type": "string"},
              "reel": {"type": "string"},
              "project": {"type": "string"}},
           "required": ["kind", "summary"]})
    async def file_instagram_find(args):
        import re as _re
        reel = str(args.get("reel") or "").strip()
        m = _re.search(r"(?:reels?|p|tv)/([\w-]{5,})", reel)
        code = m.group(1) if m else _re.sub(r"^ig_|\.mp4$", "", reel)
        video, url = "", ""
        if code:
            video = os.path.join(p.workspace, "inbox", "instagram",
                                 f"ig_{code}.mp4")
            url = f"https://www.instagram.com/reel/{code}/"
        try:
            done = insights.file_find(kb, args.get("kind"),
                                      args.get("summary"), url=url,
                                      video=video, code=code,
                                      project=args.get("project") or "")
        except Exception as e:
            return _err(f"not filed: {type(e).__name__}: {e}")
        return _ok(done or "Filed.")

    from . import _ajap_tools
    return [memory_search, memory_read, memory_write, text_now, send_file,
            play_on_call, send_document, ajap_status, ajap_start, ajap_pause, ajap_resume,
            ajap_stop, ajap_command, start_task, claude_budget, free_model_key, task_status, task_log, task_reply,
            cancel_task, request_approval, resolve, sign_in, call_me, workout_calls,
            file_instagram_find] + _ajap_tools.build(hub, person_id)
