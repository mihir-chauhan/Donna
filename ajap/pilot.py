"""The pilot: a person's eyes for pages no rule understands.

flow.decide knows the usual shapes and the navigator (navigator.py) reads a
page's text and links. Some pages beat both: an Apply that is a picture, a
careers portal that wants the job searched for, a button drawn inside a web
component, a menu that has to be opened first. A person would just look. So
does this: the extension numbers every clickable thing on the page and draws
the numbers on it (content.js `marks`), takes a screenshot, and Claude
(`claude -p`, with the picture) picks ONE step toward the application form:

    click a number | type into a search box | open a link | scroll | go back |
    wait | stop, saying why (the form is here, the job closed, a CAPTCHA...)

Every step is checked here before the walk takes it: the number must be on
the page, a click must pass flow.is_safe_nav_click (never a submit, never
"agree" on a form), typing is only for a search box, and a link must be one
the page shows. content.js refuses a submit-like click a second time. The
pilot never fills an application field and never submits anything.

When there is no picture (a hidden window Chrome will not capture), the same
question is asked with the numbered list alone.
"""
from __future__ import annotations

import base64
import json
import logging
import re

from . import flow

log = logging.getLogger("ajap.pilot")

# On a page with a form, the pilot never agrees, consents or certifies
# anything for you (a cookie banner aside): those are answers, not navigation.
AGREE_RE = re.compile(r"\b(agree|accept|consent|certify|acknowledge|attest|"
                      r"authori[sz]e|i\s+understand)\b", re.I)
COOKIE_RE = re.compile(r"cookie", re.I)

PILOT_MODEL = "sonnet"
PILOT_TIMEOUT_SECS = 120

# Why a pilot stopped, in words for the person reading the packet.
STOP_REASONS = {
    "form": "this looks like the application form",
    "closed": "the posting looks closed",
    "captcha": "a CAPTCHA or bot check is in the way",
    "login": "it needs a sign-in AJAP doesn't have",
    "wrong_job": "the page is for a different job",
    "blocked": "the site blocked the automated browser",
    "other": "it couldn't see a way on",
}

SYSTEM = """You are the eyes of an automated job-application assistant. Your \
only job is to get from the current web page to the APPLICATION FORM for one \
specific job (the page with fields for name, email, resume, questions). You \
see a screenshot where every clickable element has an orange number, plus the \
same elements as a numbered list. Choose exactly ONE next step:

{"action": "click", "mark": <number>, "why": "..."}
{"action": "type", "mark": <number>, "text": "<search words>", "enter": true, "why": "..."}
{"action": "open", "url": "<a link from the list>", "why": "..."}
{"action": "scroll", "why": "..."}
{"action": "back", "why": "..."}
{"action": "wait", "why": "the page is still loading"}
{"action": "stop", "reason": "form|closed|captcha|login|wrong_job|blocked|other", \
"evidence": "<exact words from the page that prove it>", "why": "..."}

Rules:
- NEVER choose anything that submits, sends, finishes or confirms an \
application, pays, deletes or withdraws. Only get TO the form.
- Prefer, in order: the job's own Apply / Apply now / Apply Manually / Start \
application / I'm interested; "Apply on company website"; a link to this \
exact job on the employer's applicant tracking system (Workday, Greenhouse, \
Lever, iCIMS, SmartRecruiters, Taleo, Ashby, SuccessFactors, Oracle...). \
Accept or close a cookie banner or pop-up only when it covers what you need.
- On a careers site's search page, type the job title into its search box \
("type", enter true), then open the matching job.
- "type" is only for a search box, never for application questions.
- If the application form is already on screen (name/email/resume fields), \
choose stop with reason "form".
- If the page says the job is closed, expired or no longer accepting \
applications, choose stop "closed" and quote those words as evidence.
- A CAPTCHA, "press and hold", "verify you are human" or "access restricted" \
page: stop "captcha" (or "blocked").
- A sign-in or create-account page: stop "login" (the assistant handles it).
- Do not repeat a step listed under "Already tried".
Reply with the JSON object only."""


class Pilot:
    """One application's pilot: looks at the page, asks Claude, checks the
    answer. `runner(prompt, system, image_bytes_or_None) -> str` for tests."""

    def __init__(self, cfg, listing: dict, hint: str = "", runner=None):
        self.cfg = cfg
        self.listing = listing
        self.hint = (hint or "").strip()
        self.calls = 0
        self.limit = int(getattr(cfg, "pilot_max_steps", 10) or 0)
        self.stop_reason = ""       # a STOP_REASONS key once it has stopped
        self.stop_why = ""
        self.evidence = ""
        self._run = runner

    def available(self) -> bool:
        if not getattr(self.cfg, "use_pilot", True) or self.calls >= self.limit:
            return False
        if self._run is not None:
            return True
        from . import claudecode
        return claudecode.available()

    # ----------------------------------------------------------- looking

    @staticmethod
    def look(bridge, screenshot: bool = True) -> dict:
        """The page as the pilot sees it: {"marks": [...], "image": bytes|None,
        "url", "title", ...}. The numbers are drawn only for the screenshot."""
        view = bridge.run_command("marks", {"overlay": screenshot},
                                  timeout=20.0) or {}
        view["image"] = None
        if screenshot and view.get("marks") is not None:
            shot = bridge.run_command("screenshot", {}, timeout=20.0) or {}
            view["image"] = decode_image(shot.get("image"))
            bridge.run_command("unmark", {}, timeout=10.0)
        return view

    # ---------------------------------------------------------- deciding

    def next_step(self, state: dict, view: dict, page: dict = None,
                  tried=(), note: str = "", advance: bool = False):
        """One checked step, or None (see stop_reason for why it stopped).

        advance: the fields on this page are already filled and the rules
        found no Next — look for the control that moves the application on
        (a Next drawn inside a web component, an arrow, one below the fold)
        instead of stopping at "the form is here"."""
        self.stop_reason = self.stop_why = self.evidence = ""
        if not self.available() or (view or {}).get("marks") is None:
            return None
        self.calls += 1
        prompt = build_prompt(self.listing, state, view, page or {}, tried,
                              note, self.hint, advance=advance)
        try:
            reply = self._ask(prompt, view.get("image"))
        except Exception as e:                      # no model, no step
            log.info("pilot: no answer (%s)", e)
            self.stop_reason, self.stop_why = "other", f"no answer from Claude ({e})"
            return None
        step = parse(reply)
        if step is None:
            log.info("pilot: unusable reply %r", (reply or "")[:200])
            return None
        checked = validate(step, state, view, page or {}, tried, advance=advance)
        if checked is None and (step.get("action") or "").lower() == "stop":
            reason = str(step.get("reason") or "other").lower()
            self.stop_reason = reason if reason in STOP_REASONS else "other"
            self.stop_why = str(step.get("why") or "")[:300]
            self.evidence = str(step.get("evidence") or "")[:300]
            log.info("pilot: stop (%s) — %s", self.stop_reason, self.stop_why)
        return checked

    def _ask(self, prompt: str, image) -> str:
        if self._run is not None:
            return self._run(prompt, SYSTEM, image)
        from . import claudecode
        model = getattr(self.cfg, "pilot_model", "") or PILOT_MODEL
        timeout = float(getattr(self.cfg, "pilot_timeout_secs", 0)
                        or PILOT_TIMEOUT_SECS)
        if image:
            try:
                return claudecode.run_vision(prompt, SYSTEM, image, model=model,
                                             timeout=timeout)
            except Exception as e:
                log.info("pilot: the picture did not go through (%s); "
                         "asking with the list alone", e)
        return claudecode.run_text(prompt, SYSTEM, model=model, timeout=timeout)

    def closed_evidence_holds(self, page_text: str) -> bool:
        """A "closed" stop is only believed when the words it quotes are on
        the page: a closed job is skipped, and a wrong skip loses a job."""
        quote = " ".join(self.evidence.lower().split())
        text = " ".join((page_text or "").lower().split())
        return (len(quote) >= 8 and quote in text and bool(re.search(
            r"no longer|closed|expired|filled|not accepting|isn.t available|"
            r"not available|removed|does not exist", quote)))


def decode_image(data) -> bytes | None:
    """A data: URL (what captureVisibleTab gives) or base64 -> bytes."""
    if not data or not isinstance(data, str):
        return None
    if data.startswith("data:"):
        data = data.split(",", 1)[-1]
    try:
        raw = base64.b64decode(data, validate=False)
    except (ValueError, TypeError):
        return None
    return raw if len(raw) > 100 else None


# Added to the question when the page's fields are already filled (see
# Pilot.next_step's `advance`).
ADVANCE = """The assistant has ALREADY FILLED the application fields on this \
page, and found no button to go on. This time, do not stop with "form": find \
the control that moves the application to its NEXT page or section — "Next", \
"Continue", "Save and Continue", "Review", "Next step", an arrow — often at the \
bottom of the page (scroll to find it). Never a final Submit / Send / Apply \
that sends the application: if that is the only way on, stop with reason \
"form" and say so."""


def build_prompt(listing: dict, state: dict, view: dict, page: dict,
                 tried=(), note: str = "", hint: str = "",
                 advance: bool = False) -> str:
    lines = [
        f"Job: {listing.get('title') or '?'} at {listing.get('company') or '?'}",
        f"Posting we started from: {listing.get('url') or '?'}",
        "",
        f"Current page: {view.get('url') or state.get('url') or '?'}",
        f"Title: {view.get('title') or state.get('title') or ''}",
        f"Application fields AJAP can read here: {int(state.get('field_count') or 0)}",
    ]
    if advance:
        lines += ["", ADVANCE, ""]
    if hint:
        lines.append(f"The applicant's own instruction: {hint}")
    if note:
        lines.append(f"Why you are being asked: {note}")
    if tried:
        lines.append("Already tried here (did not get further): "
                     + "; ".join(str(t) for t in tried))
    if not view.get("image"):
        lines.append("(No screenshot this time: use the list.)")
    scroll = view.get("scroll") or [0, 0]
    height = view.get("page_height") or 0
    port = view.get("viewport") or [0, 0]
    if height and port and port[1]:
        lines.append(f"Scrolled to {scroll[1]}px of a {height}px page "
                     f"(window {port[1]}px tall).")
    lines += ["", "Numbered elements (number: kind 'label' [notes]):"]
    for m in (view.get("marks") or [])[:150]:
        notes = []
        if not m.get("in_view"):
            notes.append("off-screen")
        if m.get("dialog"):
            notes.append("in dialog")
        if m.get("disabled"):
            notes.append("disabled")
        if m.get("value"):
            notes.append(f"value={m['value']!r}")
        if m.get("href"):
            notes.append(f"-> {m['href'][:140]}")
        kind = m.get("role") or m.get("tag") or "?"
        if m.get("type") and m.get("tag") == "input":
            kind = f"input[{m['type']}]"
        lines.append(f"{m.get('i')}: {kind} {m.get('label')!r}"
                     + (f" [{', '.join(notes)}]" if notes else ""))
    text = (page.get("text") or "")[:2500]
    if text:
        lines += ["", "Page text (start):", text]
    return "\n".join(lines)


def is_way_on(label: str) -> bool:
    """A control that moves a filled form to its next page and nothing else:
    one of flow's Next labels, or an arrow with no words on it."""
    text = (label or "").strip()
    if not text or flow.STOP_RE.search(text):
        return False
    if flow.classify(text) == "next":
        return True
    return not re.search(r"[^\W\d_]", text) and bool(
        re.search(r"[→›»>▸▶►❯]", text))


def parse(reply: str):
    match = re.search(r"\{.*\}", reply or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _mark(view: dict, number):
    try:
        number = int(number)
    except (TypeError, ValueError):
        return None
    return next((m for m in view.get("marks") or [] if m.get("i") == number),
                None)


def validate(step: dict, state: dict, view: dict, page: dict, tried=(),
             advance: bool = False):
    """The step as the walk takes it, or None:

        ("mark", i, label, why) | ("type", i, label, text, enter, why) |
        ("open", url, why) | ("scroll", "", why) | ("back", "", why) |
        ("wait", "", why)

    advance: the page is a form AJAP has just filled. There a click may only
    be on a control that reads as Next (flow.classify) or is a bare arrow:
    "Join", "Register", "Enviar" on a filled form send it, and a list of
    risky English words is no gate against that. Nothing is typed or opened
    from a filled form either.
    """
    action = (step.get("action") or "").lower()
    why = str(step.get("why") or "")[:200]
    fields = flow.boxes(state)
    if action == "click":
        mark = _mark(view, step.get("mark"))
        if mark is None:
            log.info("pilot: %r is not a number on the page", step.get("mark"))
            return None
        label = mark.get("label") or ""
        if mark.get("disabled"):
            return None
        if mark.get("tag") == "input" and mark.get("type") in ("submit", "image"):
            if flow.STOP_RE.search(label):
                return None
        if not label or flow.STOP_RE.search(label) \
                or not flow.is_safe_nav_click(label, fields) \
                or (fields and AGREE_RE.search(label) and not COOKIE_RE.search(label)):
            log.warning("pilot: refused to click %r", label)
            return None
        if ("mark", label) in tried or ("click", label) in tried:
            return None
        if advance and (not is_way_on(label) or (
                flow.classify(label) != "next"
                and str(mark.get("type") or "").lower() in ("submit", "image"))):
            # ...and an arrow with no words on a submit-type control may be
            # the form's own submit.
            log.warning("pilot: refused %r on a filled form — not a Next", label)
            return None
        return ("mark", mark["i"], label, why)
    if advance and action in ("type", "open"):
        return None
    if action == "type":
        mark = _mark(view, step.get("mark"))
        text = " ".join(str(step.get("text") or "").split())[:120]
        if mark is None or not text or mark.get("tag") not in ("input", "textarea") \
                or mark.get("type") == "password":
            return None
        if ("type", mark.get("label"), text) in tried:
            return None
        return ("type", mark["i"], mark.get("label") or "", text,
                bool(step.get("enter", True)), why)
    if action == "open":
        url = (step.get("url") or "").strip()
        known = {m.get("href") for m in view.get("marks") or [] if m.get("href")}
        known |= {l.get("href") for l in page.get("links") or []}
        known |= set(state.get("frames") or [])
        if url not in known or not url.lower().startswith(("http://", "https://")):
            log.info("pilot: %r is not a link on the page", url[:120])
            return None
        if ("open", url) in tried:
            return None
        return ("open", url, why)
    if action in ("scroll", "back", "wait"):
        limit = {"scroll": 3, "back": 1, "wait": 2}[action]
        if sum(1 for t in tried if tuple(t)[:1] == (action,)) >= limit:
            return None
        return (action, "", why)
    return None
