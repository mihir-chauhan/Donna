"""Donna's tools for the rest of AJAP (beyond start/stop/pause/resume/status
in tools.py): the queue, job search, settings, profile, saved answers,
context documents, each application, history and the batch review — all
thin calls into ajap_ops.Ops, bound to one person — plus read_document.

Jobs are named in `jobs` the way they were texted: job numbers ("2", "#5"
— one per job, the same in every text; ajap.jobnums), company names, or
listing ids.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading

log = logging.getLogger("donna.ajap_tools")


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


JOBS = {"type": "array", "items": {"type": "string"},
        "description": "job numbers as texted ('2', '#5' — each job's one "
                       "number), company names, or listing ids"}


def build(hub, person_id: str) -> list:
    from claude_agent_sdk import tool

    def ops():
        host = getattr(hub, "ajap_host", None)
        return getattr(host, "ops", None) if host is not None else None

    async def call(fn_name, *a, **kw):
        o = ops()
        if o is None:
            return _err("AJAP isn't hosted by Donna here (it's off, or the "
                        "AJAP app owns it).")
        try:
            return _ok(await asyncio.to_thread(getattr(o, fn_name),
                                               person_id, *a, **kw))
        except Exception as e:
            log.warning("AJAP %s failed: %s", fn_name, e)
            return _err(f"AJAP {fn_name} failed: {e}")

    @tool("ajap_pending", "What waits on them in AJAP, one line per job "
          "(#number company — title — why it needs them). Each job's # is "
          "the same in every text about it and is what they reply with "
          "('show me 2 and 5', 'skip 3'): text the list as given.", {})
    async def ajap_pending(args):
        return await call("pending")

    @tool("ajap_application", "Act on AJAP applications (named in jobs). "
          "action: 'packet' (send each job's review-packet PDF — the way to "
          "SHOW a job; works for submitted ones too), 'show' (a text "
          "summary, one job), 'edit' (change one answer: field + value; "
          "also answers an open question; 'cover letter' replaces the "
          "letter; every edit is saved as their answer to that question, so "
          "refills and later forms reuse it — never ask whether to keep it), 'approve' (submit it — after edits too), "
          "'request_changes' (note: rewrite to this), 'skip' (don't apply), "
          "'delete' (remove it and never re-queue), 'archive' / 'unarchive' "
          "(keep on record, out of the lists), 'refill' (fill it again from "
          "scratch), 'mark_submitted' (they sent it themselves), 'outcome' "
          "(interviewing | rejected | offer | withdrawn | none). For "
          "'edit then submit': edit, then approve.",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": [
                  "packet", "show", "edit", "approve", "request_changes",
                  "skip", "delete", "archive", "unarchive", "refill",
                  "mark_submitted", "outcome"]},
              "jobs": JOBS,
              "field": {"type": "string"},
              "value": {"type": "string"},
              "note": {"type": "string"},
              "outcome": {"type": "string"}},
           "required": ["action", "jobs"]})
    async def ajap_application(args):
        action = str(args.get("action") or "")
        jobs = [str(j) for j in (args.get("jobs") or [])]
        if not jobs:
            return _err("Which job(s)?")
        if action == "packet":
            return await call("send_packets", jobs)
        if action == "show":
            return await call("show", jobs[0])
        if action == "edit":
            if not args.get("field"):
                return _err("Which field?")
            return await call("edit", jobs[0], str(args.get("field")),
                              str(args.get("value") or ""))
        return await call("act", action, jobs, note=str(args.get("note")
                                                        or ""),
                          outcome=str(args.get("outcome") or ""))

    @tool("ajap_history", "What they submitted through AJAP, newest first, "
          "as a numbered list (date — company — title — outcome). Then "
          "ajap_application packet with a number sends that application's "
          "PDF. archived: 'only' / 'hide' / omit for all.",
          {"type": "object", "properties": {
              "search": {"type": "string"},
              "archived": {"type": "string", "enum": ["only", "hide", "all"]},
              "limit": {"type": "integer", "minimum": 1, "maximum": 25}}})
    async def ajap_history(args):
        arch = {"only": True, "hide": False}.get(str(args.get("archived")))
        return await call("history", str(args.get("search") or ""), arch,
                          int(args.get("limit") or 15))

    @tool("ajap_queue", "Their AJAP queue (jobs waiting to be applied to). "
          "action: 'list' (next up, or search), 'skip'/'remove', 'unskip', "
          "'to_front', 'to_back', 'up', 'down', 'run_now' (apply to it "
          "next), 'add' (url: posting link(s) to add at the front).",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": [
                  "list", "skip", "remove", "unskip", "to_front", "to_back",
                  "up", "down", "run_now", "add"]},
              "jobs": JOBS,
              "search": {"type": "string"},
              "url": {"type": "string"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 25}},
           "required": ["action"]})
    async def ajap_queue(args):
        action = str(args.get("action") or "list")
        if action == "list":
            return await call("queue", str(args.get("search") or ""),
                              int(args.get("limit") or 10))
        return await call("queue_edit", action,
                          [str(j) for j in (args.get("jobs") or [])],
                          str(args.get("url") or ""))

    @tool("ajap_find_jobs", "Search the job boards for new postings now "
          "(runs a few minutes in the background; you'll get the result to "
          "text them).", {})
    async def ajap_find_jobs(args):
        def done(line):
            fn = getattr(hub, "event", None)
            if fn:
                fn(person_id, f"The AJAP job search you started finished: "
                   f"{line} Tell them in one short text.", line)
        return await call("find_jobs", on_done=done)

    @tool("ajap_settings", "Read or change AJAP settings. action 'get' "
          "lists every one I can change with its value; 'set' changes one "
          "(key + value; lists take 'a, b' to replace or '+a, -b' to add / "
          "remove; on/off for switches). Filters and pacing are shared by "
          "everyone, as in the app. Examples: review_batch_size 10, "
          "auto_poll on, max_per_day 20, submit_mode auto.",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": ["get", "set"]},
              "key": {"type": "string"},
              "value": {"type": "string"}},
           "required": ["action"]})
    async def ajap_settings(args):
        if args.get("action") == "set":
            return await call("set_setting", str(args.get("key") or ""),
                              str(args.get("value") or ""))
        return await call("settings")

    @tool("ajap_profile", "Their AJAP profile (what fills the forms). "
          "action 'get' (all fields, or those matching key), 'set' (key + "
          "value; e.g. phone, gpa, graduation_date, linkedin).",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": ["get", "set"]},
              "key": {"type": "string"},
              "value": {"type": "string"}},
           "required": ["action"]})
    async def ajap_profile(args):
        if args.get("action") == "set":
            key = str(args.get("key") or "").strip()
            if not key:
                return _err("Which field?")
            return await call("set_profile", {key: str(args.get("value")
                                                       or "")})
        return await call("profile", str(args.get("key") or ""))

    @tool("ajap_saved_answers", "AJAP's saved answers (its Q&A memory for "
          "application questions). action 'list' (optionally search), 'set' "
          "(question + answer; adds or replaces), 'delete' (question).",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": ["list", "set", "delete"]},
              "question": {"type": "string"},
              "answer": {"type": "string"},
              "search": {"type": "string"}},
           "required": ["action"]})
    async def ajap_saved_answers(args):
        action = args.get("action")
        if action == "set":
            return await call("set_answer", str(args.get("question") or ""),
                              str(args.get("answer") or ""))
        if action == "delete":
            return await call("delete_answer", str(args.get("question")
                                                   or ""))
        return await call("answers", str(args.get("search") or ""))

    @tool("ajap_docs", "Extra-context documents AJAP reads when answering "
          "application questions (project writeups, transcripts). action "
          "'list', 'add' (path: a PDF / DOCX / text file on this Mac), "
          "'remove' (doc: its number or name).",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": ["list", "add", "remove"]},
              "path": {"type": "string"},
              "doc": {"type": "string"}},
           "required": ["action"]})
    async def ajap_docs(args):
        action = args.get("action")
        if action == "add":
            return await call("add_doc", str(args.get("path") or ""))
        if action == "remove":
            return await call("remove_doc", str(args.get("doc") or ""))
        return await call("docs")

    @tool("ajap_roadmap", "Turn a job posting into a plan of small portfolio "
          "projects, one a week (default 8 weeks at 1 hour a day), for the "
          "requirements their resume does not already show. posting: the "
          "posting's text, pasted (a link is not enough: fetch the page "
          "first). weeks / hours_per_day change the defaults. Runs in the "
          "background for a minute or two and returns at once; the summary "
          "and the path of the full Markdown plan come back as a result to "
          "text them (send_file it if they want it). One at a time. Makes no "
          "repos and no calendar events; offer those as a next step only.",
          {"type": "object", "properties": {
              "posting": {"type": "string"},
              "weeks": {"type": "integer", "minimum": 1, "maximum": 26},
              "hours_per_day": {"type": "number"}},
           "required": ["posting"]})
    async def ajap_roadmap(args):
        # Done here, with what every Ops has (store, cfg), not as an Ops
        # method: Ops is not hot-reloaded, so a new method would be missing on
        # the running class until a restart. ajap.roadmap is imported fresh.
        o = ops()
        if o is None:
            return _err("AJAP isn't hosted by Donna here (it's off, or the "
                        "AJAP app owns it).")
        from ajap import roadmap
        # Kept on the hub, which outlives a hot reload of this module.
        running = hub.__dict__.setdefault("_roadmap_threads", {})
        busy = running.get(person_id)
        if busy is not None and busy.is_alive():
            return _err("A roadmap is already being made; wait for its result.")
        try:
            posting, weeks, hours = roadmap.check_request(
                o.cfg(person_id), str(args.get("posting") or ""),
                args.get("weeks"), args.get("hours_per_day"))
        except roadmap.RoadmapError as e:
            return _err(f"No roadmap: {e}")

        def work():
            try:
                with o.store(person_id) as store:
                    line, _ = roadmap.make(o.cfg(person_id), store, posting,
                                           weeks, hours)
            except roadmap.RoadmapError as e:
                line = f"No roadmap: {e}"
            except Exception as e:
                log.warning("roadmap failed: %s", e)
                line = f"The roadmap failed: {type(e).__name__}: {str(e)[:120]}"
            fn = getattr(hub, "event", None)
            if fn:
                try:
                    fn(person_id, "The AJAP roadmap you started finished (or "
                       f"failed): {line} Tell them in a short text, with the "
                       "file path if there is one.", line)
                except Exception as e:
                    log.warning("roadmap result not delivered: %s (%s)",
                                e, line)
        thread = threading.Thread(target=work, daemon=True,
                                  name=f"donna-roadmap-{person_id}")
        running[person_id] = thread
        thread.start()
        return _ok("Making the roadmap (a minute or two); the result comes "
                   "back to text them. Tell them it is on its way.")

    @tool("ajap_outreach", "After a REAL submission: the hiring manager / "
          "team lead for that job and a short note to send from their "
          "Outlook. 'prepare' researches the newest submitted applications "
          "without one (or the jobs named; limit 1-5) in the background, the "
          "result comes back to text them. 'list' what is prepared, 'show' "
          "one (To, Subject, Body, contact, sources), 'draft' puts a ready one "
          "in Outlook Drafts, 'skip' drops it. A recipient email is only given "
          "when it was found printed on a public page; otherwise say it's "
          "unavailable and give the LinkedIn link. Never make up an address. "
          "To send: show them the exact To/Subject/Body, then "
          "request_approval and send_email_draft with the draft_id.",
          {"type": "object", "properties": {
              "action": {"type": "string",
                         "enum": ["list", "prepare", "show", "draft", "skip"]},
              "jobs": {"type": "array", "items": {"type": "string"},
                       "description": "listing ids or company names"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 5},
              "force": {"type": "boolean",
                        "description": "research a job again (only when they "
                                       "ask; never re-contacts a company)"}},
           "required": ["action"]})
    async def ajap_outreach(args):
        # Inline, like ajap_roadmap: needs no hosted AJAP (outreach reads
        # AJAP's database directly) and ajap.outreach loads fresh.
        from ajap import outreach
        action = str(args.get("action") or "list")
        jobs = [str(j) for j in args.get("jobs") or [] if str(j).strip()]
        if action == "prepare":
            running = hub.__dict__.setdefault("_outreach_threads", {})
            busy = running.get(person_id)
            if busy is not None and busy.is_alive():
                return _err("Outreach is already being prepared; wait for it.")
            limit = max(1, min(int(args.get("limit") or 3), 5))
            try:
                from . import persons
                name = persons.get(person_id).name
            except Exception:
                name = ""

            def work():
                try:
                    src = outreach.get_source()
                    with outreach.Store() as store:
                        rows = outreach.run(store, src, limit=limit,
                                            ids=jobs or None,
                                            force=bool(args.get("force")),
                                            expect_name=name)
                    line = ("\n\n".join(outreach.render(r) for r in rows)
                            or "Nothing new: every submitted application "
                               "already has outreach.")
                except Exception as e:
                    log.warning("outreach failed: %s", e)
                    line = f"Outreach failed: {type(e).__name__}: {str(e)[:200]}"
                fn = getattr(hub, "event", None)
                if fn:
                    try:
                        fn(person_id, "The AJAP outreach you started finished. "
                           "For each job tell them the contact, the To address "
                           "(or that no verified email exists and the LinkedIn "
                           "link), the exact Subject and Body, and the sources, "
                           "in a short text; offer to put ready ones in Outlook "
                           "Drafts. Never add an address that isn't below.\n\n"
                           + line, line[:1500])
                    except Exception as e:
                        log.warning("outreach result not delivered: %s", e)
            thread = threading.Thread(target=work, daemon=True,
                                      name=f"donna-outreach-{person_id}")
            running[person_id] = thread
            thread.start()
            return _ok("Researching the hiring managers now (a minute or two "
                       "per job); the notes come back to text them. Tell them "
                       "it is on its way.")

        if action not in ("list", "show", "draft", "skip"):
            return _err(f"Unknown outreach action {action!r}.")

        def sync():
            with outreach.Store() as store:
                if action == "list":
                    rows = store.all(limit=30)
                    return "\n".join(outreach.summary_line(r) for r in rows) \
                        or "No outreach prepared yet."
                if not jobs:
                    raise outreach.OutreachError("name the job (listing id or company)")
                row = outreach.find(store, jobs[0])
                if row is None:
                    raise outreach.OutreachError(
                        f"no outreach for {jobs[0]}; prepare it first")
                if action == "draft":
                    row = outreach.draft(store, row["listing_id"],
                                         outreach.outlook_drafter(person_id))
                    return (outreach.render(row) + "\n\nIn Outlook Drafts, NOT "
                            "sent. Show them this exact To/Subject/Body; send "
                            "only after their yes (request_approval, then "
                            f"send_email_draft draft_id={row['draft_id'][-12:]}).")
                if action == "skip":
                    row = outreach.skip(store, row["listing_id"])
                return outreach.render(row)
        try:
            return _ok(await asyncio.to_thread(sync))
        except outreach.OutreachError as e:
            return _err(f"Outreach: {e}")
        except Exception as e:
            log.warning("outreach %s failed: %s", action, e)
            return _err(f"Outreach {action} failed: {e}")

    @tool("ajap_batch", "The batch review: 'status' (where the batch is), "
          "'continue' (start the next batch now — when they say continue, "
          "or everything on the list is handled).",
          {"type": "object", "properties": {
              "action": {"type": "string", "enum": ["status", "continue"]}},
           "required": ["action"]})
    async def ajap_batch(args):
        host = getattr(hub, "ajap_host", None)
        if host is None:
            return _err("AJAP isn't hosted by Donna here.")
        if args.get("action") == "continue":
            return _ok(await asyncio.to_thread(host.batch_continue,
                                               person_id))
        return _ok(await asyncio.to_thread(host.status, person_id))

    @tool("read_document", "Read a document on this Mac as text: PDF, "
          "DOCX, text/markdown/HTML (for images, use Read to look at them). "
          "Returns the text (long ones cut).",
          {"type": "object", "properties": {
              "path": {"type": "string"},
              "max_chars": {"type": "integer"}},
           "required": ["path"]})
    async def read_document(args):
        path = os.path.expanduser(str(args.get("path") or ""))
        if not os.path.isfile(path):
            return _err(f"No file at {path}.")
        limit = max(1000, min(int(args.get("max_chars") or 20000),
                              MAX_TOOL_TEXT))

        def read():
            if path.lower().endswith((".pdf", ".docx")):
                from ajap import knowledge
                got = knowledge.extract(path) or {}
                return str(got.get("text") or "")
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read(limit + 1)
        try:
            text = await asyncio.to_thread(read)
        except Exception as e:
            return _err(f"Couldn't read it: {e}")
        if not text.strip():
            return _ok("(no text in it — if it's scanned or an image, look "
                       "at it with Read)")
        return _ok(text[:limit] + ("\n…(cut)" if len(text) > limit else ""))

    return [ajap_pending, ajap_application, ajap_history, ajap_queue,
            ajap_find_jobs, ajap_settings, ajap_profile, ajap_saved_answers,
            ajap_docs, ajap_roadmap, ajap_outreach, ajap_batch, read_document]


NAMES = {"ajap_pending", "ajap_application", "ajap_history", "ajap_queue",
         "ajap_find_jobs", "ajap_settings", "ajap_profile",
         "ajap_saved_answers", "ajap_docs", "ajap_roadmap", "ajap_outreach",
         "ajap_batch", "read_document"}
READ_ONLY = ("ajap_pending", "ajap_history", "read_document")
