"""Finding the way to the application form when no rule does.

flow.decide knows the common shapes: an Apply button on a posting, Next
between form pages, Submit at the end. Real postings are messier — a careers
page whose button says "View openings", a "Start Your Application" dialog, a
cookie wall in front of everything, an Apply that only shows a menu. A person
reads the page and picks the obvious thing. So does this: Claude (`claude -p`,
text only, no tools) is shown the page — its URL, title, visible text, the
buttons and the links about applying — and asked for ONE step toward the
application form: press a control, open a link, or give up.

It can only choose from what the page reports, and every choice goes through
flow.is_safe_nav_click (never a submit-like label; on a page with a form,
nothing that reads as sending or agreeing) before the walk acts on it. A link
must be one of the page's own. Nothing here fills a field or submits anything.
"""
from __future__ import annotations


import json
import logging
import re

from . import flow

log = logging.getLogger("ajap.navigator")

NAV_MODEL = "sonnet"
NAV_TIMEOUT_SECS = 90

SYSTEM = """You help an automated job-application assistant move through a \
website to reach the job's APPLICATION FORM (the page with fields for name, \
email, resume and questions). You are shown one page at a time: its URL, \
title, visible text, its buttons, and its links. Choose exactly ONE next step \
that gets closer to that form for the given job:

- {"action": "click", "label": "<exact button label from the list>"}
- {"action": "open", "url": "<exact href from the links list>"}
- {"action": "stop", "why": "<short reason>"}

Rules:
- Only choose a label or URL that appears in the lists, copied exactly.
- NEVER choose anything that submits, sends, finishes or confirms an \
application, pays, deletes or withdraws. The assistant stops before the final \
submit on its own; your job is only to get to the form.
- Prefer the path a careful applicant would take: the posting's own Apply / \
Apply Manually / Register interest / Start application, a link to this exact \
job on the employer's applicant tracking system (Workday, Greenhouse, Lever, \
iCIMS, SmartRecruiters, Taleo, SuccessFactors, Oracle, Eightfold...). Dismiss \
a cookie banner only if it hides everything else.
- On a careers site's list or search page, open the link to this exact job \
if it is listed. Do not page through results (1, 2, next) or press Search \
with an empty box: if the job is not listed, choose stop with why "search" \
(a helper that can type will search for it).
- If the page is for a different job, is closed, or needs something only the \
applicant can give (a CAPTCHA), choose stop.
- If the page already IS the application form, choose stop with why "form".
Reply with the JSON object only."""


class Navigator:
    """One application's navigator: asks Claude, validates the answer."""

    def __init__(self, cfg, listing: dict, runner=None):
        self.cfg = cfg
        self.listing = listing
        self.calls = 0
        self.limit = int(getattr(cfg, "navigator_max_steps", 6) or 0)
        self._run = runner          # tests: fn(prompt, system) -> str
        self.hint = ""              # your note on how to reach this form

    def available(self) -> bool:
        if not getattr(self.cfg, "use_navigator", True) or self.calls >= self.limit:
            return False
        if self._run is not None:
            return True
        from . import claudecode
        return claudecode.available()

    def next_step(self, state: dict, page: dict, tried=(), note: str = ""):
        """("click", label) | ("open", url) | None, with the reason logged."""
        if not self.available():
            return None
        self.calls += 1
        prompt = build_prompt(self.listing, state, page, tried, note,
                              getattr(self, "hint", ""))
        try:
            reply = self._ask(prompt)
        except Exception as e:                       # no model, no step
            log.info("navigator: no answer (%s)", e)
            return None
        step = parse(reply)
        if step is None:
            log.info("navigator: unusable reply %r", (reply or "")[:200])
            return None
        return validate(step, state, page, tried)

    def _ask(self, prompt: str) -> str:
        if self._run is not None:
            return self._run(prompt, SYSTEM)
        from . import claudecode
        return claudecode.run_text(
            prompt, SYSTEM,
            model=getattr(self.cfg, "navigator_model", "") or NAV_MODEL,
            timeout=float(getattr(self.cfg, "navigator_timeout_secs", 0)
                          or NAV_TIMEOUT_SECS))


def build_prompt(listing: dict, state: dict, page: dict, tried=(),
                 note: str = "", hint: str = "") -> str:
    controls = [c for c in state.get("controls") or [] if not c.get("disabled")]
    lines = [
        f"Job: {listing.get('title') or '?'} at {listing.get('company') or '?'}",
        f"Posting we started from: {listing.get('url') or '?'}",
        "",
        f"Current page URL: {state.get('url') or page.get('url') or '?'}",
        f"Title: {state.get('title') or page.get('title') or ''}",
        f"Form fields on this page: {int(state.get('field_count') or 0)}",
    ]
    if state.get("dialog"):
        lines.append("A dialog is open over the page (buttons marked [dialog]).")
    if hint:
        lines.append(f"The applicant's own instruction: {hint}")
    if note:
        lines.append(f"Note: {note}")
    if tried:
        lines.append("Already tried on this page (did not get further): "
                     + "; ".join(str(t) for t in tried))
    lines += ["", "Buttons:"]
    for c in controls[:60]:
        tag = " [dialog]" if c.get("dialog") else ""
        href = f" -> {c['href']}" if c.get("href") else ""
        lines.append(f"- {c.get('label')!s}{tag}{href}")
    lines += ["", "Links:"]
    for link in (page.get("links") or [])[:40]:
        lines.append(f"- {link.get('text') or '(no text)'} -> {link.get('href')}")
    text = (page.get("text") or "")[:3000]
    lines += ["", "Visible text:", text or "(none)"]
    return "\n".join(lines)


def parse(reply: str):
    """The first JSON object in the reply, as a dict, or None."""
    match = re.search(r"\{.*\}", reply or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def validate(step: dict, state: dict, page: dict, tried=()):
    """The step if the page offers it and the gates allow it, else None."""
    action = (step.get("action") or "").lower()
    fields = flow.boxes(state)
    if action == "click":
        wanted = (step.get("label") or "").strip().lower()
        labels = [c.get("label") or "" for c in state.get("controls") or []
                  if not c.get("disabled")]
        label = next((l for l in labels if l.strip().lower() == wanted), None)
        if label is None:
            log.info("navigator: %r is not a control on the page", wanted)
            return None
        if not flow.is_safe_nav_click(label, fields):
            log.warning("navigator: refused %r — reads as a submit", label)
            return None
        if ("click", label) in tried:
            return None
        return ("click", label, step.get("why") or "")
    if action == "open":
        url = (step.get("url") or "").strip()
        known = {l.get("href") for l in page.get("links") or []}
        known |= {c.get("href") for c in state.get("controls") or [] if c.get("href")}
        known |= set(state.get("frames") or [])
        if url not in known or not url.lower().startswith(("http://", "https://")):
            log.info("navigator: %r is not a link on the page", url[:120])
            return None
        if ("open", url) in tried:
            return None
        return ("open", url, step.get("why") or "")
    log.info("navigator: stop — %s", step.get("why") or "no reason given")
    return None
