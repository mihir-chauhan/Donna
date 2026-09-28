"""Deciding which button to press to move an application forward — and when not to.

The autofill engine used to fill one page and stop. Real applications are a
sequence: an Apply button on the posting, then two or three form pages behind a
Next, and a Submit at the end. Walking that sequence means clicking, and
clicking is how an engine that promises never to submit ends up submitting.

So the whole file is one question: is this button safe to press? Three rules do
the work, and the second is the one that matters.

  1. **A stop-listed label ends the walk.** "Submit", "Send application",
     "Finish" — seeing one means this is the last page, so we stop and hand over
     regardless of what else is on it.

  2. **What "Apply" means depends on whether the page has a form.** On a posting
     with no fields, Apply is navigation — it opens the application. On a page
     whose fields we just filled, Apply *is* the submit button, and the label
     tells you nothing. So an Apply-type control is only clickable when the page
     has no fillable fields; once there is a form, only explicit
     Next/Continue-type labels advance. (One narrow exception lives in the
     walk, not here: a posting whose only fields are not an application —
     a resume matcher, at most two boxes, all empty, nothing AJAP filled —
     has its single Apply pressed to open the form. deterministic._walk.)

  3. **Ambiguity stops the walk.** A label that reads as both, no matching
     control, or several equally plausible Next buttons: stop and let the
     human look. The one place a choice is made is between Apply buttons on a
     page with no form — none can send anything, and they open the same
     application — unless there is one per job in a list (`MANY_APPLY`, or a
     page the extension reports as a `listing`), where no rule presses any.

Some postings (Ashby) put the form behind an "Application" *tab* rather than
an Apply button. A tab is page navigation and nothing else, so it gets the
narrowest role there is: it can open the application from a page with no
fields, and it is invisible everywhere else — never a Next, never a submit,
never the label the walk stops at.

Nothing here touches a browser. `decide` takes a page description and returns an
intent, which is what makes the safety rules testable without a page. The walk
never presses a stop-listed control; the one click that submits is the
controller's explicit, bridge-authorized `submit`, after approval.

Going the other way is rarer and gated the same way: only the approval's
re-edit walk (reedit.py) steps Back, to reach an answer you changed on an
earlier page, and only through an exact Back/Previous label that can never
read as a submit (`is_back`).
"""
from __future__ import annotations


import re

# Ends the walk. Deliberately broad — a false stop costs one manual click, a
# false advance sends an application you have not read. This list is the source
# of truth: extension/content.js carries the same phrases and must be kept in
# step with it.
STOP_PHRASES = (
    r"submit",
    r"send\s+application", r"send\s+my\s+application",
    r"finish", r"finish\s+application",
    r"complete\s+application",
    r"confirm\s+and\s+send",
    r"apply\s+now\s+and\s+submit",
)
STOP_RE = re.compile(r"\b(" + "|".join(STOP_PHRASES) + r")\b", re.I)

# Opens an application from a posting. Only ever clicked on a page with no form.
# Kept in step with extension/content.js APPLY_LINK_RE (the ways in it reports;
# tests/test_navigation.py checks). The wording, with whatever is drawn around
# it: "Apply now »", "Apply (opens in a new tab)". Never "Quick Apply" or
# "1-Click Apply": on a board you are signed in to, that one click sends your
# stored profile — it is a submit, not a way in.
OPEN_RE = re.compile(
    r"^[\s\W]{0,4}(apply|apply\s+(now|here|online|today|directly|externally)|"
    r"apply\s+(for|to)\s+(this\s+|the\s+)?(job|position|role|opening|vacancy|"
    r"internship|opportunity|posting|program)(\s+(online|now|here|today))?|"
    r"apply\s+(on|at|via|through)\s+(the\s+)?(company|employer|external|careers?)"
    r"('s)?\s+(web\s?site|site|page|portal)|"
    r"easy\s+apply|"
    r"register\s+(your\s+)?interest|express\s+(your\s+)?interest|"
    r"(start|begin)\s+(your\s+|an?\s+|my\s+|the\s+)?application|start\s+applying|"
    r"continue\s+to\s+(the\s+)?(application|apply)|i['’]?m\s+interested|"
    r"i\s+am\s+interested|apply\s+manually)"
    r"[\s\W]{0,4}(\(?\s*(opens?\s+(in\s+)?(a\s+)?new\s+(tab|window)|external\s+link|"
    r"new\s+(tab|window))\s*\)?)?[\s\W]{0,2}$", re.I | re.ASCII)
# re.ASCII, here and on CONSENT_RE: the page's own guard (content.js pressGuard)
# reads labels with JavaScript's regexes, whose \s and case folding are
# narrower than Python's Unicode ones ("Apply\x1cnow", "Eaſy Apply"). A label
# only Python took for a way in would be pressed with no guard behind it.

# When a page offers several ways in, the one that leads to a plain form.
# Workday's "Start Your Application" dialog offers Autofill with Resume |
# Apply Manually | Use My Last Application: manually is the form AJAP fills
# itself, field by field, instead of a resume parse it would have to undo.
OPEN_PREFERENCE = (
    re.compile(r"apply\s+manually", re.I),
    re.compile(r"(start|begin)\s+(your\s+|an?\s+|my\s+|the\s+)?application|"
               r"start\s+applying|continue\s+to", re.I),
    re.compile(r"^[\s\W]{0,4}apply(\s+now)?[\s\W]{0,4}"
               r"(\(?\s*(opens?|external|new)\b.*)?$", re.I),
    re.compile(r"apply\s+(on|at|via|through)\s|"
               r"apply\s+(here|online|today|directly|externally|for|to)\b", re.I),
    re.compile(r"register|interest|interested", re.I),
    re.compile(r"easy\s+apply", re.I),
)

# This many separate controls with the same Apply label is one per job in a
# list (search results, "similar jobs"), not this job's way in. A posting
# repeats its own Apply at the top, the bottom and in a sticky bar.
MANY_APPLY = 4

# An unselected tab that reveals the application ("Overview | Application").
# Tabs match only this, never OPEN_RE/NEXT_RE/STOP_RE: a tab is navigation
# within the posting, so it is considered only while the page has no fields,
# and only when no ordinary Apply button settles the question first.
TAB_OPEN_RE = re.compile(
    r"^\s*(application|application\s+form|apply|apply\s+now)\s*$", re.I)

# Moves between pages of a form already in progress.
NEXT_RE = re.compile(
    r"^\s*(next|continue|save\s+and\s+continue|next\s+step|proceed|"
    r"save\s+&\s+continue|continue\s+application|save\s+and\s+next|"
    r"next\s+page|continue\s+to\s+next\s+step|review|review\s+(your\s+|my\s+)?application)\s*$",
    re.I)

# Intents `decide` can return.
STOP = "stop"           # terminal page — ping the human
CLICK = "click"         # press control `label` and expect a new page
NOTHING = "nothing"     # no way forward found; park it


class Decision:
    """`final` marks a STOP at the application's own submit control, as opposed
    to a STOP in front of a Next the form will not let us past yet."""

    def __init__(self, intent: str, label: str = "", reason: str = "",
                 final: bool = False):
        self.intent = intent
        self.label = label
        self.reason = reason
        self.final = final

    def __repr__(self):
        return (f"Decision({self.intent!r}, {self.label!r}, {self.reason!r}"
                + (", final=True" if self.final else "") + ")")

    def __eq__(self, other):
        return (isinstance(other, Decision) and self.intent == other.intent
                and self.label == other.label)


# Decoration around a button's words: "Apply now »", "Next →", "‹ Back".
_ARROWS_RE = re.compile(r"^[\s»«›‹→←▸▶►❯❮>]+|[\s»«›‹→←▸▶►❯❮>]+$")


def plain(label: str) -> str:
    """A label without the arrows and chevrons drawn around it."""
    text = (label or "").strip()
    return _ARROWS_RE.sub("", text) or text


def classify(label: str) -> str:
    """What pressing this button would most likely do."""
    text = plain(label)
    if not text:
        return "other"
    if STOP_RE.search(text):
        return "stop"
    if NEXT_RE.match(text):
        return "next"
    if OPEN_RE.match(text):
        return "open"
    return "other"


def preferred_open(labels) -> str | None:
    """The one Apply-type label to press when there are several, by
    OPEN_PREFERENCE. Labels that share the best rank say the same thing in
    other words ("Apply for this job" at the top of a posting, "Apply to this
    position" at the bottom), so the first on the page is taken."""
    hits = best_opens(labels)
    return hits[0] if hits else None


def best_opens(labels) -> list:
    """The Apply-type labels at the best rank OPEN_PREFERENCE finds, in page
    order: one when the page settles it, several when it does not."""
    for rank in OPEN_PREFERENCE:
        hits = list(dict.fromkeys(l for l in labels if rank.search(l or "")))
        if hits:
            return hits
    return []


def is_tab(control: dict) -> bool:
    """A `role=tab` control, as the extension reports it (type "tab")."""
    return (control.get("type") or "").lower() == "tab"


def is_step(control: dict) -> bool:
    """A step of a progress bar, as the extension reports it (type "step"):
    "Privacy Agreement · My Information · … · Review" across the top of a
    form. It shows where you are; it is never a Next, an Apply or a submit."""
    return (control.get("type") or "").lower() == "step"


# Agreeing to the employer's privacy notice or terms, on a page that asks
# nothing else: the gate in front of Phenom's application (Climatek: "I accept" /
# "I refuse"). The same consent AJAP already ticks as a checkbox. Exact
# labels only; never a bare "Accept" or anything in a dialog (a cookie
# banner's); and only before any page of the form has been filled.
CONSENT_RE = re.compile(
    r"^\s*(i\s+(accept|agree|consent|acknowledge)|"
    r"(accept|agree|acknowledge|consent)\s+(and|&)\s+(continue|proceed)|"
    r"i\s+have\s+read\s+and\s+(accept|agree))\s*$", re.I | re.ASCII)


def is_consent(label: str) -> bool:
    """An "I accept" that opens the application — and can never be a submit."""
    text = label or ""
    return bool(CONSENT_RE.match(text)) and not STOP_RE.search(text)


def is_open_tab(label: str) -> bool:
    """A tab label that opens the application — and can never be a submit."""
    text = label or ""
    return bool(TAB_OPEN_RE.match(text)) and not STOP_RE.search(text)


def is_pagination(controls) -> bool:
    """A results list's pager (1 2 3 ... next): its Next shows more jobs, it
    does not move toward any form (Workday's careers home)."""
    numbers = sum(1 for c in controls
                  if re.fullmatch(r"\s*\d{1,3}\s*", c.get("label") or ""))
    return numbers >= 2


def decide(page: dict) -> Decision:
    """Next move for a page.

    `page` is what the extension reports: {"controls": [{"label", "disabled",
    "type", "selected", ...}], "field_count": int, "unfilled_required": int}.
    Controls of type "tab" are set aside before anything is classified.
    """
    enabled = [c for c in (page.get("controls") or []) if not c.get("disabled")]
    # A dialog open over the page is what the page is asking now: its own
    # way forward (Workday's Apply Manually) beats the Apply behind it, which
    # was already pressed. A dialog with no way forward (a cookie banner) is
    # set aside instead.
    enabled = [c for c in enabled if not is_step(c)]
    in_dialog = [c for c in enabled if c.get("dialog") and not is_tab(c)]
    if any(classify(c.get("label")) in ("open", "next", "stop")
           for c in in_dialog):
        enabled = [c for c in enabled if c.get("dialog")]
    controls = [c for c in enabled if not is_tab(c)]
    field_count = int(page.get("field_count") or 0)
    # Unselected tabs that would reveal the application. Only ever consulted
    # below, on a page with no form, after the ordinary Apply buttons.
    tabs = sorted({(c.get("label") or "").strip() for c in enabled
                   if is_tab(c) and not c.get("selected")
                   and not c.get("blocked")
                   and is_open_tab(c.get("label"))})

    kinds = {}
    for control in controls:
        kinds.setdefault(classify(control.get("label")), []).append(
            control.get("label") or "")
    # Ways in the page itself refuses to press (content.js pressGuard): the
    # submit of a form with fields, or a button beside boxes it may send.
    blocked = [c.get("label") or "" for c in controls if c.get("blocked")
               and (classify(c.get("label")) == "open" or is_consent(c.get("label")))]
    free = [c for c in controls if not c.get("blocked")]

    # Rule 1 — a submit button means this is the end of the road, whatever else
    # is on the page. Checked first so it can never be out-voted by a Next.
    if kinds.get("stop"):
        return Decision(STOP, kinds["stop"][0],
                        "submit button present — this is the last page",
                        final=True)

    # Rule 2 — Apply is navigation only while there is no form to submit.
    if field_count == 0:
        consents = list(dict.fromkeys(
            c.get("label") or "" for c in free
            if is_consent(c.get("label")) and not c.get("dialog")))
        if page.get("filled_before") and (kinds.get("open") or consents or blocked):
            # A page with nothing to fill, reached from pages that were
            # filled: its Apply or "I agree" is how this form is sent (a
            # review page whose only button says Apply). Never navigation.
            label = (kinds.get("open") or consents or blocked)[0]
            return Decision(STOP, label, "an Apply after the form's pages "
                                         "is the submit button", final=True)
        # Only what the page will let be pressed is a way in from here on.
        kinds["open"] = [c.get("label") or "" for c in free
                         if classify(c.get("label")) == "open"]
        if blocked and not kinds["open"] and not consents:
            return Decision(STOP, blocked[0],
                            "this Apply may send the boxes beside it — the "
                            "page's own submit, not a way in", final=True)
        if page.get("listing"):
            # Search results or a careers home. Its Apply buttons belong to
            # whichever jobs are listed and its Next pages through them; the
            # navigator and the pilot, who know which job this is, find it.
            return Decision(NOTHING, "", "this is a list of jobs, not the "
                                         "job's own page")
        opens = list(dict.fromkeys(kinds.get("open") or ()))
        crowd = max((int(c.get("count") or 1) for c in free
                     if classify(c.get("label")) == "open"), default=0)
        if crowd >= MANY_APPLY:
            return Decision(NOTHING, "", f"{crowd} Apply buttons with the same "
                                         "label — one per job in a list, not "
                                         "this job's way in")
        if len(opens) == 1:
            return Decision(CLICK, opens[0],
                            "no form on this page, so Apply opens one")
        best = best_opens(opens)
        if len(best) == 1:
            return Decision(CLICK, best[0],
                            f"no form on this page; {best[0]!r} opens it "
                            f"(of {len(opens)} ways in)")
        # No single Apply button, but exactly one tab named for the
        # application: it only switches the posting's view, so it cannot send
        # anything, and the next page is judged from scratch.
        if len(tabs) == 1 and not page.get("filled_before"):
            return Decision(CLICK, tabs[0],
                            "no form on this page; the Application tab shows it")
        if best:
            # Several that say the same thing in other words; with no form
            # here none of them can send anything.
            return Decision(CLICK, best[0],
                            f"no form on this page; {best[0]!r} is the first "
                            f"of {len(best)} buttons that open it")
        if kinds.get("open"):
            return Decision(NOTHING, "",
                            f"{len(kinds['open'])} apply-type buttons — "
                            "cannot tell which one opens the application")
        if len(consents) == 1 and not kinds.get("open"):
            return Decision(CLICK, consents[0],
                            "no form yet; the application starts once its "
                            "privacy notice is accepted")
        if kinds.get("next") and not is_pagination(controls):
            return Decision(CLICK, kinds["next"][0], "no form yet; advancing")
        if kinds.get("next"):
            return Decision(NOTHING, "", "the only Next pages through a list "
                                         "of results — not a way to the form")
        return Decision(NOTHING, "", "no form and nothing that opens one")

    # There is a form. Only an explicit Next advances — an Apply button here is
    # the submit control wearing a different word. Tabs were set aside above,
    # so an "Application" tab can neither advance nor become the stop label.
    if kinds.get("next"):
        if is_pagination(controls):
            return Decision(NOTHING, "", "the only Next pages through a list "
                                         "of results — not a step of the form")
        if len(kinds["next"]) > 1:
            return Decision(NOTHING, "",
                            f"{len(kinds['next'])} next-type buttons — ambiguous")
        if int(page.get("unfilled_required") or 0) > 0:
            return Decision(STOP, kinds["next"][0],
                            f"{page['unfilled_required']} required field(s) "
                            "still empty — answer them before advancing")
        return Decision(CLICK, kinds["next"][0], "form complete; next page")

    if kinds.get("open"):
        return Decision(STOP, kinds["open"][0],
                        "an Apply button on a filled form is the submit button",
                        final=True)

    return Decision(NOTHING, "", "form filled, but no next or submit control")


# Returns to the previous page of a form in progress. Never part of the forward
# walk (`classify` calls it "other"); only the approval's re-edit walk presses
# one, to reach an answer you changed on an earlier page. Exact labels only: a
# "Back to job posting" link leaves the form rather than stepping back in it.
BACK_RE = re.compile(
    r"^\s*(?:<\s*|←\s*|‹\s*)?(back|previous|prev|go\s+back|previous\s+step|"
    r"back\s+to\s+previous\s+step|previous\s+page)\s*$", re.I)


def is_back(label: str) -> bool:
    """A control that steps back one page — and can never be a submit."""
    text = label or ""
    return bool(BACK_RE.match(text)) and not STOP_RE.search(text)


def back_control(page: dict) -> str | None:
    """The one enabled Back-type control on this page, or None (none, or more
    than one — ambiguity stops here as everywhere else)."""
    labels = [c.get("label") or "" for c in page.get("controls") or []
              if not c.get("disabled") and not is_tab(c) and is_back(c.get("label"))]
    return labels[0] if len(set(labels)) == 1 else None


def is_safe_to_click(label: str) -> bool:
    """Last gate before a click actually happens.

    `decide` already refuses these, so reaching here with a stop label means a
    bug upstream — which is exactly when a second check earns its keep. The
    extension applies the same rule again in JavaScript. An Application-tab
    label passes too: it matches only a few exact words, none stop-listed.
    """
    return (classify(label) in ("open", "next") or is_open_tab(label)
            or is_consent(label))


# Anything that might send, pay, agree or throw away, beyond the stop list.
# The navigator (navigator.py) may only press a control this does not match
# while the page holds a form; with no form, Apply-type labels are fine.
RISKY_RE = re.compile(
    r"\b(submit|send|apply|finish|complete|confirm|done|post|publish|pay|"
    r"purchase|buy|order|checkout|delete|remove|withdraw|unsubscribe|decline|"
    r"reject|sign\s+and|agree\s+and)\b", re.I)


def boxes(page: dict) -> int:
    """Everything on the page a person could fill: its fields, and the boxes
    the extension set aside as site furniture (`stray_count`). The count the
    navigator's and the pilot's gate goes by — a "Send" or "1-Click Apply"
    beside a set-aside box is as risky as beside a field."""
    return int(page.get("field_count") or 0) + int(page.get("stray_count") or 0)


def is_safe_nav_click(label: str, field_count: int) -> bool:
    """The gate for a control the navigator chose (no rule chose it).

    Never a stop-listed label. On a page with a form, nothing that reads as
    sending or agreeing to anything either: the navigator is there to find the
    way to a form, not to act on one."""
    text = (label or "").strip()
    if not text or STOP_RE.search(text):
        return False
    if int(field_count or 0) > 0:
        return classify(text) == "next" or not RISKY_RE.search(text)
    return True


def is_safe_to_go_back(label: str) -> bool:
    """The same last gate for the re-edit walk's one other kind of click."""
    return is_back(label) and classify(label) == "other"


# ------------------------------------------------------- sign-in steps
#
# A verification-code or sign-in page stands *before* the application, and its
# button often reads "Submit code" or "Verify" — a word the stop list above
# (rightly) refuses everywhere else. So remote sign-in (remoteauth.py) gets its
# own, narrower gate: these exact labels, and only on a page that reports an
# auth step and holds no application fields at all. A final application page
# fails the second condition whatever its button says.

AUTH_STEPS = ("verify_code", "login", "signup", "sms", "mfa",
              "security_question")

AUTH_STEP_RE = re.compile(
    r"^\s*(verify|verify\s+code|verify\s+email|verify\s+(&|and)\s+continue|"
    r"submit\s+code|submit\s+verification\s+code|confirm|confirm\s+code|"
    r"continue|next|sign\s*in|log\s*in)\s*$", re.I)

# Asks the site to send the code again. Never a step forward in the form.
RESEND_RE = re.compile(
    r"^\s*(resend(\s+(the\s+)?(code|email|sms|text))?|send\s+(it\s+)?again|"
    r"send\s+(a\s+)?new\s+code|request\s+(a\s+)?new\s+code|get\s+(a\s+)?new\s+code|"
    r"didn.?t\s+(get|receive)\s+(a|the|your)\s+code\??(\s+resend)?)\s*$", re.I)


def is_auth_step(state: dict, application_fields: int) -> bool:
    """A sign-in or code page with nothing of the application on it."""
    return state.get("auth") in AUTH_STEPS and int(application_fields or 0) == 0


def auth_step_control(state: dict, application_fields: int) -> str | None:
    """The one enabled control that completes this sign-in step, or None.

    "Verify"/"Submit code"-type labels win over a generic Continue/Next when
    both are there; two different candidates of the same rank is ambiguity."""
    if not is_auth_step(state, application_fields):
        return None
    labels = [(c.get("label") or "").strip() for c in state.get("controls") or []
              if not c.get("disabled") and not is_tab(c)
              and AUTH_STEP_RE.match(c.get("label") or "")]
    specific = [l for l in labels
                if not re.match(r"^\s*(continue|next)\s*$", l, re.I)]
    for group in (specific, labels):
        if len(set(group)) == 1:
            return group[0]
        if group:
            return None
    return None


def is_safe_auth_click(label: str, state: dict, application_fields: int) -> bool:
    """Last gate before a sign-in step's button is pressed."""
    return bool(AUTH_STEP_RE.match(label or "")) and is_auth_step(
        state, application_fields)


def resend_control(state: dict) -> str | None:
    """The page's "Resend code"-type control, if there is exactly one."""
    labels = {(c.get("label") or "").strip() for c in state.get("controls") or []
              if not c.get("disabled") and not is_tab(c)
              and RESEND_RE.match(c.get("label") or "")}
    return labels.pop() if len(labels) == 1 else None
