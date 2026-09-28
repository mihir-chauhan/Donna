"""The default engine: walk the application, fill it, stop at the final Submit.

Everything here goes through the Chrome extension's command channel: nothing
takes a screenshot, touches the mouse, or needs an API key. One pass over an
application is

  1. read the page (`page_state`): a sign-in wall is handled with the stored
     credentials, a verification code or CAPTCHA is handed to you;
  2. `autofill_now` fills everything `fieldmap` can prove from the profile and
     remembered answers;
  3. whatever is left goes, in order, to answers recorded earlier for this
     application, the Q&A memory, the cover letter, and only then Claude
     (`claude -p`, see localai) — every model answer flagged for review;
  4. `flow.decide` picks Next (click it, repeat) or Submit (stop).

This engine never presses Submit. It returns `prepared` in front of it, with
every answer it wrote and its own verdict on whether the form is fully
confident; the controller decides between auto-submitting and asking you. A
form it could not finish comes back `needs_review` with what is left recorded
in the Needs Review list.
"""
from __future__ import annotations


import logging
import os
import re
import time

from . import accounts, config, flow, remoteauth
from .agent import AgentResult

log = logging.getLogger("ajap.deterministic")

# Polled in slices rather than one long block so Stop/Skip stay responsive.
_POLL_SLICE = 0.5

# Review-item kinds that stand between a filled form and submitting it.
BLOCKER_KINDS = ("blocker",) + remoteauth.AUTH_KINDS

# A sign-in that bounces back to the sign-in page this often is not going to
# work. (Following a form's own "Sign in" / "Create account" link does not
# count.)
_MAX_SIGN_INS = 3

# After a sign-up: the site emailed a link that must be clicked first.
_VERIFY_LINK_RE = re.compile(
    r"verif(y|ication)\s+(link|e-?mail)|(check|go\s+to)\s+your\s+(e-?mail|inbox)|"
    r"(sent|emailed)\s+(you\s+)?(an?\s+)?(e-?mail|link)|verify\s+your\s+"
    r"(e-?mail|account)|activate\s+your\s+account|account\s+(is\s+|has\s+)?"
    r"not\s+(yet\s+|been\s+)?(verified|activated)|may\s+need\s+verification|"
    r"resend\s+(account\s+)?(verification|activation)", re.I)
# This many sign-ins in a row with no answer from the page, and AJAP stops
# pressing on that site (see _silent).
_MAX_SILENT = 2

# A sign-up refused because the email already has an account. Matched
# against the page's errors only: "Already have an account? Sign in" sits on
# every sign-up form, and reading it as a refusal sent BirchTech's new
# account to a sign-in that could not work.
_EXISTS_RE = re.compile(
    r"already\s+(exists|registered|in\s+use|taken|been\s+registered|has\s+an\s+account)|"
    r"account\s+(with\s+(this|that|the)\s+e-?mail(\s+address)?\s+)?already\s+exists|"
    r"e-?mail\s+(address\s+)?(is\s+)?already|user\s+(already\s+exists|exists)|"
    r"(an?\s+)?account\s+(is\s+)?already\s+(associated|linked|registered)", re.I)

# A control that only exists while a file is on its way up.
_UPLOADING_RE = re.compile(r"\b(cancel\s+upload(ing)?|uploading)\b", re.I)

# The same page seen this often means the walk is going round in circles.
_MAX_VISITS = 5

# store.meta key (+ listing id) for your note on how to get to this job's form.
HINT_KEY = "hint:"

# Credential statuses that mean the account exists: a sign-up form is then
# the wrong door, and its "Sign in" link the right one.
_HAVE_ACCOUNT = ("created", "signed_in", "user_provided")
# ... and "unverified": made, waiting on the link in its email.

# page_state's `auth` for a step only you can finish -> (review-item kind,
# what to tell you). Each can be done from the review page.
_AUTH_STEPS = {
    "verify_code": ("verify", "The site sent a verification code to your "
                              "email — enter it on the review page or in the "
                              "tab"),
    "sms": ("sms", "The site texted a code to your phone — enter it on the "
                   "review page or in the tab"),
    "mfa": ("mfa", "The site wants the code from your authenticator app — "
                   "enter it on the review page or in the tab"),
    "security_question": ("security_question", "The site asks a security "
                                               "question — answer it on the "
                                               "review page or in the tab"),
}


def _norm(label) -> str:
    return " ".join(str(label or "").lower().split())


def _is_cover_letter(field: dict) -> bool:
    return "cover letter" in _norm(field.get("label"))


def needs_writing(answer: dict) -> bool:
    """Whether a recorded answer is not (yet) what the form holds: you edited
    it in review, or Request changes revised it."""
    return answer.get("source") == "user" or bool(answer.get("revised"))


class AutofillAgent:
    """Deterministic fill plus the local leftovers pass. Same interface as the
    model-driven engines: .apply(listing, resume) -> AgentResult, .usage."""

    # The controller builds a screen executor and an API client only for
    # engines that need one; this one needs neither.
    needs_desktop = False

    def __init__(self, store, cfg, bridge, control=None, on_event=None,
                 known_answers=None):
        """known_answers: answers recorded for this application earlier (the
        refill after its tab was lost). They are reused before anything is
        asked again, and an answer you edited (source "user") also overrides
        whatever the extension fills into that field."""
        self.store = store
        self.cfg = cfg
        self.bridge = bridge
        self.control = control
        self.on_event = on_event or (lambda e: None)
        self.known = {_norm(a.get("label")): a for a in (known_answers or [])
                      if a.get("label")}
        # No model is billed, so there is nothing to price: pricing.cost_usd()
        # returns None for empty usage and the cost column stays blank.
        self.usage = {}
        self.turns = 0
        self._answerer_obj = None
        self._answerer_tried = False
        self._posting_text = None
        self._cover_letter = None
        self._answers: list = []
        self._sign_ins = 0
        # Form links followed on an account wall: "login" (the sign-up form's
        # Sign in), "signup" (the sign-in form's Create account). Each once.
        self._switched: set = set()
        self._page_url = ""
        self._pilot = None
        self._pilot_said = ""
        self._unreadable_form = False
        self._trail = None
        self._hint = ""
        # Sign-in bookkeeping: when the account wall was pressed (a code it
        # emails is newer than that), and the inbox (None = not looked up
        # yet, False = none).
        self._auth_started = 0.0
        self._mailbox = None
        self._code_tries = 0
        self._codes_used: set = set()
        # The controller's way to open the posting again in a fresh window
        # (callable(url)), for a page that stopped answering. None in tests.
        self.reopen = None
        # Set by the controller on a resume: the walk carries on in the tab
        # the last pass left open, rather than in a posting opened again.
        self.held_tab = False
        self._after_fill = False    # see _page_state

    # ------------------------------------------------------------------ apply

    def apply(self, listing: dict, resume: bool = False) -> AgentResult:
        if self.bridge is None:
            return AgentResult(
                "needs_review",
                "no autofill bridge — this engine is the extension; enable "
                "enable_autofill_bridge and load extension/ in Chrome")
        # Review items describe the tab as this pass finds it. Anything you
        # answered is already in Q&A memory; anything still open is found again.
        self.store.clear_review_items(listing["id"])
        try:
            # What you told AJAP about this job ("click Apply first"): the
            # navigator and the pilot read it.
            self._hint = self.store.meta_get(HINT_KEY + listing["id"], "") or ""
        except Exception:
            self._hint = ""
        try:
            from .trail import Trail
            self._trail = Trail(listing["id"], getattr(self.store, "data_dir", None)
                                or getattr(self.cfg, "data_dir", "") or None,
                                fresh=not resume)
            self._trail.add("opened the posting" if not resume else
                            "carried on from the held tab", url=listing.get("url", ""))
        except Exception as e:
            log.info("no trail for %s: %s", listing.get("id"), e)
            self._trail = None
        if resume:
            # Carry on from the last pass: keep what it wrote, and reuse it if
            # the tab has to be filled again from the start.
            previous = self.store.application(listing["id"]) or {}
            self._answers = list(previous.get("answers") or [])
            for answer in self._answers:
                self.known.setdefault(_norm(answer.get("label")), answer)
        # Carrying on in the tab the last pass left open (the controller says
        # so): that page may be the form's last, where an Apply is the submit.
        # A posting opened again is not.
        self._after_fill = bool(resume and self.held_tab)
        if getattr(self.cfg, "walk_pages", True):
            result = self._walk(listing)
        else:
            result = self._single_page(listing)
        result.answers = list(self._answers)
        # The page the walk ended on: which site this application is really
        # on (packet.site_kind), whatever the posting's own link said.
        result.url = result.url or self._page_url
        if self._answers:
            self.store.set_answers(listing["id"], self._answers)
        self.turns = result.turns = 1
        return result

    # -------------------------------------------------------------- the walk

    def _walk(self, listing: dict) -> AgentResult:
        """Advance page by page until the submit control is on screen.

        The rules (flow.decide) take the common steps; an ATS form embedded in
        an iframe is opened in the tab. Where the rules see no way on — or
        their click did not change the page — the navigator (Claude, reading
        the page's text) and then the pilot (Claude, looking at a screenshot
        with every control numbered: pilot.py) pick the next step. When they
        cannot either, the walk tries again differently (reload a page that
        drew nothing, go back to the posting) before it parks with a reason a
        person can read. Every step goes into the job's trail (trail.py)."""
        max_pages = int(getattr(self.cfg, "max_pages_per_application", 8))
        # Getting in can take a few hops of its own (a board, the employer's
        # careers page, a dialog) before the form's pages start.
        max_steps = (max_pages + int(getattr(self.cfg, "navigator_max_steps", 6) or 0)
                     + int(getattr(self.cfg, "pilot_max_steps", 10) or 0) + 2)
        pages = steps = 0
        last_print = None
        tried: dict = {}            # page fingerprint -> steps taken there
        visits: dict = {}           # page fingerprint -> times seen
        rendered: set = set()       # pages given time to finish rendering
        retried: set = set()        # strategies used: ("reload", url), "restart"
        dead: set = set()           # pages where a click changed nothing
        clicked_last = False
        went_to_board = False
        navigator = None
        frames_opened: set = set()  # ATS frames opened ahead of stray boxes

        while pages < max_pages and steps < max_steps:
            if self._interrupted():
                return self._interrupted_result()

            state = self._page_state(long=steps > 0, first=steps == 0)
            if state is None:
                if steps == 0:
                    return self._no_page()
                state = self._recover(listing, retried)
                if state is None:
                    return self._park(
                        listing, {},
                        f"The page stopped answering after step {steps} "
                        f"(form page {pages + 1}): it probably moved to a "
                        "sign-in page or a site the AJAP extension can't "
                        "reach. I waited, then reopened the posting, and it "
                        "still didn't come back.")

            if state.get("closed"):
                board = listing.get("board_url") or ""
                if board and board != listing.get("url") and not went_to_board:
                    # The employer link found for a board posting is an old,
                    # closed copy; the board's own posting is still up, and
                    # its Apply leads to the live one.
                    went_to_board = True
                    self._log(listing, "the employer link is closed — going "
                                       "back to the posting it was found on")
                    if (self.bridge.run_command("navigate", {"url": board},
                                                timeout=30.0) or {}).get("clicked"):
                        last_print = None
                        self._settle_after(state)
                        continue
                # A stale queue entry, not something for you to handle.
                why = "the posting has closed (the page says it is no longer open)"
                self._step(state, pages, "posting closed", why)
                self._log(listing, why)
                return AgentResult("skipped", why)

            if state.get("bot_wall"):
                self._step(state, pages, "stopped at a bot check", state.get("url"))
                return self._block(
                    listing, state, "captcha",
                    f"{_host(state.get('url'))} put up a bot check (\"verify "
                    "you're human\" / access restricted) in front of the "
                    "application — open the tab, get past it, then press "
                    "Continue")

            auth = state.get("auth")
            if auth in _AUTH_STEPS:
                kind, why = _AUTH_STEPS[auth]
                self._step(state, pages, f"sign-in step: {auth}", why)
                if kind == "verify" and self._code_from_email(listing, state):
                    steps += 1
                    last_print = None
                    continue
                return self._block(listing, state, kind, why)
            if auth in ("login", "signup"):
                self._step(state, pages, f"{auth} page", "using the saved account"
                           if auth == "login" else "creating an account")
                parked = self._sign_in(listing, state)
                if parked is not None:
                    return parked
                steps += 1
                continue

            steps += 1
            if self._posting_text is None:
                self._posting_text = self._read_posting()

            frame = _frame_before_stray_fields(state, frames_opened)
            if frame:
                # The employer's ATS form is in a frame, and the box or two
                # on the page around it (a footer's "text me the app") are
                # not the application: open the frame instead of filling
                # them. Loading a page submits nothing.
                frames_opened.add(frame)
                self._log(listing, "the form is in an ATS frame — opening it "
                                   "rather than the page's own stray box(es)")
                self._step(state, pages, f"open {frame!r}",
                           "the application form is in a frame from the "
                           "employer's ATS")
                if (self.bridge.run_command("navigate", {"url": frame},
                                            timeout=30.0) or {}).get("clicked"):
                    last_print = None
                    self._settle_after(state)
                    continue

            labels = ()
            nav_only = None             # an Apply to press without the submit pass
            wrote = False               # did the fill put anything on this page
            self._page_url = state.get("url") or ""
            if state.get("field_count"):
                pages += 1
                report = self._autofill(listing)
                self._process(listing, report, pages)
                seen = int(state.get("field_count") or 0)
                for _ in range(2):
                    # A form that grows as it is filled (a country that
                    # reveals the address fields, "Yes" that opens a
                    # follow-up): fill the new fields too.
                    grown = self._page_state() or {}
                    if int(grown.get("field_count") or 0) <= seen \
                            or not int(grown.get("unfilled_required") or 0):
                        break
                    seen = int(grown.get("field_count") or 0)
                    self._log(listing, "more fields appeared — filling them")
                    more = self._autofill(listing)
                    self._process(listing, more, pages)
                    report = {"filled": (report.get("filled") or [])
                              + (more.get("filled") or []),
                              "unfilled": more.get("unfilled") or []}
                self._verify_page(listing, pages)
                self._capture_page(listing, pages)
                labels = tuple(sorted(
                    _norm(f.get("label")) for f in
                    (report.get("filled") or []) + (report.get("unfilled") or [])))
                wrote = bool(report.get("filled")) or any(
                    s.get("filled") for s in report.get("file_slots") or [])
                state = self._after_uploads(listing, self._page_state() or state)

            # A click that did not move the form. Compared on the form rather
            # than the URL: single-page apps keep one URL for every step.
            fingerprint = (state.get("fingerprint") or state.get("url") or "",
                           int(state.get("field_count") or 0),
                           tuple(c.get("label") or ""
                                 for c in state.get("controls") or []),
                           labels)
            unchanged = fingerprint == last_print
            last_print = fingerprint
            if unchanged and clicked_last:
                dead.add(fingerprint)
            clicked_last = False
            done_here = tried.setdefault(fingerprint, [])
            visits[fingerprint] = visits.get(fingerprint, 0) + 1
            if visits[fingerprint] > _MAX_VISITS:
                return self._park(
                    listing, state,
                    f"Going round in circles on {_host(state.get('url'))}: "
                    f"every way on led back to the same page "
                    f"({visits[fingerprint] - 1} times).")

            decision = flow.decide(state)
            if decision.intent == flow.STOP and decision.final and not pages \
                    and not int(state.get("field_count") or 0) and not self._answers:
                # A submit-like button on a page where no application form
                # was ever filled: an error page's "Submit feedback", a
                # site-search form. Not the application's last page.
                decision = flow.Decision(
                    flow.NOTHING, "", f"{decision.label!r} is here, but no "
                    "application form has been filled yet")
            if decision.intent == flow.STOP and decision.final and pages == 1 \
                    and flow.classify(decision.label) == "open" \
                    and not self._answers and not wrote \
                    and int(state.get("field_count") or 0) <= 2 \
                    and not int(state.get("unfilled_required") or 0) \
                    and ("click", decision.label) not in done_here \
                    and _matcher_site(state.get("url")) \
                    and self._only_way_in(state, decision.label) \
                    and self._only_empty_uploads():
                # An Apply button beside an upload that is not an
                # application: Eightfold's "upload your resume to see how
                # you match" on the posting. Only on the sites known to do
                # this (ats.APPLY_BESIDE_UPLOAD), and only when the page has
                # no box to type in, at most two empty upload slots, nothing
                # AJAP filled and one way in. The press goes without the
                # submit pass (navigation_only), so an Apply that posts a
                # form is stopped by the interlock; one that sends from a
                # script would not be, which is why this is not a rule for
                # every site.
                decision = flow.Decision(
                    flow.CLICK, decision.label, "nothing on this page was "
                    "part of an application, so Apply opens the form")
                nav_only = decision.label
            self._log(listing, f"page {pages or 1}: {decision.intent} "
                               f"{decision.label!r} — {decision.reason}")
            self._step(state, pages, f"{decision.intent} {decision.label!r}"
                       if decision.label else decision.intent, decision.reason,
                       shot=True)

            if decision.intent == flow.STOP and decision.final:
                return self._ready(listing, state, decision)
            if decision.intent == flow.STOP:
                # A Next the form will not let us past yet: that is for you.
                return self._park(listing, state, decision.reason)
            if state.get("captcha"):
                return self._block(listing, state, "captcha",
                                   f"{_host(state.get('url'))} showed a CAPTCHA "
                                   "— solve it in the tab, then press Continue")

            step = None
            looping = visits[fingerprint] >= 3
            if decision.intent == flow.CLICK and not looping and \
                    ("click", decision.label) not in done_here:
                step = ("click", decision.label, decision.reason)
            if step is None and not int(state.get("field_count") or 0):
                frame = next((f for f in state.get("frames") or []
                              if ("open", f) not in done_here), None)
                if frame:
                    step = ("open", frame, "the application form is in a frame "
                                           "from the employer's ATS")
            if step is None and not unchanged and not int(
                    state.get("field_count") or 0) and \
                    state.get("url") not in rendered:
                # A page that is still drawing itself (a careers SPA) looks
                # empty for a few seconds. Give it one chance to finish
                # before deciding there is no way on.
                rendered.add(state.get("url"))
                if self._settle_after(state):
                    last_print = None
                    continue
            note = ("AJAP keeps coming back to this page" if looping else
                    "the last step did not change the page" if unchanged
                    else decision.reason)
            if step is None and not looping:
                if navigator is None:
                    from .navigator import Navigator
                    navigator = Navigator(self.cfg, listing)
                    navigator.hint = self._hint
                page = self._page_text()
                step = navigator.next_step(state, page, tuple(done_here), note)
                if step is not None:
                    self._log(listing, f"navigator: {step[0]} {step[1]!r}"
                                       + (f" — {step[2]}" if step[2] else ""))
            if step is None:
                # A page whose fields were just filled but that shows no Next
                # (a web-component form: SmartRecruiters behind Medivo): the
                # pilot looks for the way on rather than "the form is here".
                advance = bool(labels) and decision.intent == flow.NOTHING
                step = self._pilot_step(listing, state, pages, done_here, note,
                                        advance=advance)
                if isinstance(step, AgentResult):
                    return step
            if step is None:
                step = self._another_way(listing, state, retried)
            if step is None:
                return self._park(listing, state, self._stuck_reason(
                    state, decision, fingerprint in dead, filled=bool(labels)))

            kind, target = step[0], step[1]
            done_here.append(step[:2] if kind != "type" else
                             ("type", step[2], step[3]))
            quick = False
            if kind == "click":
                # Second gate, independent of decide() and the navigator.
                # Reaching here with an unsafe label means a bug, and a bug
                # here submits an application.
                allowed = (flow.is_safe_to_click(target)
                           or flow.is_safe_nav_click(target, flow.boxes(state)))
                if not allowed or flow.STOP_RE.search(target or ""):
                    return self._park(listing, state,
                                      f"refused to click {target!r} — not "
                                      "a navigation control")
                press = {"label": target}
                if target == nav_only:
                    press["navigation_only"] = True
                done = self.bridge.run_command("click_control", press,
                                               timeout=30.0) or {}
            elif kind == "mark":
                label = step[2]
                if flow.STOP_RE.search(label or "") or not flow.is_safe_nav_click(
                        label, flow.boxes(state)):
                    return self._park(listing, state,
                                      f"refused to click {label!r} — not "
                                      "a navigation control")
                done = self.bridge.run_command(
                    "click_mark", {"i": target, "label": label}, timeout=30.0) or {}
                target = label
            elif kind == "type":
                done = self.bridge.run_command(
                    "type_mark", {"i": target, "label": step[2], "text": step[3],
                                  "enter": step[4]}, timeout=30.0) or {}
                done = {"clicked": done.get("typed"), "why": done.get("why")}
                target = step[2]
            elif kind == "scroll":
                done = self.bridge.run_command("scroll", {}, timeout=15.0) or {}
                done = {"clicked": "scroll" in done}
                quick = True
            elif kind == "back":
                done = self.bridge.run_command("go_back", {"history": True},
                                               timeout=15.0) or {}
                done = {"clicked": bool(done.get("clicked")), "why": done.get("error")}
            elif kind == "wait":
                time.sleep(min(5.0, float(getattr(self.cfg, "page_load_secs", 5))))
                done = {"clicked": True}
                quick = True
            else:
                done = self.bridge.run_command(
                    "navigate", {"url": target}, timeout=30.0) or {}
            # Rule clicks and the pilot's choices are in the trail already.
            if not (kind == "click" and target == decision.label) \
                    and kind not in ("mark", "type", "scroll", "back", "wait"):
                self._step(state, pages, f"{kind} {target!r}" if target else kind,
                           step[-1] if len(step) > 2 else "")
            if not done.get("clicked"):
                # Not the end: the step is marked tried, and the next pass
                # over this page picks another way.
                self._log(listing, f"could not {kind} {target!r}: "
                                   f"{done.get('why', 'no answer from the page')}")
                continue
            clicked_last = kind in ("click", "mark")
            if clicked_last and target != nav_only \
                    and (labels or int(state.get("field_count") or 0)):
                # Pressed on from a page that had fields: what follows is
                # inside the form (see _page_state)...
                self._after_fill = True
            elif kind == "open" and target != (state.get("url") or "") \
                    and target in (listing.get("url"), listing.get("board_url")):
                # ...until AJAP itself opens the posting again (not a reload
                # of a form that lives at the posting's own address).
                self._after_fill = False
            if quick:
                time.sleep(min(1.5, float(getattr(self.cfg, "page_load_secs", 5))))
                last_print = None
            else:
                self._settle_after(state)

        return self._park(listing, {},
                          f"Gave up after {steps} steps: the application is "
                          f"longer than the {max_pages}-page cap, or the way "
                          "to it kept changing.")

    # ------------------------------------------------ when the rules run out

    def _pilot_step(self, listing: dict, state: dict, pages: int,
                    done_here: list, note: str, advance: bool = False):
        """Ask the pilot (a screenshot with numbered controls) for a step.
        Returns a step, None, or an AgentResult that ends the walk (a closed
        posting, a CAPTCHA, a sign-in it cannot do)."""
        if self._pilot is None:
            from .pilot import Pilot
            self._pilot = Pilot(self.cfg, listing, hint=self._hint)
        pilot = self._pilot
        if not pilot.available():
            return None
        from .pilot import Pilot as _P
        view = _P.look(self.bridge, screenshot=bool(
            getattr(self.cfg, "pilot_screenshots", True)))
        if view.get("marks") is None:
            return None
        page = self._page_text()
        step = pilot.next_step(state, view, page, tuple(done_here), note,
                               advance=advance)
        if step is not None:
            self._log(listing, f"pilot: {step[0]} {step[2] if step[0] in ('mark', 'type') else step[1]!r}"
                               + (f" — {step[-1]}" if step[-1] else ""))
            self._step(state, pages, f"pilot chose: {step[0]} "
                       f"{step[2] if step[0] in ('mark', 'type') else step[1]!r}",
                       step[-1], image=view.get("image"))
            return step
        reason = pilot.stop_reason
        if not reason:
            return None
        self._pilot_said = pilot.stop_why or ""
        self._step(state, pages, f"pilot stopped: {reason}", pilot.stop_why,
                   image=view.get("image"))
        if reason == "closed" and pilot.closed_evidence_holds(page.get("text") or ""):
            why = (f"the posting has closed — the page says "
                   f"\"{pilot.evidence.strip()}\"")
            self._log(listing, why)
            return AgentResult("skipped", why)
        if reason in ("captcha", "blocked"):
            return self._block(listing, state, "captcha",
                               f"A CAPTCHA or bot check on {_host(state.get('url'))} "
                               "is in the way — solve it in the tab, then press "
                               "Continue")
        if reason == "login":
            return self._block(listing, state, "login",
                               f"{_host(state.get('url'))} wants a sign-in AJAP "
                               "couldn't do on its own — sign in or create the "
                               "account in the tab, then press Continue")
        if reason == "wrong_job":
            return self._park(listing, state,
                              f"The link led to a different job on "
                              f"{_host(state.get('url'))}: {pilot.stop_why}")
        if reason == "form" and not int(state.get("field_count") or 0):
            self._unreadable_form = True
        return None

    def _another_way(self, listing: dict, state: dict, retried: set):
        """A different strategy once the rules, the navigator and the pilot
        have no step: reload a page that drew nothing, or go back to the
        posting and start over (what worked there is remembered as tried)."""
        url = state.get("url") or ""
        blank = not (state.get("controls") or []) and not int(
            state.get("field_count") or 0)
        if url and (blank or self._unreadable_form) and ("reload", url) not in retried:
            retried.add(("reload", url))
            self._log(listing, "nothing usable on the page — reloading it once")
            return ("open", url, "reload: the page drew nothing usable")
        start = listing.get("url") or ""
        if start and "restart" not in retried and url and \
                url.split("#")[0] != start.split("#")[0]:
            retried.add("restart")
            self._log(listing, "stuck — going back to the posting to try "
                               "another way in")
            return ("open", start, "restart from the posting")
        return None

    def _recover(self, listing: dict, retried: set):
        """The page stopped answering after a step. Let whatever page the job
        moved to claim it, wait again, then reopen the posting once."""
        release = getattr(self.bridge, "release_owner", None) or getattr(
            getattr(self.bridge, "state", None), "release_owner", None)
        if callable(release):
            release()
        self._log(listing, "the page stopped answering — waiting for it")
        state = self._page_state(long=True)
        if state is not None:
            return state
        if "reopen" not in retried and callable(self.reopen) and listing.get("url"):
            retried.add("reopen")
            self._log(listing, "reopening the posting in a fresh window")
            try:
                self.reopen(listing["url"])
                self._after_fill = False        # a fresh posting, not the form
            except Exception as e:
                log.info("reopening %s failed: %s", listing.get("id"), e)
                return None
            state = self._page_state(long=True)
            if state is not None:
                self._step(state, 0, "reopened the posting",
                           "the last page stopped answering")
            return state
        return None

    def _stuck_reason(self, state: dict, decision, unchanged: bool,
                      filled: bool = False) -> str:
        """Why the walk stopped, for a person: where, what was there, what
        was tried."""
        host = _host(state.get("url"))
        buttons = [c.get("label") for c in state.get("controls") or []
                   if c.get("label")][:6]
        seen = (" The buttons there: " + ", ".join(repr(b) for b in buttons) + "."
                if buttons else " The page showed no buttons at all.")
        tried = "the usual Apply/Next rules and Claude reading the page"
        if self._pilot is not None and self._pilot.calls:
            tried += ", and Claude looking at a screenshot"
        if self._unreadable_form:
            return (f"The application form on {host} is on screen, but its "
                    "fields are drawn in a way the AJAP extension can't read "
                    f"(tried {tried}; reloaded once).")
        said = f" Claude's take: {self._pilot_said}" if self._pilot_said else ""
        if filled and decision is not None and decision.label and unchanged:
            return (f"Pressing {decision.label!r} on {host} did not move the "
                    "form on — a hidden CAPTCHA or a check the page doesn't "
                    "show is holding it (tried " + tried + ")." + said
                    + f" Press {decision.label} in the tab, then Continue.")
        off = next((c.get("label") for c in state.get("controls") or []
                    if c.get("disabled") and flow.classify(c.get("label")) == "next"),
                   None)
        if filled and off:
            return (f"The form on {host} is filled in, but its {off!r} button "
                    "is switched off — the page is waiting on something it "
                    "doesn't show (often a hidden CAPTCHA)." + said
                    + f" Press {off} in the tab once it lights up, then Continue.")
        if filled:
            return (f"The form on {host} is filled in, but AJAP couldn't find "
                    "its Next / Continue button (tried " + tried + ")." + seen
                    + said + " Press Next in the tab, then Continue.")
        if unchanged:
            return (f"Clicking on {host} did not change the page, and nothing "
                    f"else led further (tried {tried}).{seen}{said}")
        return (f"Couldn't find the application form or a way to it on {host} "
                f"(tried {tried}).{seen}{said}")

    def _step(self, state: dict, page: int, action: str, why: str = "",
              shot: bool = False, image: bytes = None):
        """One line (and maybe a picture) in the job's trail."""
        if self._trail is None:
            return
        if image is None and shot and getattr(self.cfg, "trail_screenshots", True):
            image = self._screenshot()
        self._trail.add(action, why, url=(state or {}).get("url") or "",
                        title=(state or {}).get("title") or "", page=page,
                        image=image)

    def _screenshot(self):
        try:
            shot = self.bridge.run_command("screenshot", {}, timeout=15.0) or {}
        except Exception:
            return None
        from .pilot import decode_image
        return decode_image(shot.get("image")) if isinstance(shot, dict) else None

    def _autofill(self, listing: dict) -> dict:
        """The extension's fill of this page. A page still busy with its
        page-load pass (a hidden tab's waits are slow) answers late; its
        fields stay filled, so asking again gets their report at once."""
        secs = float(getattr(self.cfg, "autofill_command_secs", 0) or 240)
        report = self.bridge.run_command("autofill_now", {}, timeout=secs)
        if report is None and not self._interrupted():
            self._log(listing, f"the page took over {secs:g}s to fill — "
                               "asking again")
            report = self.bridge.run_command("autofill_now", {}, timeout=secs)
        return report or {}

    def _only_way_in(self, state: dict, label: str) -> bool:
        """Whether `label` is the page's one Apply-type control (several
        different ones are ambiguous, here as in flow.decide)."""
        opens = {flow.plain(c.get("label")) for c in state.get("controls") or []
                 if not c.get("disabled") and not flow.is_tab(c)
                 and flow.classify(c.get("label")) == "open"}
        return opens == {flow.plain(label)}

    def _only_empty_uploads(self) -> bool:
        """Whether the page's fields are upload slots and nothing else, all
        empty, read from the page itself. A box to type in — even one
        optional box AJAP has no answer for — may be a whole application
        ("your LinkedIn URL" and an Apply). False when the page cannot be
        read: not knowing is not "nothing there"."""
        form = self._read_form()
        if form is None or not form["fields"]:
            return False
        return all(str(f.get("type") or "").lower() == "file"
                   and not str(f.get("value") or "").strip()
                   for f in form["fields"])

    def _after_uploads(self, listing: dict, state: dict) -> dict:
        """The page once a file upload in progress has finished. Workable
        hides its Submit while the resume uploads ("cancel uploading
        Resume.pdf"); read then, the page has a filled form and no way on."""
        waited = 0.0
        limit = float(getattr(self.cfg, "upload_wait_secs", 20) or 0)
        while waited < limit and any(
                _UPLOADING_RE.search(c.get("label") or "")
                for c in state.get("controls") or []):
            if waited == 0.0:
                self._log(listing, "a file is still uploading — waiting for it")
            if self._interrupted():
                break
            time.sleep(1.0)
            waited += 1.0
            state = self._page_state() or state
        return state

    def _settle_after(self, before: dict):
        """Wait for the page a step leads to: a new URL, new fields or new
        buttons, or at most page_change_secs. True if it changed."""
        load = float(getattr(self.cfg, "page_load_secs", 5))
        if load <= 0:
            return False              # no settling asked for (tests)
        time.sleep(min(load, 3.0))
        key = _page_key(before)
        deadline = time.time() + float(getattr(self.cfg, "page_change_secs", 20))
        while time.time() < deadline and not self._interrupted():
            now = self.bridge.run_command("page_state", {}, timeout=5.0)
            if now and not now.get("error") and _page_key(now) != key:
                time.sleep(1.0)       # let the new page finish rendering
                return True
            time.sleep(1.0)
        return False

    def _page_text(self) -> dict:
        try:
            return self.bridge.run_command("page_text", {}, timeout=20.0) or {}
        except Exception:
            return {}

    def _capture_page(self, listing: dict, page: int):
        """Everything the page now shows, in the recap.

        The extension reports what it filled; a field the page filled itself
        (a default country, a value the site remembered) or one a slow pass
        filled after its report was cut off would otherwise be missing, and
        the review packet would not show what is really being sent."""
        form = self._read_form()
        if form is None:
            return
        have = {_norm(a.get("label")) for a in self._answers
                if (a.get("field") or {}).get("page") == page}
        for field in form.get("fields") or []:
            label = field.get("label")
            value = str(field.get("value") or "").strip()
            ftype = (field.get("type") or "").lower()
            if not label or not value or _norm(label) in have \
                    or ftype in ("password", "hidden"):
                continue
            have.add(_norm(label))
            self._answer(label, value, "page", False, field.get("required"),
                         {"index": field.get("idx"), "kind": ftype}, page)

    def _single_page(self, listing: dict) -> AgentResult:
        """walk_pages off: take the extension's own report of its first pass."""
        report = self._await_report(float(getattr(self.cfg, "autofill_wait_secs", 12)))
        if report is None:
            return self._no_page()
        leftovers = self._process(listing, report, 1)
        self._record_controls(listing, report.get("controls") or [])
        blockers = [i for i in self.store.review_items(listing["id"],
                                                       unresolved_only=True)
                    if i["kind"] in BLOCKER_KINDS]
        filled = len(report.get("filled") or [])
        reason = (f"filled {filled} field(s); "
                  f"{len(leftovers) + len(blockers)} left for you"
                  if leftovers or blockers else
                  f"filled all {filled} field(s); review and submit")
        # Never at_submit: without walking, nothing says this page is the last.
        return AgentResult("needs_review" if leftovers or blockers
                           else "prepared", reason)

    def _ready(self, listing: dict, state: dict, decision) -> AgentResult:
        """The submit control is on screen. Say whether this form is one that
        could be sent without a human reading it first."""
        # Errors only: the buttons are no mystery once the walk has found the
        # submit, and listing them would just be one more item to read past.
        self._record_errors(listing, state)
        if state.get("captcha"):
            self.store.add_review_item(
                listing["id"], "CAPTCHA on the final page",
                "solve it in the tab before approving", kind="captcha")
        empty = int(state.get("unfilled_required") or 0)
        flagged = [a for a in self._answers if a.get("flagged")]
        blockers = [i for i in self.store.review_items(listing["id"],
                                                       unresolved_only=True)
                    if i["kind"] in BLOCKER_KINDS]
        confident = not (empty or flagged or blockers or state.get("errors"))
        doubts = []
        if empty:
            doubts.append(f"{empty} required field(s) empty")
        if flagged:
            doubts.append(f"{len(flagged)} answer(s) to check")
        if blockers:
            doubts.append(f"{len(blockers)} blocker(s)")
        reason = (f"filled {len(self._answers)} field(s) and stopped at "
                  f"{decision.label!r}" + (" — " + ", ".join(doubts) if doubts
                                           else ""))
        return AgentResult("prepared", reason, confident=confident,
                           at_submit=True,
                           submit_label=state.get("submit_label") or decision.label,
                           url=state.get("url") or "")

    # ------------------------------------------------------------- one page

    def _process(self, listing: dict, report: dict, page: int) -> list:
        """Record what the extension filled and work through what it left.
        Returns the fields still empty afterwards, each also filed for review."""
        leftovers = []
        for f in report.get("filled") or []:
            label = f.get("label") or f.get("consent_label") or f.get("key") or "?"
            if f.get("kind") == "combobox" and f.get("committed") is False:
                # Text showing without a selection. Nothing here can see which,
                # so it is handed back rather than counted as filled.
                leftovers.append({"label": label, "kind": "combobox",
                                  "required": bool(f.get("required")),
                                  "index": f.get("index", f.get("idx")),
                                  "why": "the dropdown may not have committed — "
                                         "confirm the selection in the tab"})
                continue
            flagged = bool(f.get("flagged") or f.get("approx"))
            if f.get("approx"):
                # Usually right, so it stays filled — but named, so review is
                # a check rather than a hunt.
                self.store.add_review_item(
                    listing["id"], label,
                    f"filled by closest match (score {f.get('score', '?')}) "
                    f"with {f.get('option_text') or f.get('chosen') or '?'!r} — "
                    "confirm this is the right option", kind="note")
            if f.get("key") == "consent":
                flagged = self._note_consent(listing, f, label) or flagged
            answer = self._answer(label, f.get("value") or f.get("option_text")
                                  or f.get("chosen") or "",
                                  f.get("source") or
                                  ("closest" if f.get("approx") else "profile"),
                                  flagged, f.get("required"), f, page,
                                  note=f.get("note") or "")
            self._override(answer, f)
            self._prefer_saved(answer, f)

        for slot in report.get("file_slots") or []:
            leftovers += self._file_slot(listing, slot, page)

        for section in report.get("empty_sections") or []:
            # Workday's Work Experience / Education, which only exist after
            # "Add": nothing is added for you, so say which were left empty.
            self.store.add_review_item(
                listing["id"], f"{section} (left empty)",
                "AJAP does not add entries to this section; add one in the tab "
                "if the application should list it", kind="note")

        for field in report.get("unfilled") or []:
            if self._interrupted():
                leftovers.append(field)
                continue
            if self._answer_leftover(listing, field, page):
                continue
            # Blank on purpose (a social profile you do not have): only worth
            # mentioning when the form insists on an answer.
            if not field.get("leave_blank") or field.get("required"):
                leftovers.append(field)

        for item in leftovers:
            self._file_leftover(listing, item)
        return leftovers

    def _answer(self, label, value, source, flagged, required, field, page,
                note: str = "") -> dict:
        """Add (or replace) one entry in the recap.

        The locator is what approval needs to find the field again: the walk's
        page number (indices are only good within one render of one page) and
        that page's URL (a form whose pages are separate URLs can be stepped
        back through with the browser's history)."""
        index = field.get("index", field.get("idx")) if field else None
        locator = {"page": page}
        if index is not None:
            locator["index"] = index
        if field and field.get("kind") == "file":
            locator["kind"] = "file"
        if self._page_url and page:
            locator["url"] = self._page_url
        answer = {"label": label, "value": value, "source": source,
                  "flagged": bool(flagged), "required": bool(required),
                  "field": locator}
        if note:
            answer["note"] = note
        if source == "model" and field:
            # What a revision (Request changes) has to answer again.
            answer["type"] = field.get("kind") or field.get("type") or ""
            if field.get("options"):
                answer["options"] = list(field["options"])
        key = (_norm(label), page)
        self._answers = [a for a in self._answers
                         if (_norm(a.get("label")),
                             (a.get("field") or {}).get("page")) != key]
        self._answers.append(answer)
        return answer

    def _override(self, answer: dict, field: dict):
        """Put an answer you edited (or a revision) back over the autofill."""
        known = self.known.get(_norm(answer["label"]))
        if not known or not needs_writing(known) \
                or known.get("value") == answer["value"]:
            return
        if self._fill(field, known["value"]) and self._shows(field, known["value"]):
            answer.update(value=known["value"], source=known.get("source"),
                          flagged=bool(known.get("flagged"))
                          and known.get("source") != "user")

    def _prefer_saved(self, answer: dict, field: dict):
        """Your saved answer to this question (Q&A memory: every answer you
        typed, texted or edited) over what the extension filled from the
        profile or by closest match."""
        if answer.get("source") in ("user", "qa", "account", "cover_letter") \
                or field.get("kind") == "file" or field.get("key") == "consent":
            return
        saved = self.store.qa_lookup(answer.get("label") or "")
        if not saved or str(saved).strip() == \
                str(answer.get("value") or "").strip():
            return
        if self._fill(field, saved) and self._shows(field, saved):
            answer.update(value=saved, source="qa", flagged=False)

    def _shows(self, field: dict, value: str) -> bool:
        """Whether the page now shows `value` in this field. An edit of yours
        is checked rather than trusted: approval submits on the strength of it."""
        from .reedit import value_stuck
        index = field.get("index", field.get("idx"))
        form = self.bridge.run_command("read_form", {}, timeout=45.0) or {}
        shown = next((f.get("value") for f in form.get("fields") or []
                      if f.get("idx") == index), None)
        return shown is not None and value_stuck(value, shown)

    def _verify_page(self, listing: dict, page: int):
        """Hold this page's recap to what the page holds.

        Everything above records what was *written*; a widget can still drop
        it (a pick that never committed, a script that reset a field, an
        upload swapped out). So the page is read back once, a value that is
        not there is written once more, and one that still is not is recorded
        as the page shows it — flagged "did not stick" and, if required and
        now empty, put in front of you — so the recap never claims a value the
        page lacks. A field the read-back cannot find is left as recorded.
        """
        mine = [a for a in self._answers
                if (a.get("field") or {}).get("page") == page
                and a.get("source") != "account"]
        form = self._read_form() if mine else None
        if form is None:
            return
        for answer in mine:
            field = _field_for(answer, form.get("fields") or [])
            if field is None or _holds(answer, field):
                continue
            if _refillable(answer, field) and self._fill(
                    {"index": field.get("idx"), "label": answer.get("label")},
                    answer.get("value") or ""):
                again = self._read_form()
                field = _field_for(answer, (again or {}).get("fields") or []) or field
                if again is not None and _holds(answer, field):
                    self._log(listing, f"{answer.get('label')!r} had to be "
                                       "entered twice")
                    continue
            shown = str(field.get("value") or "")
            answer.update(value=shown, flagged=True,
                          note=f"did not stick: AJAP entered "
                               f"{_short(answer.get('value'))}, the page shows "
                               f"{_short(shown) if shown else 'nothing'}")
            self._log(listing, f"{answer.get('label')!r} did not stick")
            if not shown.strip() and answer.get("required"):
                self._file_leftover(listing, {
                    "label": answer.get("label"), "required": True,
                    "why": "filled, but the page did not keep it"})

    def _read_form(self):
        """The page's fields as it shows them now, or None."""
        form = self.bridge.run_command("read_form", {}, timeout=20.0)
        if not form or form.get("error") or not isinstance(
                form.get("fields"), list):
            return None
        return form

    def _answer_leftover(self, listing: dict, field: dict, page: int) -> bool:
        """Fill one field the deterministic pass gave up on. True if filled."""
        label = field.get("label") or "?"
        known = self.known.get(_norm(label))
        if known and known.get("value"):
            if self._fill(field, known["value"]):
                self._answer(label, known["value"], known.get("source") or "user",
                             known.get("flagged"), field.get("required"), field,
                             page)
                return True

        if _is_cover_letter(field) and field.get("kind") != "file":
            text = self._cover_letter_text(listing)
            if text and self._fill(field, text):
                self._answer(label, text, "cover_letter",
                             self._cover_letter_flagged(listing),
                             field.get("required"), field, page)
                return True

        remembered = self.store.qa_lookup(label)
        if remembered and self._fill(field, remembered):
            # Your own earlier answer to this question: as good as the profile.
            self._answer(label, remembered, "qa", False, field.get("required"),
                         field, page)
            return True

        if field.get("leave_blank"):
            return False       # blank on purpose: never asked about, never guessed
        if not getattr(self.cfg, "use_local_ai", False):
            self._defer(listing, field, page)
            return False
        answerer = self._answerer(listing)
        if answerer is None:
            self._defer(listing, field, page)
            return False
        question = dict(field)
        question.setdefault("type", field.get("kind"))
        reply = answerer.answer(question)
        if reply is None or not self._fill(field, reply["answer"]):
            self._defer(listing, field, page)
            return False
        # Always flagged: a fluent sentence from a model is not a true one.
        # One adapted from the applicant's saved paragraph says which.
        self._answer(label, reply["answer"], "model", True,
                     field.get("required"), field, page,
                     note=reply.get("note") or "")
        self._log(listing, f"AI ({reply.get('engine') or 'claude_code'}) answered "
                           f"{label!r} ({reply['confidence']} confidence)"
                  + (f", adapted from saved paragraph "
                     f"{reply['adapted_from']!r}" if reply.get("adapted_from")
                     else ""))
        return True

    def _defer(self, listing: dict, field: dict, page: int):
        """Record a question left for you, with where it is on the form, so an
        answer you send by text message (or type on the review page) can be
        put into this field. Nothing is filled or guessed here: the reply
        service (replies.py) drafts a suggestion and asks you."""
        try:
            from . import replies
            index = field.get("index", field.get("idx"))
            locator = {"page": page}
            if index is not None:
                locator["index"] = index
            if self._page_url and page:
                locator["url"] = self._page_url
            replies.defer_question(self.store, listing["id"], field, locator,
                                   self._posting_text or "")
        except Exception as e:           # bookkeeping; never fails a fill
            log.info("could not record the question for Messages: %s", e)

    def _file_slot(self, listing: dict, slot: dict, page: int) -> list:
        """Record an upload, attaching a cover letter where one is wanted."""
        label = slot.get("label") or slot.get("kind") or "file"
        field = dict(slot, kind="file")
        if slot.get("index") is None and self._on_earlier_page(label, page):
            # Remembered by the extension from an earlier step of a one-URL
            # wizard, where its input is only hidden: it belongs to that page.
            return []
        if slot.get("filled"):
            # Already in: the resume the page-load pass attached, or a letter
            # from an earlier pass. Either way it belongs in the recap.
            value = slot.get("name") or slot.get("kind") or "attached"
            if slot.get("kind") != "cover_letter":
                # "page": it was there before this pass (a draft the site
                # kept, or a file you attached), so nothing was uploaded.
                self._answer(label, value, slot.get("source") or "profile",
                             False, slot.get("required"), field, page)
                return []
            # A letter's answer carries its text: approval compares it with
            # the letter on record to decide whether to re-attach.
            app = self.store.application(listing["id"]) or {}
            self._answer(label, app.get("cover_letter") or value, "cover_letter",
                         self._cover_letter_flagged(listing),
                         slot.get("required"), field, page)
            return []
        if slot.get("kind") == "cover_letter" and self._attach_cover_letter(
                listing, slot):
            self._answer(label, self._cover_letter_text(listing), "cover_letter",
                         self._cover_letter_flagged(listing),
                         slot.get("required"), field, page)
            return []
        if slot.get("required"):
            return [{"label": label, "kind": "file", "required": True,
                     "why": f"no {slot.get('kind') or 'file'} to attach"}]
        return []

    def _on_earlier_page(self, label, page: int) -> bool:
        return any(_norm(a.get("label")) == _norm(label)
                   and ((a.get("field") or {}).get("page") or page) < page
                   for a in self._answers)

    def _attach_cover_letter(self, listing: dict, slot: dict) -> bool:
        text = self._cover_letter_text(listing)
        if not text or slot.get("index") is None \
                or not letter_file(self.store, listing, text):
            return False
        result = self.bridge.run_command(
            "attach_file", {"index": slot["index"], "kind": "cover_letter",
                            "listing_id": listing["id"]}, timeout=45.0) or {}
        return bool(result.get("attached"))

    def _fill(self, field: dict, value: str) -> bool:
        index = field.get("index", field.get("idx"))
        if index is None:
            index = self._index_by_label(field.get("label"))
        if index is None:
            return False
        result = self.bridge.run_command(
            "fill_field", {"index": index, "value": value}, timeout=45.0) or {}
        if not result.get("applied"):
            log.info("value for %r would not apply: %s", field.get("label"),
                     result.get("detail"))
            return False
        return True

    def _index_by_label(self, label):
        """The page's own numbering for a field known only by its label (the
        extension's /report carries labels, not indices)."""
        form = self.bridge.run_command("read_form", {}, timeout=45.0) or {}
        for entry in form.get("fields") or []:
            if _norm(entry.get("label")) == _norm(label) and not entry.get("value"):
                return entry.get("idx")
        return None

    # ------------------------------------------------------------ accounts

    def _sign_in(self, listing: dict, state: dict):
        """Sign in or register with the stored credentials. Returns None to
        carry on walking, or the AgentResult that parks the job.

        What a portal can say back, and what happens:
          signed in / account made      -> carry on (status signed_in/created)
          "check your email to verify"  -> the link is yours to tap (status
                                           unverified); AJAP opens no link
                                           from an email
          "account already exists"      -> the form's own Sign in (only an
                                           error says so — "Already have an
                                           account? Sign in" is on every
                                           sign-up page)
          wrong password, account that  -> ask you for it, saying why
          AJAP never made
        A password made up here and never used cannot sign in anywhere, so a
        sign-in form with a "Create account" link goes there first."""
        mode = state.get("auth")
        url = state.get("url") or listing.get("url", "")
        if not getattr(self.cfg, "auto_accounts", True):
            return self._block(listing, state, "login",
                               "This site needs an account — sign in in the tab, "
                               "then press Continue")
        self._sign_ins += 1
        if self._sign_ins > _MAX_SIGN_INS:
            return self._block(listing, state, "login",
                               "Signing in keeps returning to the sign-in page "
                               "— sign in yourself, then press Continue")
        creds = accounts.credentials_for(self.store, self.cfg, url)
        site, status = creds["site"], creds["status"]
        if mode == "signup" and status in _HAVE_ACCOUNT + ("unverified",) \
                and "login" not in self._switched:
            mode = "login"             # the account exists: sign in instead
        if mode == "login" and status == "failed":
            notes = str((self.store.get_credentials(site) or {}).get("notes") or "")
            if "before AJAP" in notes:
                return self._ask_for_password(listing, state, creds)
            return self._block(listing, state, "login",
                               f"The saved password for {site} was rejected "
                               "before — sign in yourself, then press Continue")
        if mode == "login" and self._silent(site) >= _MAX_SILENT:
            return self._block(listing, state, "login",
                               f"Signing in on {site} has had no answer from "
                               f"the page {_MAX_SILENT} times — sign in "
                               "yourself, then press Continue")
        payload = {"email": creds["email"], "password": creds["password"],
                   "mode": mode, **self._account_names()}
        if mode == "login" and not status and not self._switched:
            payload["prefer_signup"] = True
        self._auth_started = time.time()
        result = self.bridge.run_command("fill_login", payload, timeout=45.0) or {}
        if result.get("switched"):
            # Followed the form's "Sign in" (or, for a password never used,
            # its "Create account") link; the next page is that form, and
            # the walk comes back here for it.
            to = result.get("to") or "sign-in"
            self._switched.add("signup" if to == "sign-up" else "login")
            self._sign_ins -= 1
            self._log(listing, f"went to the {to} form on {site}"
                               + (" — an account exists" if to == "sign-in" else
                                  " — AJAP has no account there yet"))
            time.sleep(float(getattr(self.cfg, "page_load_secs", 5)))
            return None
        if not result.get("clicked"):
            return self._block(listing, state, "login",
                               f"Could not find the {'sign-up' if mode == 'signup' else 'sign-in'} "
                               "button — finish it in the tab, then press Continue")
        after = self._auth_result(state, mode)
        # What the site said in answer: an alert that was on the page before
        # the press (a maintenance banner) is not about this sign-in.
        was = set(state.get("errors") or [])
        errors = [e for e in after.get("errors") or [] if e and e not in was]
        if after.get("auth") == mode and not errors and not _moved(state, after):
            # No new page and no complaint: the press was lost (a page whose
            # handlers were not attached yet — Workday's Sign In, just after
            # it loads). Once more before reading anything into it.
            self._log(listing, f"{site} did not react to "
                               f"{result.get('clicked')!r} — pressing it again")
            again = dict(payload)
            again.pop("prefer_signup", None)
            result = self.bridge.run_command("fill_login", again, timeout=45.0) or result
            after = self._auth_result(state, mode)
            errors = [e for e in after.get("errors") or [] if e and e not in was]
        said = " ".join(errors) + " " + str(
            (self._page_text() or {}).get("text") or "")[:3000]
        told = " ".join(errors)
        # Still the same kind of account form, whatever its URL: Taleo and
        # Auth0 answer a refused sign-in from another address.
        stayed = after.get("auth") == mode

        # A sign-up form's small print ("we'll email you a link to verify")
        # is not the site saying it did: while it is still on screen, only an
        # error or alert counts.
        # And a sign-in that went through is past all that, whatever the
        # page it landed on mentions: there, only an error counts too.
        heard = told if (stayed and mode == "signup") or \
            (not stayed and mode == "login") else said
        if _VERIFY_LINK_RE.search(heard):
            # The account exists, but a link in the email the site sent
            # unlocks it (Workday: a new account goes to its Sign In page
            # with "verify your account"; signing in before that fails with
            # "your account may need verification").
            self.store.update_credentials(site, status="unverified", login_url=url)
            self._answer("Account", creds["email"], "account", False, False, {}, 0)
            return self._block(
                listing, after, "blocker",
                f"{site} {'created the account and ' if mode == 'signup' else ''}"
                f"emailed {creds['email']} a link to verify it — tap the link "
                "in that email (check spam), then say continue")
        if not stayed and mode == "signup" and after.get("auth") == "login":
            # Sent to the sign-in form without a word (Workday does this for
            # an email that already has an account, and for a new one it
            # wants signed in): whether the password here is the account's
            # is only known once it has signed in.
            self.store.update_credentials(site, status="exists", login_url=url)
            self._log(listing, f"{site} sent the sign-up to its sign-in form")
            return None
        if not stayed:
            self._silent(site, -1)
            self.store.update_credentials(
                site, status="created" if mode == "signup" else "signed_in",
                login_url=url)
            self._answer("Account", creds["email"], "account", False, False, {}, 0)
            self._log(listing, f"{'created an account' if mode == 'signup' else 'signed in'}"
                               f" on {site}")
            return None

        shown = "; ".join(errors[:3])
        if mode == "signup":
            if _EXISTS_RE.search(told) and "login" not in self._switched:
                # "An account with this email already exists": sign in instead.
                self.store.update_credentials(site, status="exists", login_url=url)
                self._log(listing, f"{site} already has an account for "
                                   f"{creds['email']} — signing in instead")
                switched = self.bridge.run_command(
                    "fill_login", {"email": creds["email"],
                                   "password": creds["password"],
                                   "mode": "login"}, timeout=45.0) or {}
                self._switched.add("login")
                if switched.get("switched") or switched.get("clicked"):
                    self._sign_ins -= 1
                    time.sleep(float(getattr(self.cfg, "page_load_secs", 5)))
                    return None
            why = (f"Creating an account on {site} did not go through — "
                   "finish it in the tab, then press Continue")
            return self._block(listing, after, "login",
                               why + (f" ({shown})" if shown else ""))
        if not errors:
            # The page never answered at all. That is not a refusal, and
            # calling it one would mark a good password as bad.
            self._silent(site, +1)
            return self._block(listing, after, "login",
                               f"Signing in on {site} got no answer from the "
                               "page (no error, no new page) — press Sign In "
                               "in the tab, then Continue")
        # A sign-in the site refused.
        if status in _HAVE_ACCOUNT:
            # notes cleared: whatever was said about where the account came
            # from, this is a password AJAP held (or you gave) being refused,
            # and that is never reset on its own.
            self.store.update_credentials(site, status="failed", login_url=url,
                                          notes="")
            why = (f"The site did not accept the saved password for {site} — "
                   "sign in yourself; then Continue")
            return self._block(listing, after, "login",
                               why + (f" ({shown})" if shown else ""))
        # An account AJAP never made (or never saw working): its password is
        # not the one here. Reset it, or ask.
        self.store.update_credentials(site, status="failed", login_url=url,
                                      notes="an account existed before AJAP")
        return self._ask_for_password(listing, after, creds)

    def _ask_for_password(self, listing: dict, state: dict, creds: dict):
        """An account exists with a password AJAP does not have: say so, and
        ask for it. (AJAP does not reset it: that would mean opening a link
        from an email, which it never does.)"""
        return self._block(
            listing, state, "login",
            f"{creds['email']} already has an account on {creds['site']} whose "
            "password AJAP doesn't have (made before AJAP, or changed since). "
            "Send the password on the review page — or reset it with the "
            "site's \"Forgot password\" and send the new one")

    def _silent(self, site: str, add: int = 0) -> int:
        """How many sign-ins on `site` in a row got no answer from the page
        (store.meta). Past _MAX_SILENT it stops trying: a refusal the page
        words exactly like an alert already on it reads as "no answer", and
        pressing on would run the account into a lockout."""
        key = "auth_silent:" + site
        try:
            count = int(self.store.meta_get(key, "0") or 0)
            if add:
                count = 0 if add < 0 else count + add
                self.store.meta_set(key, str(count))
            return count
        except Exception:
            return 0

    def _account_names(self) -> dict:
        """What a sign-up form may ask for besides email and password."""
        try:
            profile = self.store.profile_all() or {}
        except Exception:
            profile = {}
        return {k: str(profile.get(k) or "") for k in ("first_name", "last_name")
                if profile.get(k)}

    def _auth_result(self, before: dict, mode: str) -> dict:
        """page_state once a sign-in / sign-up has had its effect: another
        page, another URL, an error, a "check your email" — or, when none
        comes within auth_result_secs, the last state seen. A fixed pause
        read Workday's still-loading page as a sign-up that went nowhere."""
        time.sleep(float(getattr(self.cfg, "page_load_secs", 5)))
        patience = float(getattr(self.cfg, "auth_result_secs", 20) or 0)
        deadline = time.time() + max(0.0, patience
                                     - float(getattr(self.cfg, "page_load_secs", 5)))
        last = None
        old = set(before.get("errors") or [])      # an alert already there is no answer
        while True:
            state = self.bridge.run_command("page_state", {}, timeout=10.0)
            if state and not state.get("error"):
                last = state
                if state.get("auth") != mode or _moved(before, state) or \
                        [e for e in state.get("errors") or [] if e and e not in old]:
                    return state
            if time.time() >= deadline or self._interrupted():
                break
            time.sleep(_POLL_SLICE)
        return last or self._page_state() or {}

    def _inbox(self):
        if self._mailbox is None:
            try:
                from . import inbox
                self._mailbox = inbox.from_config(self.cfg) or False
            except Exception as e:
                log.info("no inbox: %s", e)
                self._mailbox = False
        return self._mailbox or None

    def _mail_hints(self, url: str, listing: dict) -> tuple:
        host = _host(url)
        hosts = tuple(h for h in (host, _host(listing.get("url"))) if h and h != "the site")
        names = tuple(n for n in (listing.get("company"),) if n)
        return hosts, names

    def _code_from_email(self, listing: dict, state: dict) -> bool:
        """Enter the code a site just emailed, read from the inbox (Oracle's
        one-time sign-in code, a portal's "verify your email" code). False
        when there is no inbox, no email came, or the page refused it —
        then the step is yours, as before."""
        box = self._inbox()
        if box is None or self._code_tries >= 2:
            return False
        self._code_tries += 1
        hosts, names = self._mail_hints(state.get("url") or "", listing)
        since = min(self._auth_started or time.time(), time.time()) - 300
        self._log(listing, f"waiting for the code {_host(state.get('url'))} emailed")
        code = box.wait_for_code(since, hosts=hosts, names=names,
                                 halted=self._interrupted)
        if not code or code in self._codes_used:
            self._log(listing, "no code arrived in the inbox")
            return False
        self._codes_used.add(code)
        step = remoteauth.AuthStep(
            self.bridge, halted=self._interrupted,
            load_secs=float(getattr(self.cfg, "page_load_secs", 5)))
        refused = step.enter("verify", code)
        if refused:
            self._log(listing, f"the emailed code was not accepted: {refused}")
            return False
        self._step(state, 0, "entered the code from the email",
                   f"{_host(state.get('url'))} emailed a verification code")
        return True

    # ------------------------------------------------------------ endings

    def _no_page(self) -> AgentResult:
        """Nothing answered on the first page. Tell a skip from a stop from an
        extension that is not installed — only the last should halt a run."""
        if self._interrupted():
            return self._interrupted_result()
        if self._extension_seen():
            return AgentResult(
                "needs_review",
                "the extension is loaded but this page never reported — the "
                "tab may have been closed, or the form is in an iframe the "
                "content script cannot reach")
        raise RuntimeError(
            "the AJAP extension is not loaded in this browser — nothing can be "
            "filled. Open chrome://extensions, enable Developer mode, Load "
            "unpacked, and select the extension/ folder.")

    def _interrupted_result(self) -> AgentResult:
        if self.control is not None and self.control.stopped.is_set():
            return AgentResult("skipped", "stopped by operator")
        return AgentResult("skipped", "skipped by operator")

    def _block(self, listing: dict, state: dict, kind: str, why: str) -> AgentResult:
        """Park on something only you can do; the tab stays as it is."""
        self._record_state(listing, state)
        self.store.add_review_item(listing["id"], why, state.get("url", ""),
                                   kind=kind)
        self._log(listing, why)
        return AgentResult("needs_review", why)

    def _park(self, listing: dict, state: dict, why: str) -> AgentResult:
        self._record_state(listing, state)
        self.store.add_review_item(listing["id"], "Walk stopped", why,
                                   kind="blocker")
        self._log(listing, f"walk stopped: {why}")
        return AgentResult("needs_review", why)

    # ----------------------------------------------------------- recording

    def _note_consent(self, listing: dict, field: dict, label: str) -> bool:
        """List every box ticked on your behalf. Returns True when the box is
        not a recognised agreement (only possible with checkbox_mode "all")."""
        if field.get("recognised"):
            self.store.add_review_item(
                listing["id"], f"Agreed on your behalf: {label}",
                "ticked automatically — untick it in the tab if you disagree",
                kind="note")
            return False
        self.store.add_review_item(
            listing["id"], f"CHECK THIS — ticked without recognising it: {label}",
            "ticked because checkbox_mode is 'all'. If it states something "
            "untrue about you, untick it before submitting.", kind="blocker")
        return True

    def _file_leftover(self, listing: dict, item: dict):
        label = item.get("label") or "?"
        context = item.get("why") or ""
        options = item.get("options") or []
        if options:
            context += " options: " + " | ".join(str(o) for o in options)
        if item.get("required"):
            label = f"{label} (required)"
        self.store.add_review_item(listing["id"], label, context.strip(),
                                   kind="question")

    def _record_state(self, listing: dict, state: dict):
        self._record_errors(listing, state)
        self._record_controls(listing, state.get("controls") or [])

    def _record_errors(self, listing: dict, state: dict):
        for error in (state.get("errors") or [])[:10]:
            self.store.add_review_item(listing["id"], f"Form error: {error}",
                                       state.get("url", ""), kind="blocker")

    def _record_controls(self, listing: dict, controls: list):
        """Note the buttons on the page, so review knows what the form expects.
        Information only — nothing here clicks any of them."""
        if not controls:
            return
        names = [c.get("label") or c.get("value") or "?" for c in controls]
        primary = [c.get("label") or c.get("value") or "?" for c in controls
                   if c.get("primary")]
        context = "buttons on the page: " + " | ".join(names[:20])
        if len(names) > 20:
            context += f" (+{len(names) - 20} more)"
        if primary:
            context += ". Likely submit/continue: " + ", ".join(primary[:5])
        self.store.add_review_item(
            listing["id"], "Page actions (nothing was clicked)", context,
            kind="note")

    def _log(self, listing: dict, message: str):
        log.info("%s: %s", listing.get("id"), message)
        self.on_event({"type": "log", "listing_id": listing.get("id"),
                       "company": listing.get("company"),
                       "title": listing.get("title"), "message": message})

    # ------------------------------------------------------- cover letter

    def _cover_letter_text(self, listing: dict) -> str:
        """This application's cover letter: the one on record, else a new one.
        Empty when the engine is off or unavailable."""
        if self._cover_letter is None:
            app = self.store.application(listing["id"]) or {}
            text = app.get("cover_letter") or ""
            if not text:
                why_not = ""
                try:
                    from . import coverletter
                    text, why_not = coverletter.attempt(
                        self.cfg, self.store, listing,
                        posting_text=self._posting_text or "")
                except ImportError:
                    text = ""
                if text:
                    # Recorded only for a letter that was written, and as the
                    # engine that actually wrote it.
                    self.store.save_application(
                        listing["id"], cover_letter=text,
                        cover_letter_engine=config.normalize_cover_letter_engine(
                            getattr(self.cfg, "cover_letter_engine", "")))
                    # The PDF the recap links to and an upload slot attaches.
                    letter_file(self.store, listing, text, rewrite=True)
                elif why_not:
                    # No silent fallback: say plainly that there is no letter.
                    self.store.add_review_item(
                        listing["id"], "Cover letter not written",
                        f"{why_not}. Write or attach a cover letter yourself "
                        "if this application wants one.", kind="note")
                    self._log(listing, f"no cover letter: {why_not}")
            self._cover_letter = text or ""
        return self._cover_letter

    def _cover_letter_flagged(self, listing: dict) -> bool:
        """A written letter is read before it is sent — unless you already
        approved this one."""
        app = self.store.application(listing["id"]) or {}
        return not app.get("approved_at")

    # ------------------------------------------------------------ the model

    def _answerer(self, listing: dict):
        """A LocalAnswerer, or None with the reason logged once."""
        if not self._answerer_tried:
            self._answerer_tried = True
            self._answerer_obj = make_answerer(self.store, self.cfg, listing,
                                               self._posting_text or "")
        return self._answerer_obj

    def _read_posting(self) -> str:
        """The posting's text, read once from the first page — later pages are
        the form, which says nothing about the role."""
        try:
            page = self.bridge.run_command("page_text", {}, timeout=20.0) or {}
        except Exception as e:                      # best-effort
            log.info("could not read the posting text: %s", e)
            return ""
        return (page.get("text") or "").strip()

    # ------------------------------------------------------------ plumbing

    def _page_state(self, long: bool = False, first: bool = False):
        """Ask the page what it looks like, or None if nothing answers. After
        a step (`long`) the next page may be on another site, still loading;
        the posting itself (`first`) opens in a window nobody is looking at,
        where a page loads slowly and may be loaded a second time before it
        draws (the extension's awake_main.js)."""
        wait = float(getattr(self.cfg, "autofill_wait_secs", 12))
        if long:
            wait = max(wait, float(getattr(self.cfg, "page_arrive_secs", 45)))
        if first:
            wait = max(wait, float(getattr(self.cfg, "first_page_secs", 0) or 0))
        deadline = time.time() + wait
        while time.time() < deadline:
            if self._interrupted():
                return None
            state = self.bridge.run_command("page_state", {}, timeout=10.0)
            if state and not state.get("error"):
                if self._after_fill:
                    # For flow.decide: reached by pressing on from a page
                    # that was filled (or carrying on in the tab a pass left
                    # there), an Apply on a page with nothing to fill is the
                    # form's submit, never navigation.
                    state = dict(state, filled_before=True)
                return state
            time.sleep(_POLL_SLICE)
        return None

    def _await_report(self, timeout: float):
        """The extension's own /report, or None. Gives up early on Stop/Skip."""
        waited = 0.0
        while waited < timeout:
            if self._interrupted():
                return None
            report = self.bridge.wait_for_report(_POLL_SLICE)
            if report is not None:
                return report
            waited += _POLL_SLICE
        return None

    def _extension_seen(self) -> bool:
        """Has the extension spoken to the bridge at all this session? Zero hits
        on every route is an extension that is not installed."""
        hits = getattr(getattr(self.bridge, "state", None), "hits", None)
        if hits is None:
            hits = getattr(self.bridge, "hits", {})
        return any(hits.get(k) for k in ("plan", "report", "job", "ext_version",
                                         "command"))

    def _interrupted(self) -> bool:
        return self.control is not None and (self.control.stopped.is_set()
                                             or self.control.skip.is_set())


# ------------------------------------------------------------- read-back

# read_form's stand-in option list for a search-as-you-type field.
_SEARCHABLE = "(searchable — type to filter)"


def _field_for(answer: dict, fields: list):
    """The read-back field a recap answer describes: the one at its recorded
    index when the label agrees, else the only one with its label. None for
    an answer with no index — an upload whose input the page has since
    replaced with a filename chip, which there is nothing left to read."""
    from .reedit import label_key
    key = label_key(answer.get("label"))
    index = (answer.get("field") or {}).get("index")
    if not key or index is None:
        return None
    at = next((f for f in fields if f.get("idx") == index), None)
    if at is not None and label_key(at.get("label")) == key:
        return at
    same = [f for f in fields if label_key(f.get("label")) == key]
    return same[0] if len(same) == 1 else None


def _is_choice_widget(field: dict) -> bool:
    """A field whose shown text is the widget's own rendering of the pick
    (a searchable dropdown, a box, an upload): its presence is the check —
    the fill already confirmed the pick itself."""
    ftype = (field.get("type") or "").lower()
    return (ftype in ("checkbox", "file", "combobox")
            or field.get("options") == [_SEARCHABLE])


def _holds(answer: dict, field: dict) -> bool:
    """Whether the page shows this answer in this field."""
    from .reedit import value_stuck
    shown = str(field.get("value") or "")
    wanted = str(answer.get("value") or "")
    if not wanted.strip():
        return not shown.strip()
    if _is_choice_widget(field):
        return bool(shown.strip())
    return value_stuck(wanted, shown)


def _refillable(answer: dict, field: dict) -> bool:
    """fill_field can write it again: not an upload, not a lone box whose
    answer is just "checked"."""
    ftype = (field.get("type") or "").lower()
    return ftype != "file" and (answer.get("field") or {}).get("kind") != "file" \
        and bool(str(answer.get("value") or "").strip())


# A page holding this few fields beside an ATS frame is not the form.
_STRAY_FIELDS = 3


def _frame_before_stray_fields(state: dict, opened=()):
    """The ATS frame to open instead of filling this page, or None.

    A careers page that embeds the employer's ATS form in a frame, with a
    stray box or two of its own (TicketNest: the Greenhouse form in a frame, and
    a "text me the app" phone box in the footer). The frame is the
    application. Only when nothing on the page could be a form's own way on —
    no submit, no sign-in, no Apply / Next / "I accept" — so the page's field
    count is never touched and no button here is ever read as navigation
    because of the frame. Each frame once per walk."""
    fields = int(state.get("field_count") or 0)
    if not (0 < fields <= _STRAY_FIELDS) or state.get("submit_label") \
            or state.get("auth"):
        return None
    for control in state.get("controls") or []:
        label = control.get("label") or ""
        if flow.is_tab(control) or flow.is_step(control):
            continue
        if flow.classify(label) in ("open", "next", "stop") or flow.is_consent(label):
            return None
    return next((f for f in state.get("frames") or [] if f not in opened), None)


def _page_key(state: dict) -> tuple:
    """What changes when a step lands somewhere new."""
    return (state.get("url") or "", int(state.get("field_count") or 0),
            tuple(c.get("label") or "" for c in state.get("controls") or []),
            bool(state.get("dialog")))


def _matcher_site(url) -> bool:
    """Whether the page is on a site whose posting has a resume matcher
    beside its Apply (see ats.APPLY_BESIDE_UPLOAD)."""
    from . import ats
    return ats.vendor(url) in ats.APPLY_BESIDE_UPLOAD


def _moved(before: dict, after: dict) -> bool:
    """Whether the page is another one than `before`: its URL (less the
    fragment) or its sign-in step changed."""
    strip = lambda u: str(u or "").split("#")[0]
    return (strip(after.get("url")) != strip(before.get("url"))
            or after.get("auth") != before.get("auth"))


def _host(url) -> str:
    """The site a URL is on, for messages ("careers.medivo.com")."""
    from urllib.parse import urlsplit
    try:
        host = urlsplit(str(url or "")).hostname or ""
    except ValueError:
        host = ""
    return (host[4:] if host.startswith("www.") else host) or "the site"


def _short(value, limit: int = 60) -> str:
    text = " ".join(str(value or "").split())
    return repr(text if len(text) <= limit else text[:limit - 1] + "…")


def make_answerer(store, cfg, listing: dict, posting_text: str = ""):
    """A LocalAnswerer for this listing, or None (logged) when Claude Code is
    not there to answer. Shared by the fill and by Request changes.

    Claude (`claude -p`) is the only writer: with the CLI missing there is no
    fallback, and the questions are left for the human.
    """
    from . import claudecode, localai

    if not claudecode.available():
        log.warning("AI answers are on but the `claude` CLI is not installed "
                    "— leftover questions are left for you")
        return None
    job = {"company": listing.get("company") or "",
           "title": listing.get("title") or "",
           "location": listing.get("location") or ""}
    if posting_text:
        job["description"] = posting_text
    # This person's saved writing (Profile ▸ Extra context), read now from
    # their own database: the answerer never touches the store again.
    try:
        from . import knowledge
        library = knowledge.load(cfg, store) or None
    except Exception as e:          # a bonus source, never a blocker
        log.warning("extra context unavailable: %s", e)
        library = None
    return localai.LocalAnswerer(
        resume_text=load_resume_text(store, cfg), profile=store.profile_all(),
        job=job, knowledge=library,
        model=getattr(cfg, "answers_model", "") or localai.CLAUDE_MODEL,
        timeout=float(getattr(cfg, "answers_timeout_secs", 0)
                      or localai.CLAUDE_TIMEOUT_SECS))


def load_resume_text(store, cfg) -> str:
    """The resume as text, preferring the LaTeX source: its headings, dates
    and bullet grouping are what make a resume answerable."""
    from . import resume as resume_mod

    docs = {d["kind"]: d["path"] for d in store.docs()}
    pdf = docs.get("resume", "")

    # Relative paths ("asset/resume.tex") are anchored to the folder holding
    # this person's asset/ — the repo for person 1, data/people/<id>/ for
    # anyone else — never to the cwd, and never to another person's files.
    own = getattr(cfg, "asset_dir", "")
    root = (os.path.dirname(os.path.normpath(own)) if own
            else config.PROJECT_ROOT)

    def resolve(path: str) -> str:
        if not path:
            return ""
        return path if os.path.isabs(path) else os.path.join(root, path)

    for candidate in (resolve(getattr(cfg, "resume_source_path", "")),
                      os.path.splitext(resolve(pdf))[0] + ".tex" if pdf else "",
                      os.path.join(os.path.dirname(resolve(pdf) or ""), "resume.tex")):
        if candidate and os.path.exists(candidate):
            try:
                with open(candidate, encoding="utf-8") as fh:
                    return fh.read()
            except OSError:
                pass
    pdf = resolve(pdf)
    if pdf and os.path.exists(pdf):
        try:
            return resume_mod.extract_text(pdf)
        except Exception:
            pass
    return ""


def letter_file(store, listing: dict, text: str, rewrite: bool = False):
    """The cover-letter PDF the bridge serves for this listing (its
    /file/cover_letter route reads coverletter.file_path), written when missing
    or when `rewrite`. None when it cannot be produced."""
    try:
        from . import coverletter
    except ImportError:
        return None
    try:
        # Only a person's own store names a folder; without one the
        # module's single-person default applies.
        where = ({"data_dir": store.data_dir}
                 if getattr(store, "data_dir", "") else {})
        existing = None if rewrite else coverletter.file_path(listing["id"],
                                                              **where)
        return existing or coverletter.write_file(text, store.profile_all(),
                                                  listing, **where)
    except Exception as e:       # a failed render must not fail the application
        log.warning("could not write the cover letter file: %s", e)
        return None
