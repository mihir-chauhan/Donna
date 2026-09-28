"""Reflect: after a conversation, Claude turns what was said into durable
memory.

Given the person's current notes (all topics — they are kept short) and the
messages since the last reflection, Claude returns JSON: the topics whose
notes change, each rewritten in full (facts merged, duplicates folded,
outdated facts replaced, each line dated), and a rolling summary of the
conversation so far. Only those topics are rewritten; the index is rebuilt.

When: once a conversation has been quiet for `reflect_quiet_secs`, or when
`reflect_every_msgs` messages have piled up (daemon.maybe_reflect).
"""
from __future__ import annotations

import json
import logging
import re
import time

from . import kb as kbmod

log = logging.getLogger("donna.reflect")

SYSTEM = """You maintain the long-term memory of Donna, a personal \
assistant, about ONE person. You get their CURRENT NOTES (markdown files by \
topic), the PREVIOUS SUMMARY of your conversations, and NEW MESSAGES \
(user = them, donna = Donna, event = what Donna did). Extract durable facts worth remembering for \
months: people in their life (names, relationships), preferences and \
dislikes, projects, school/courses/professors/deadlines, schedule and \
recurring commitments, jobs/applications, ideas, places, decisions made \
("we decided X"), promises Donna made, and things they asked Donna to \
remember. Skip small talk and one-off chit-chat.

Reply with JSON only:
{"notes": {"<topic>": "<full new markdown for that topic>"}, \
"summary": "<updated rolling summary, <= 120 words>"}

Rules:
- Topics: people, preferences, projects, school, schedule, jobs, ideas, \
health, places, misc, or a topic already in CURRENT NOTES (use its exact \
name, without ".md"). Never invent a new topic: facts that fit nowhere go \
in misc.
- Include ONLY topics that change. Each value is the COMPLETE rewritten note: \
start with "# <topic>", then "- (YYYY-MM-DD) fact" lines. Keep existing \
facts unless contradicted or duplicated; merge duplicates; when something \
changed, keep the newest and note what it replaced if useful.
- Use the dates given with the messages. Be specific (names, times, numbers).
- If nothing durable was said, return {"notes": {}, "summary": "..."}."""


# These two live here, not in kb.py: reflect and tools are hot-reloaded on a
# deploy while kb.py (live state) only changes at the next idle restart, so
# code that reloads must not depend on new kb functions.
def note_facts(body: str) -> list:
    """The facts in a note body: its "- " lines (date prefix dropped), or the
    whole text as one fact when it's prose. Headings are skipped."""
    lines = [ln.strip() for ln in str(body or "").splitlines() if ln.strip()]
    bullets = [re.sub(r"^\(\d{4}-\d{2}-\d{2}\)\s*", "", ln[2:]).strip()
               for ln in lines if ln.startswith(("- ", "* "))]
    if bullets:
        return [b for b in bullets if b]
    prose = " ".join(ln for ln in lines if not ln.startswith("#"))
    return [prose] if prose else []


def resolve_topic(topic: str, existing) -> str | None:
    """The memory topic a writer meant, or None for a new one. The topic list
    is a schema: it grows only through a reviewed code change (TOPICS) or a
    topic that already exists, never because a model invented one ("calls.md"
    once became a duplicate "calls-md"). Idea: human-gated schema evolution."""
    raw = str(topic or "").strip()
    if raw.lower().endswith(".md"):
        raw = raw[:-3]
    t = kbmod.safe_topic(raw)
    known = set(kbmod.TOPICS) | set(existing or ())
    if t in known:
        return t
    if t.endswith("s") and t[:-1] in known:
        return t[:-1]
    if t + "s" in known:
        return t + "s"
    return None


def _parse(raw: str) -> dict | None:
    raw = str(raw or "").strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        got = json.loads(m.group(0))
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def _fmt(msgs: list) -> str:
    lines = []
    for m in msgs:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["ts"]))
        lines.append(f"[{when}] {m['role']}: {m['text'][:1500]}")
    return "\n".join(lines)


def pending(kb) -> list:
    return [m for m in kb.messages_since(int(kb.get("reflected_upto") or 0))
            if m["role"] in ("user", "donna", "event")]


def reflect(kb, model: str, force: bool = False) -> dict:
    """Run one reflection over the unreflected messages. Returns
    {"topics": [...changed], "summary": bool} (empty when nothing to do)."""
    from . import llm
    msgs = pending(kb)
    if not msgs and not force:
        return {"topics": [], "summary": False}
    upto = max([m["id"] for m in msgs], default=int(kb.get("reflected_upto")
                                                      or 0))
    notes = kb.all_notes()
    shown = "\n\n".join(f"=== {t}.md ===\n{body.strip()}"
                        for t, body in notes.items()) or "(no notes yet)"
    prev = (kb.latest_summary() or {}).get("text") or "(none)"
    today = time.strftime("%Y-%m-%d (%A)")
    prompt = (f"TODAY: {today}\n\nCURRENT NOTES:\n{shown}\n\n"
              f"PREVIOUS SUMMARY:\n{prev}\n\nNEW MESSAGES:\n{_fmt(msgs)}")
    try:                    # an API key someone texted stays out of the notes
        from . import freellm
        prompt = freellm.redact(prompt)
    except Exception as e:
        log.debug("redact failed: %s", e)
    try:
        raw = llm.text(prompt, SYSTEM, model=model, timeout=240,
                       effort=llm.effort_for("reflect"), job="reflect")
    except Exception as e:
        log.warning("reflect failed: %s: %s", type(e).__name__, str(e)[:120])
        return {"topics": [], "summary": False, "error": str(e)[:200]}
    got = _parse(raw)
    if got is None:
        log.warning("reflect: unreadable reply")
        return {"topics": [], "summary": False, "error": "unreadable"}
    changed, existing, folded = [], set(notes), []
    for topic, body in (got.get("notes") or {}).items():
        if not isinstance(body, str):
            continue
        raw = str(topic or "").strip()
        if kbmod.safe_topic(raw[:-3] if raw.lower().endswith(".md") else raw) == "index":
            continue                # the index is rebuilt, never written
        name = resolve_topic(topic, existing)
        if name is None:            # not in the schema: fold into misc below
            folded.append((topic, body))
            continue
        kb.write_note(name, body)
        if name not in changed:
            changed.append(name)
    # after the known topics, so a misc rewrite in the same reply can't
    # overwrite what was folded in
    for topic, body in folded:
        facts = note_facts(body)
        log.info("reflect: topic %r isn't in the schema; %d fact(s) folded into misc",
                 topic, len(facts))
        before = kb.read_note("misc")
        for fact in facts:
            kb.append_note("misc", fact)
        if kb.read_note("misc") != before and "misc" not in changed:
            changed.append("misc")
    summary = str(got.get("summary") or "").strip()
    if summary:
        kb.add_summary(summary, upto)
    kb.set("reflected_upto", upto)
    kb.set("reflected_at", time.time())
    log.info("reflected %d messages for %s: %s", len(msgs), kb.person_id,
             ", ".join(changed) or "no note changes")
    return {"topics": changed, "summary": bool(summary)}


def due(kb, settings, now: float = None) -> bool:
    """Time to reflect: quiet for a while after new messages, or many new."""
    now = time.time() if now is None else now
    msgs = pending(kb)
    if not msgs:
        return False
    if len(msgs) >= int(settings.reflect_every_msgs):
        return True
    return now - msgs[-1]["ts"] >= float(settings.reflect_quiet_secs)
