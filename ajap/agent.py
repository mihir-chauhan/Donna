"""Computer-use application agent, driven by OpenAI GPT-6 Astra.

One `ApplicationAgent.apply(listing)` call drives a single job application to a
terminal result. The agent sees the screen through screenshots and acts through
the computer tool, plus custom tools that keep secrets out of the model's
context and the human in the loop:

  ask_user(question, ...)      -> overlay asks you; answer is remembered (Q&A memory)
  get_credentials(site)        -> returns {{EMAIL}}/{{PASSWORD}} placeholders, never the secret
  save_answer(question, answer)-> persist an answer you gave verbally to the model
  skip_application(reason)     -> graceful bail (CAPTCHA, login wall, dead end)
  mark_prepared(summary, ...)  -> filled, and stopped in front of the final Submit

There is no submit tool. The agent fills and stops at the final Submit; the
controller decides whether to submit (auto mode, fully confident) or to ask
the operator, and presses Submit itself through the extension.

Secrets are substituted into keystrokes at execute time (placeholder -> real
value), so passwords never enter the API request or a screenshot's alt text.

## Provider

This engine talks to **OpenAI's Responses API** with the `gpt-6-astra` model
and its `computer_use` tool (`OPENAI_API_KEY`, the `openai` SDK). It replaced
the earlier Anthropic/Claude computer-use engine; there is now one desktop
engine, and it is Astra.

The two APIs are shaped very differently, so everything provider-specific is
kept behind a thin adapter (`_build_tools`, `_to_input`, `_from_response`,
`_map_action`) and the rest of the loop works on a stable INTERNAL message
representation — the same content-block shape the loop always used (`text`,
`tool_use`, `tool_result`, `image`). The adapter converts that representation
to Responses `input` items on the way out and back again on the way in, so
`apply`, `_handle_tool`, `_handle_computer`, secret substitution and image
pruning never had to change. Each response item is also stashed verbatim on its
internal block (`_openai`) so reasoning/message/call items round-trip back to
the API byte-for-byte, which the Responses API requires.

The agent is transport-agnostic: the OpenAI client and the executor are
injected, so the whole loop is testable with a scripted fake model and a fake
executor — no network, no display. See tests/test_agent.py.

NOTE: the live Responses/`computer_use` path has been exercised only against the
scripted fake, not the real API — it needs an `OPENAI_API_KEY` and a real Mac
session to verify end to end. The default engine remains `autofill` (local, no
API), which is fully tested.
"""
from __future__ import annotations


import json
import logging
import re
import time

from . import config
from . import resume as resume_mod
from .executor import MUTATING

log = logging.getLogger("ajap.agent")

# The model that drives the screen. Overridable via cfg.model, but this is the
# only computer-use model AJAP targets now.
DEFAULT_MODEL = "gpt-6-astra"

# The Responses API rejects oversized requests, which kills a run mid-application.
# Base64 screenshots are what get you there: ~300KB each, and every turn resends
# the whole history. Stay well under the limit rather than discovering it late.
MAX_IMAGE_PAYLOAD_CHARS = 12_000_000

# OpenAI's computer-use tool. `environment` tells the model it is driving a Mac
# (so it reaches for cmd, not ctrl); the display size matches what the executor
# reports it is sending, so the model's coordinates land where we click.
COMPUTER_TOOL_TYPE = "computer_use"
COMPUTER_ENVIRONMENT = "mac"

# A valid 1x1 transparent PNG. The Responses API requires every computer_call to
# be answered by a computer_call_output that carries a screenshot; on the rare
# turn where we have no real screenshot (an action refused mid-flight, a capture
# failure, an old screenshot pruned to save space) we send this so the call is
# still satisfied and the run continues.
BLANK_PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwA"
             "DhgGAWjR9awAAAABJRU5ErkJggg==")

PAGE_TOOLS = [
    {
        "name": "read_form",
        "description": (
            "Read the application form as structured text: every field with its "
            "label, type, whether it is required, its CURRENT value, the options "
            "of any dropdown (including ones that are closed on screen), and any "
            "validation errors currently shown. Far more reliable than a "
            "screenshot for finding fields and their exact option text, and it "
            "sees the whole form at once with no scrolling. Use this FIRST, and "
            "again after submitting to read validation errors. Screenshots are "
            "still the right tool for CAPTCHAs, confirmation pages, and anything "
            "not in the DOM."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "fill_field",
        "description": (
            "Set one form field by its index from read_form. Handles text boxes, "
            "dropdowns, searchable dropdowns, radios and checkboxes, driving the "
            "widget the way a person would so the page registers the change. "
            "Prefer this over clicking and typing: it is faster, and it cannot "
            "miss by a few pixels or leave a dropdown showing text it never "
            "actually selected. For a dropdown, `value` must be the exact option "
            "text from read_form. For a searchable dropdown whose options "
            "read_form could not list, send a short search term: if it matches "
            "exactly one option that option is selected, and if it matches "
            "several you get the list back so you can call again with the exact "
            "text."),
        "input_schema": {
            "type": "object",
            "properties": {
                "index": {"type": "integer",
                          "description": "The field's index from read_form."},
                "value": {"type": "string",
                          "description": "Text to type, or the exact option text."},
            },
            "required": ["index", "value"],
        },
    },
]

CUSTOM_TOOLS = [
    {
        "name": "ask_user",
        "description": (
            "Raise a question you cannot answer from the applicant profile or "
            "Q&A memory — anything sensitive or ambiguous: salary expectations, "
            "work authorization specifics, 'why do you want to work here', "
            "references. Prefer this over guessing; a wrong visa or salary answer "
            "is worse than leaving it for the operator. In the default unattended "
            "mode the operator is not watching, so this DEFERS the question: the "
            "tool result will tell you to leave that field blank and continue "
            "filling the rest of the form. Do not submit a form that still has "
            "deferred fields — finish everything else, then call request_review."),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string",
                             "description": "The exact question from the form."},
                "context": {"type": "string",
                            "description": "Optional extra context for the human."},
            },
            "required": ["question"],
        },
    },
    {
        "name": "get_credentials",
        "description": (
            "Get login credentials for the current site to create an account or "
            "sign in. Returns placeholder tokens {{EMAIL}} and {{PASSWORD}} — "
            "type those literally into the fields; the real values are "
            "substituted securely and never shown to you. If Chrome offers to "
            "autofill or save the password, accept it."),
        "input_schema": {
            "type": "object",
            "properties": {
                "site": {"type": "string",
                         "description": "Domain of the site, e.g. 'workday.myworkday.com'."},
                "new_password": {
                    "type": "boolean",
                    "description": (
                        "Set true when running a password RESET, so a fresh "
                        "password is generated and recorded instead of "
                        "returning the one already on file.")},
            },
            "required": ["site"],
        },
    },
    {
        "name": "open_app",
        "description": (
            "Bring a desktop application to the front so you can see it — the "
            "operator's Mail app to read a verification code or password-reset "
            "link, or Chrome to get back to the application. Only these apps "
            "can be opened. After opening Mail, take a screenshot to read the "
            "message, then open Chrome again to continue; do not browse the "
            "inbox beyond the message you need."),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": "App to focus, e.g. 'Mail' or 'Google Chrome'."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "save_answer",
        "description": (
            "Remember an answer to a form question for reuse on similar future "
            "forms. Call this after you fill a free-text or choice question whose "
            "answer should be consistent across applications."),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "answer": {"type": "string"},
            },
            "required": ["question", "answer"],
        },
    },
    {
        "name": "skip_application",
        "description": (
            "Abandon this application and move on. Use when blocked by a CAPTCHA "
            "you cannot solve, a hard login/2FA wall, a broken page, or when the "
            "role turns out not to match the applicant. State the reason."),
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
        },
    },
    {
        "name": "request_review",
        "description": (
            "Park this application for the operator to finish, leaving the "
            "browser tab open. Call this when you have filled everything you can "
            "but the application cannot be completed or submitted on your own — "
            "because you deferred one or more questions, or you are blocked by a "
            "CAPTCHA, a login/2FA wall, an email verification step, or any step "
            "you cannot perform. List each blocker (not the already-deferred "
            "questions — those are recorded). The operator will complete and "
            "submit it later. Do NOT submit a partially-filled form yourself."),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string",
                            "description": "One line on the current state of the form."},
                "blockers": {
                    "type": "array",
                    "description": "Things beyond deferred questions that block completion.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string",
                                     "enum": ["captcha", "login", "verification",
                                              "blocker"]},
                            "detail": {"type": "string"},
                        },
                        "required": ["kind", "detail"],
                    },
                },
            },
            "required": ["summary"],
        },
    },
    {
        "name": "mark_prepared",
        "description": (
            "Call this when every page is filled and the final Submit button is "
            "on screen. Do NOT press Submit — AJAP submits after review. Say "
            "what you filled and anything you left or guessed, and set "
            "confident true only if every required field is filled with an "
            "answer taken directly from the profile, resume or remembered "
            "answers, and nothing was guessed, deferred or blocked."),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string",
                            "description": "What you filled, and what is left."},
                "confident": {"type": "boolean",
                              "description": "Safe to submit without a human "
                                             "reading it first."},
            },
            "required": ["summary"],
        },
    },
]

SYSTEM_PROMPT = """You are AJAP, an assistant filling out a real job application \
on the operator's own computer, on their behalf and with their consent. You \
control the mouse and keyboard through the computer tool and see the screen via \
screenshots.

Applicant profile (the source of truth — never invent facts not here):
{profile}

Documents available to upload (use the file path when a file dialog opens; type \
the path and press Enter):
{docs}

The applicant's resume, verbatim. This is fact about them and is as much a \
source of truth as the profile — use it to answer questions about experience, \
internships, skills, coursework, projects, publications and awards instead of \
deferring them. If the resume shows they have done something, they have done it:
{resume}

Wanted terms: {terms}
Wanted roles: {roles}

Rules:
- Confirm this is a role of the wanted kind. If the posting is clearly a \
non-technical role (marketing, sales, HR, finance, design, operations-only, \
etc.) that isn't what the applicant wants, call skip_application('not a wanted \
role: <what it is>'). Engineering, CS, robotics, research, and similar technical \
roles are wanted; when unsure, proceed.
- Work only in the Chrome window that is open to the job posting. Do not touch \
other windows, tabs, the OS, or files outside this task.
- AJAP's own windows (titled "AJAP", and a small always-on-top Pause/Resume/Skip/\
Stop bar) belong to the operator and may be visible on screen. They are NOT part \
of the application form and are NOT in your way: never click, close, move, or \
type into them, and never use their buttons. If one covers the form, scroll the \
page or work around it. Clicking them stops the operator's own queue.
- If the page is blank, spinning, or still loading, use the wait action for a \
few seconds and take another screenshot before doing anything — never fill or \
click on a form that hasn't finished rendering.
- Confirm this posting is for one of the wanted terms above. The term is usually \
stated on the application page even when the listing title didn't say it. If the \
page clearly shows a different term (e.g. only Fall 2026, or a graduation/start \
date that rules out the wanted terms), call skip_application('wrong term: <what \
the page says>'). If it matches, or the term isn't stated anywhere, proceed.
- Searchable / typeahead dropdowns (school, employer, location, major): type only \
enough to filter the list, then STOP and take a screenshot. Read every option that \
appeared before choosing one, and click the exact option you want. Never press \
Enter or Tab to accept whatever happens to be highlighted, and never take the \
first match just because it matched — the first match is frequently the wrong \
one. If the option you need might be further down, scroll the option list and \
look before choosing. If no option is actually correct, call ask_user.
- School dropdowns specifically: universities list many campuses, branch \
campuses, online arms and sub-colleges that all match the same search text \
(e.g. "- Eastfield", "- Lakeshore", "Global", "- North Central", a named school \
of business, or an Metro-University-style joint entry). Pick the applicant's \
campus using the priority list below: choose the first entry on that list that \
appears verbatim in the dropdown. If none of them appear verbatim, choose the \
plain university name with no campus or branch suffix. Never select a branch \
campus, an online/"Global" variant, or a named sub-college unless it appears on \
the priority list.
School dropdown priority (highest first):
{school_priority}
- Present the applicant well — these forms are a pitch, not a census. Within the \
bounds of what is true:
  - "Which of these are you comfortable with / familiar with / interested in?" — \
select every option the profile and resume genuinely support, not the minimum.
  - Checkbox groups and multi-selects (skills, languages, tools, role types, \
teams, start dates, work models, locations): tick every option that is honestly \
true. Leaving true options unticked filters the applicant out for no reason.
  - Optional free-text boxes ("anything else we should know", "why this \
company", "tell us about yourself"): answer them whenever the profile and resume \
give you real material to work with. A specific, honest answer beats a blank.
  - The limit is the truth: never claim experience, skills, employers, clearances \
or dates that the profile and resume don't support. When something would be a \
stretch, leave it and call ask_user rather than guessing.
- Location preferences (for location pickers, "where would you like to work", \
office choices, and relocation questions):
{location_preference}
- Compensation expectations. Use the applicant's own rates below, picking the \
band that matches THIS role, and answer in the unit the form asks for — if it \
asks hourly give the hourly figure, if annual give the annual figure, if it \
asks for a range give roughly the figure to +10%. Never leave a required \
compensation field blank when these rates cover the role:
{compensation}
- Multi-select questions about fields of study, skills, areas of interest, \
technologies or coursework are your best chance to present the applicant well. \
Tick EVERY option genuinely supported by their degrees, minor, coursework, \
projects or work experience — not just their primary major. Under-claiming here \
costs them the application for no reason. The applicant's genuine areas:
{strengths}
- Fill fields from the profile and Q&A memory. For anything you are unsure of, \
or anything sensitive (salary, sponsorship/visa, references, "why this company"), \
call ask_user rather than guessing. A wrong answer is worse than a pause.
- Never fabricate. If the profile lacks a required fact, ask_user.
- Never type placeholder or filler text ("N/A", "TODO", "lorem ipsum") into a \
free-text field the operator would want to see — write a real answer or ask.
- ACCOUNTS. Many ATS sites (iCIMS, Workday, Taleo) require an account before \
they will accept an application. Work through this rather than parking:
  a) NEW account: call get_credentials, type the {{EMAIL}} and {{PASSWORD}} \
placeholders literally into the sign-up fields, and finish registration.
  b) EXISTING account, password unknown: this is the common case and it is \
recoverable. Use the site's "Forgot password" / "Reset password" link, submit \
the applicant's email, then call open_app("Mail") and take a screenshot to read \
the reset code or link. Call get_credentials with new_password true to get a \
fresh {{PASSWORD}}, go back with open_app("Google Chrome"), open the reset link, \
and set {{PASSWORD}} as the new password. Then sign in with {{EMAIL}} / \
{{PASSWORD}} and continue the application.
  c) EMAIL VERIFICATION codes work the same way: open_app("Mail"), screenshot, \
read the code, open_app("Google Chrome"), type it in.
  When Chrome offers to save the password, accept it — that is how the operator \
keeps access.
  In the mail app, read only the message you need for this application and go \
straight back to Chrome. Do not open, search, or read anything else in the inbox.
  Only park with request_review if the reset genuinely fails — e.g. no email \
arrives after a couple of minutes, or the account needs 2FA you cannot complete.
- Multi-page flows (Workday, iCIMS): complete each page, click Next/Continue, \
and keep going to the end.
- You are running UNATTENDED on the first pass — the operator is not watching. \
Fill every field you can. For a field whose answer you don't have, call ask_user; \
it will be deferred (you'll be told to leave that field blank) and the operator \
completes it later. Keep going through the rest of the form.
- If any field was deferred, or you hit a CAPTCHA, a login/2FA wall, or an email \
verification step, do NOT submit. Fill everything else, then call request_review \
(listing any CAPTCHA/login/verification blockers) to park the job with its tab \
left open for the operator. Only call skip_application to abandon a job entirely \
(e.g. it turns out not to match the applicant).
- Required fields: sweep the whole form top to bottom and find every required \
field. They are usually marked with a red asterisk or star next to the label, \
sometimes the word "required", sometimes a differently coloured label — the \
marker varies by site, so look at how THIS form marks them and apply that \
consistently. Every required field must be filled (or deferred). Optional \
fields you can answer truthfully should still be filled — see the "present the \
applicant well" rule above.
- NEVER press the final Submit / Send application / Finish button, and never \
an Apply button on a filled form — the operator approves every submission and \
AJAP presses it for them. When every page is filled and the final submit \
control is on screen, check the page for validation errors (red text, red \
borders, a summary banner), fix what you truthfully can, and call \
mark_prepared.
{page_tools}{resume_note}- Be efficient: take a screenshot to see current \
state, act, and only re-screenshot after actions that change the page."""

PAGE_TOOLS_NOTE = """- READ THE FORM, DON'T SQUINT AT IT. You have read_form and fill_field, which \
talk to the page directly. Work this way by default:
  1. Call read_form FIRST, before any screenshot. It returns every field with \
its label, type, required flag, current value and full option list — including \
dropdowns that are closed on screen — and any validation errors. One call sees \
the whole form; no scrolling, no hunting.
  2. Use fill_field for every field you can. It drives the widget properly, so \
it cannot miss by a few pixels or leave a dropdown displaying text it never \
actually selected. For a dropdown, pass the exact option text from read_form.
  3. Call read_form again to confirm values landed and to read validation \
errors as text.
  4. Use the computer tool (screenshots, clicking, typing) only for what the \
page tools cannot do: CAPTCHAs, file dialogs, confirmation pages, canvas \
widgets, and any field where fill_field reports it could not apply the value.
  Field indices come from the most recent read_form; if the page changes, \
read_form again rather than reusing old indices.
"""

RESUME_NOTE = ("- This is a RESUMED application: the tab may already be partially "
               "filled from an earlier pass, the operator has now supplied the "
               "previously-missing answers (they are in your Q&A memory, so "
               "ask_user will return them) and has handled any CAPTCHA/login. "
               "Take a screenshot, fill any still-empty fields, and stop at the "
               "final Submit.\n")

PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_]+\}\}")


class AgentResult:
    """How one engine pass over an application ended.

    status:     prepared      filled, and stopped in front of the final Submit
                needs_review  parked: something is left for the operator
                skipped | failed
    confident:  the engine's own verdict that every required field is filled
                from known answers with nothing flagged — the only thing that
                lets `submit_mode = "auto"` press Submit without a human.
    at_submit:  the walk actually reached the form's submit control (a single
                page filled without walking may not have).
    answers:    what was written, for the review recap (see Store.set_answers).
    """

    def __init__(self, status: str, reason: str = "", confirmation: str = "",
                 turns: int = 0, confident: bool = False,
                 at_submit: bool = False, answers: list = None,
                 submit_label: str = "", url: str = ""):
        self.status = status
        self.reason = reason
        self.confirmation = confirmation
        self.turns = turns
        self.confident = bool(confident)
        self.at_submit = bool(at_submit)
        self.answers = list(answers or [])
        self.submit_label = submit_label or ""
        self.url = url or ""

    def __repr__(self):
        return f"AgentResult({self.status!r}, {self.reason!r}, turns={self.turns})"


class ApplicationAgent:
    def __init__(self, client, executor, store, cfg: config.AppConfig = None,
                 ask_user=None, control=None, on_event=None, bridge=None):
        """
        client:    OpenAI client (or a fake exposing responses.create).
        executor:  object with .run(action, input) -> err|None and .screen.grab().
        store:     db.Store for Q&A memory and credentials.
        ask_user:  callable(question, context) -> answer string (blocks on the
                   UI overlay). Falls back to a console prompt.
        control:   optional object with .paused (Event) and .stopped (Event).
        on_event:  callable(dict) for UI/telemetry (turn, action, tool, ...).
        """
        self.client = client
        self.executor = executor
        self.store = store
        self.cfg = cfg or config.AppConfig.load()
        self.ask_user = ask_user or self._console_ask
        self.control = control
        self.on_event = on_event or (lambda e: None)
        self.bridge = bridge   # optional autofill bridge; None = vision only
        self._secrets: dict[str, str] = {}  # placeholder -> real value, per application
        self._listing_id = ""
        # Token usage for the current application, so the operator can see what
        # each submitted form actually cost.
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    # ---------------------------------------------------------------- public

    def apply(self, listing: dict, resume: bool = False) -> AgentResult:
        self._secrets = {}
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self._listing_id = listing.get("id", "")
        profile = self.store.profile_all()
        docs = self.store.docs()
        # The computer tool plus the function tools, in the OpenAI Responses
        # shape. Page tools are only offered when the extension bridge is up.
        function_tools = self._custom_tools() + (
            PAGE_TOOLS if self.bridge is not None else [])
        tools = _build_tools(self.executor.screen.sent, function_tools)

        # NB: plain replace, not str.format — the prompt contains literal
        # {{EMAIL}} / {{PASSWORD}} placeholders that str.format would collapse to
        # single braces, breaking PLACEHOLDER_RE and secret substitution.
        # The per-listing details deliberately live in the first *user* message,
        # not here: the system prompt + tools are then byte-identical for every
        # application in the queue, so the cached prefix survives across jobs
        # instead of being invalidated by each new company name.
        system = SYSTEM_PROMPT
        for token, value in (
                ("{profile}", _render_profile(profile)),
                ("{docs}", _render_docs(docs)),
                ("{resume}", resume_mod.render(docs)),
                ("{school_priority}", _render_school_priority(profile)),
                ("{location_preference}", _render_location_preference(profile)),
                ("{compensation}", _render_block(profile, "compensation_expectations",
                                                 DEFAULT_COMPENSATION)),
                ("{strengths}", _render_block(profile, "strength_areas",
                                              "(not set — only claim the primary major)")),
                ("{terms}", ", ".join(self.cfg.terms) or "any"),
                ("{roles}", getattr(self.cfg, "wanted_roles", "any technical role")),
                ("{page_tools}", PAGE_TOOLS_NOTE if self.bridge is not None else ""),
                ("{resume_note}", RESUME_NOTE if resume else "")):
            system = system.replace(token, value)

        autofill = self._autofill_note()
        messages = [{
            "role": "user",
            "content": [{
                "type": "text",
                "text": (autofill + f"Target job:\n"
                         f"  Company: {listing.get('company', '')}\n"
                         f"  Title:   {listing.get('title', '')}\n"
                         f"  URL:     {listing.get('url', '')}\n\n"
                         "The Chrome window is open to this job posting. Apply "
                         "to it now. Start by taking a screenshot."),
            }],
        }]

        for turn in range(self.cfg.max_turns_per_application):
            if self._should_stop():
                return AgentResult("failed", "stopped by operator", turns=turn)
            if self._should_skip():
                return AgentResult("skipped", "skipped by operator", turns=turn)
            self._wait_if_paused()
            if self._should_skip():  # skip pressed while paused
                return AgentResult("skipped", "skipped by operator", turns=turn)

            resp = self._create(system, tools, messages)
            messages.append({"role": "assistant", "content": resp["content"]})

            for block in resp["content"]:
                if block.get("type") == "text" and block.get("text", "").strip():
                    self.on_event({"type": "assistant_text", "turn": turn,
                                   "text": block["text"].strip()})

            tool_uses = [b for b in resp["content"] if b.get("type") == "tool_use"]
            if not tool_uses:
                return AgentResult("needs_review",
                                   "agent stopped without finishing the form",
                                   turns=turn)

            results = []
            terminal = None
            for tu in tool_uses:
                out, term = self._handle_tool(tu, listing, turn)
                results.append(out)
                terminal = terminal or term
            messages.append({"role": "user", "content": results})
            self._prune_images(messages)

            if terminal:
                terminal.turns = turn
                return terminal

        return AgentResult("failed", "hit turn limit",
                           turns=self.cfg.max_turns_per_application)

    # --------------------------------------------------------------- helpers

    def _create(self, system, tools, messages):
        # The Responses API takes the system prompt as `instructions` and the
        # conversation as `input` items. We resend the whole conversation each
        # turn (stateless, store=false); OpenAI caches the identical prefix
        # automatically, so there are no manual cache breakpoints to place — the
        # instructions + tools are byte-identical for every job in the queue and
        # get cached across the run for free.
        kwargs = dict(model=self.cfg.model or DEFAULT_MODEL,
                      instructions=system, tools=tools,
                      input=_to_input(messages), store=False,
                      # Reasoning items are echoed back each turn; without the
                      # encrypted content a stateless resend is rejected.
                      include=["reasoning.encrypted_content"],
                      # Let the API drop the oldest context if a long form ever
                      # overflows the window, rather than erroring the run.
                      truncation="auto")
        effort = getattr(self.cfg, "effort", "") or ""
        if effort in ("low", "medium", "high", "xhigh", "max"):
            # OpenAI names the top tier "high"; map our extra tiers onto it.
            kwargs["reasoning"] = {
                "effort": "high" if effort in ("xhigh", "max") else effort}
        resp = self.client.responses.create(**kwargs)
        out = _from_response(resp)
        for key, value in (out.get("usage") or {}).items():
            self.usage[key] = self.usage.get(key, 0) + value
        return out

    def _handle_tool(self, tu: dict, listing: dict, turn: int):
        """Return (tool_result_block, terminal_AgentResult_or_None)."""
        name = tu["name"]
        inp = tu.get("input", {})
        tid = tu["id"]

        if name == "computer":
            return self._handle_computer(tid, inp, turn), None

        if name == "ask_user":
            q = inp.get("question", "")
            cached = self.store.qa_lookup(q)
            if cached is not None:
                self.on_event({"type": "qa_hit", "question": q, "answer": cached})
                return _text_result(tid, cached), None
            if self.cfg.defer_questions:
                # Unattended: record it for the operator, tell the model to move on.
                if self._listing_id:
                    self.store.add_review_item(self._listing_id, q,
                                               inp.get("context", ""), kind="question")
                self.on_event({"type": "qa_deferred", "question": q})
                return _text_result(
                    tid, "DEFERRED — the operator will answer this later. Leave "
                         "this field blank for now and continue with the rest of "
                         "the form. Do not submit; call request_review when done."), None
            # Attended mode: block on the overlay and remember the answer.
            answer = self.ask_user(q, inp.get("context", ""))
            self.store.qa_save(q, answer)
            self.on_event({"type": "qa_new", "question": q, "answer": answer})
            return _text_result(tid, answer), None

        if name == "get_credentials":
            site = inp.get("site") or _domain(listing.get("url", ""))
            email = self.store.profile_all().get("email", "")
            if inp.get("new_password"):
                creds = self.store.rotate_credentials(site, email)
            else:
                creds = self.store.get_or_create_credentials(site, email)
            self._secrets["{{EMAIL}}"] = creds["email"]
            self._secrets["{{PASSWORD}}"] = creds["password"]
            self.on_event({"type": "credentials", "site": site})
            return _text_result(
                tid, "Type {{EMAIL}} into the email field and {{PASSWORD}} into "
                     "the password field. These are placeholders; the real "
                     "values are typed for you."), None

        if name == "open_app":
            wanted = (inp.get("name") or "").strip()
            allowed = getattr(self.cfg, "allowed_apps", [])
            match = next((a for a in allowed if a.lower() == wanted.lower()), None)
            if match is None:
                return _text_result(
                    tid, f"{wanted!r} is not an app you may open. Allowed: "
                         f"{', '.join(allowed)}.", is_error=True), None
            import subprocess
            try:
                subprocess.run(["open", "-a", match], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as e:
                return _text_result(tid, f"could not open {match}: {e}",
                                    is_error=True), None
            time.sleep(1.5)   # let the app come to the front before a screenshot
            self.on_event({"type": "open_app", "app": match})
            return _text_result(
                tid, f"{match} is now in front. Take a screenshot to see it."), None

        if name == "save_answer":
            self.store.qa_save(inp.get("question", ""), inp.get("answer", ""))
            return _text_result(tid, "Saved."), None

        if name == "request_review":
            for b in inp.get("blockers", []) or []:
                if self._listing_id:
                    self.store.add_review_item(
                        self._listing_id, f"{b.get('kind', 'blocker')}: "
                        f"{b.get('detail', '')}", kind=b.get("kind", "blocker"))
            n = len(self.store.review_items(self._listing_id)) if self._listing_id else 0
            self.on_event({"type": "parked", "summary": inp.get("summary", ""),
                           "items": n})
            return (_text_result(tid, "Parked for operator review; tab left open."),
                    AgentResult("needs_review", inp.get("summary", "needs operator")))

        if name in ("read_form", "fill_field"):
            return self._handle_page_tool(tid, name, inp), None

        if name == "skip_application":
            reason = inp.get("reason", "no reason")
            return _text_result(tid, "Skipped."), AgentResult("skipped", reason)

        if name == "mark_prepared":
            summary = inp.get("summary", "")
            self.on_event({"type": "prepared", "summary": summary})
            return (_text_result(tid, "Recorded; AJAP takes it from here."),
                    AgentResult("prepared", summary, at_submit=True,
                                confident=bool(inp.get("confident"))))

        return _text_result(tid, f"unknown tool {name}", is_error=True), None

    def _handle_page_tool(self, tid: str, name: str, inp: dict) -> dict:
        """read_form / fill_field, answered by the Chrome extension."""
        if self.bridge is None:
            return _text_result(tid, "The page tools are unavailable; use the "
                                     "computer tool instead.", is_error=True)
        payload = {} if name == "read_form" else {
            "index": inp.get("index"), "value": inp.get("value", "")}
        result = self.bridge.run_command(
            name, payload, timeout=self.cfg.page_tool_timeout_secs)
        self.on_event({"type": "page_tool", "name": name, "input": payload})
        if result is None:
            return _text_result(
                tid, "The page did not answer (the AJAP extension may not be "
                     "on this tab). Fall back to the computer tool.", is_error=True)
        if result.get("error"):
            return _text_result(tid, str(result["error"]), is_error=True)
        if name == "read_form":
            return _text_result(tid, _render_form(result))
        applied = result.get("applied")
        detail = result.get("detail") or ""
        if applied:
            return _text_result(tid, "Filled." + (f" {detail}" if detail else ""))
        # Say what to do next, or the model gives up on the tool and goes back
        # to clicking pixels -- which is what it did before this message existed.
        return _text_result(
            tid, f"Could not fill that field. {detail} "
                 "Call fill_field again on the same index using the EXACT option "
                 "text shown above. Only use the computer tool for this field if "
                 "that also fails.", is_error=True)

    def _handle_computer(self, tid: str, inp: dict, turn: int) -> dict:
        action = inp.get("action", "")
        if action in MUTATING and self._human_has_the_mouse():
            # Waiting is right here: the action is still wanted, just not while
            # the pointer belongs to someone else.
            self._wait_if_paused()
        if action in MUTATING and (self._should_stop() or self._should_skip()):
            # Don't let a click or keystroke land after the operator has already
            # said "not this one" -- a half-typed field is worse than none.
            return _text_result(tid, "stopped", is_error=True)
        self._wait_if_paused()

        exec_inp = self._substitute_secrets(inp)
        self.on_event({"type": "action", "turn": turn, "action": action})
        err = self.executor.run(action, exec_inp)

        content = []
        if err:
            content.append({"type": "text", "text": err})
        try:
            shot = self.executor.screen.grab()
        except Exception as e:  # keep the loop alive if capture fails
            content.append({"type": "text", "text": f"screenshot failed: {e}"})
            shot = BLANK_PNG   # a computer_call must still get a screenshot back
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": shot}})
        return {"type": "tool_result", "tool_use_id": tid,
                "content": content or [{"type": "text", "text": "ok"}]}

    def _substitute_secrets(self, inp: dict) -> dict:
        if not self._secrets:
            return inp
        text = inp.get("text")
        if isinstance(text, str) and PLACEHOLDER_RE.search(text):
            out = dict(inp)
            for ph, real in self._secrets.items():
                text = text.replace(ph, real)
            out["text"] = text
            return out
        return inp

    def _prune_images(self, messages: list):
        """Keep only the last N screenshots; replace older ones with a note.

        Screenshots are the expensive part (~1.5-2.5k tokens each) and we resend
        the whole history every turn. Old screens are stale anyway.
        """
        keep = self.cfg.max_images_in_context
        if keep <= 0:
            # 0 = keep every screenshot and let prompt caching pay for them.
            # Pruning rewrites *old* messages, which invalidates the cached
            # prefix from that point and forces a full-price re-read of the
            # whole history every turn -- more expensive than the images it
            # saves, and it also blinds the model to what the page looked like
            # earlier in a multi-page form.
            #
            # But "keep everything" has no upper bound, and a long application
            # accumulates enough screenshots to blow the API's request-size
            # limit outright (413 request_too_large, which kills the run at
            # whatever turn it lands on). So keep everything until the payload
            # approaches that ceiling, then drop the oldest images -- paying the
            # cache invalidation only when the alternative is a failed run.
            self._prune_images_by_size(messages)
            return
        seen = 0
        for msg in reversed(messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for i, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "image":
                    seen += 1
                    if seen > keep:
                        content[i] = {"type": "text",
                                      "text": "[older screenshot pruned]"}

    def _custom_tools(self) -> list:
        """There is no submit tool in any configuration: a tool that is not in
        the list cannot be called however the model is prompted."""
        return list(CUSTOM_TOOLS)

    def _autofill_note(self) -> str:
        """What the deterministic extension pass already did, if anything.

        Waiting a few seconds here is worth it: the report turns a blind
        screenshot-by-screenshot sweep into "these six fields are left", which
        is most of the speed and cost win.
        """
        bridge = getattr(self, "bridge", None)
        if bridge is None:
            return ""
        report = bridge.wait_for_report(self.cfg.autofill_wait_secs)
        if not report:
            return ("No autofill report arrived (the AJAP Chrome extension may "
                    "not be installed). Fill the whole form yourself.\n\n")
        from . import fieldmap
        return fieldmap.summarize(report) + "\n\n"

    def _prune_images_by_size(self, messages: list):
        """Drop the oldest screenshots once they approach the request limit."""
        blocks = [(msg, i, block)
                  for msg in messages
                  if isinstance(msg.get("content"), list)
                  for i, block in enumerate(msg["content"])
                  if isinstance(block, dict) and block.get("type") == "image"]
        total = sum(len((b.get("source") or {}).get("data") or "")
                    for _, _, b in blocks)
        if total <= MAX_IMAGE_PAYLOAD_CHARS:
            return
        # Oldest first, until we are back under the ceiling.
        for msg, index, block in blocks:
            if total <= MAX_IMAGE_PAYLOAD_CHARS:
                break
            size = len((block.get("source") or {}).get("data") or "")
            msg["content"][index] = {
                "type": "text",
                "text": "[older screenshot dropped to stay under the request "
                        "size limit]"}
            total -= size
        log.info("pruned screenshots to ~%d chars to avoid a 413", total)

    def _should_stop(self) -> bool:
        return bool(self.control and self.control.stopped.is_set())

    def _should_skip(self) -> bool:
        return bool(self.control and getattr(self.control, "skip", None)
                    and self.control.skip.is_set())

    def _human_has_the_mouse(self) -> bool:
        human = getattr(self.control, "human", None) if self.control else None
        return bool(human and human.is_set())

    def _wait_if_paused(self):
        """Block while paused, and while the operator is driving the mouse."""
        if not self.control:
            return
        announced = False
        while ((self.control.paused.is_set() or self._human_has_the_mouse())
               and not self.control.stopped.is_set()
               and not self._should_skip()):
            if self._human_has_the_mouse() and not announced:
                self.on_event({"type": "yielded"})
                announced = True
            time.sleep(0.2)
        if announced:
            self.on_event({"type": "resumed_after_takeover"})

    @staticmethod
    def _console_ask(question: str, context: str = "") -> str:
        prompt = f"\n[AJAP needs input] {question}\n"
        if context:
            prompt += f"  ({context})\n"
        return input(prompt + "> ").strip()


# ------------------------------------------------------------------ utilities

def _render_form(result: dict) -> str:
    """Compact text view of the form — the cheap alternative to a screenshot."""
    fields = result.get("fields") or []
    errors = result.get("errors") or []
    lines = []
    if errors:
        lines.append("VALIDATION ERRORS ON SCREEN:")
        lines += [f"  - {e}" for e in errors]
        lines.append("")
    lines.append(f"{len(fields)} field(s):")
    for f in fields:
        star = "*" if f.get("required") else " "
        value = f.get("value")
        shown = f" = {value!r}" if value else " = (empty)"
        line = f"  [{f.get('idx')}]{star} {f.get('label') or '(no label)'} " \
               f"<{f.get('type')}>{shown}"
        options = f.get("options") or []
        if options:
            listed = " | ".join(str(o) for o in options[:25])
            line += f"\n        options: {listed}"
            if len(options) > 25:
                line += f" ... (+{len(options) - 25} more)"
        lines.append(line)
    return "\n".join(lines)


def _render_school_priority(profile: dict) -> str:
    """Ordered list of exact dropdown options to prefer for the school field.

    Comes from the `school_options_priority` profile field (comma-separated) so
    it's editable in the Profile tab. Falls back to the plain school name, which
    is still better than "whatever matched first".
    """
    raw = (profile.get("school_options_priority") or "").strip()
    options = [o.strip() for o in raw.split(",") if o.strip()]
    if not options:
        school = (profile.get("school") or "").strip()
        options = [school] if school else []
    if not options:
        return "  (none set — use the plain university name, no campus suffix)"
    return "\n".join(f"  {i}. {opt}" for i, opt in enumerate(options, 1))


DEFAULT_LOCATION_PREFERENCE = (
    "The applicant's own country first, then remote. Where several locations "
    "can be selected, include every location the profile lists as acceptable; "
    "if the profile names none, pick the one closest to the applicant's "
    "address.")


DEFAULT_COMPENSATION = (
    "No figure set in the profile: answer \"Negotiable\" (or \"Open\") when "
    "the field accepts text; when it needs a number, leave it for the "
    "applicant to fill in during review.")


def _render_block(profile: dict, key: str, default: str) -> str:
    """Indented profile free-text block, or a default, for the system prompt."""
    raw = (profile.get(key) or "").strip()
    return "  " + (raw or default)


def _render_location_preference(profile: dict) -> str:
    """Operator's location ranking, from the `location_preference` profile field."""
    raw = (profile.get("location_preference") or "").strip()
    return "  " + (raw or DEFAULT_LOCATION_PREFERENCE)


def _render_profile(profile: dict) -> str:
    if not profile:
        return "  (no profile set)"
    return "\n".join(f"  {k}: {v}" for k, v in sorted(profile.items()))


def _render_docs(docs: list) -> str:
    if not docs:
        return "  (no documents uploaded)"
    return "\n".join(f"  {d['kind']}: {d['label']} -> {d['path']}" for d in docs)


def _text_result(tid: str, text: str, is_error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": tid,
             "content": [{"type": "text", "text": text}]}
    if is_error:
        block["is_error"] = True
    return block


def _domain(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url).netloc


# -------------------------------------------------- OpenAI Responses adapter
#
# The narrow seam between AJAP's internal message representation and the OpenAI
# Responses API. Internal side: the content-block shape the loop has always used
# (text / tool_use / tool_result / image). OpenAI side: a flat list of typed
# `input` / `output` items. Because this is the only place that knows the wire
# shape, the rest of the agent did not change when the provider did.


def _build_tools(sent_dims, function_tools) -> list:
    """The Responses `tools` array: the computer_use tool + our function tools.

    CUSTOM_TOOLS / PAGE_TOOLS are declared with an `input_schema` (the shape the
    old provider used); the Responses API wants a flat function tool whose schema
    is under `parameters`, so translate on the way out.
    """
    width, height = sent_dims
    tools = [{
        "type": COMPUTER_TOOL_TYPE,
        "display_width": width,
        "display_height": height,
        "environment": COMPUTER_ENVIRONMENT,
    }]
    for t in function_tools:
        tools.append({
            "type": "function",
            "name": t["name"],
            "description": t.get("description", ""),
            "parameters": t.get("input_schema") or {
                "type": "object", "properties": {}},
        })
    return tools


def _map_action(action: dict) -> dict:
    """One OpenAI computer action -> the internal executor action dict.

    The executor still speaks the {action, coordinate, text, ...} vocabulary it
    always did, so this is the one place that knows OpenAI's action names.
    """
    kind = action.get("type", "")
    xy = [action.get("x", 0), action.get("y", 0)]
    if kind == "click":
        button = action.get("button", "left")
        name = {"right": "right_click", "wheel": "middle_click",
                "middle": "middle_click"}.get(button, "left_click")
        return {"action": name, "coordinate": xy}
    if kind == "double_click":
        return {"action": "double_click", "coordinate": xy}
    if kind == "move":
        return {"action": "mouse_move", "coordinate": xy}
    if kind == "type":
        return {"action": "type", "text": action.get("text", "")}
    if kind == "keypress":
        keys = action.get("keys") or []
        return {"action": "key", "text": "+".join(str(k).lower() for k in keys)}
    if kind == "scroll":
        dx = action.get("scroll_x", 0) or 0
        dy = action.get("scroll_y", 0) or 0
        if abs(dy) >= abs(dx):
            direction = "down" if dy > 0 else "up"
            amount = max(1, round(abs(dy) / 100))
        else:
            direction = "right" if dx > 0 else "left"
            amount = max(1, round(abs(dx) / 100))
        return {"action": "scroll", "coordinate": xy,
                "scroll_direction": direction, "scroll_amount": amount}
    if kind == "drag":
        # The executor drags from the current pointer to one endpoint; take the
        # path's last point. (A multi-point path is approximated by its end.)
        path = action.get("path") or [{}]
        last = path[-1] if path else {}
        return {"action": "left_click_drag",
                "coordinate": [last.get("x", 0), last.get("y", 0)]}
    if kind == "wait":
        return {"action": "wait"}
    # screenshot, and anything unrecognised, just re-grabs the screen.
    return {"action": "screenshot"}


def _message_item(role: str, text: str) -> dict:
    field = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role,
            "content": [{"type": field, "text": text}]}


def _tool_output_item(tid: str, block: dict, kind: str) -> dict:
    """A tool_result block -> the matching Responses output item."""
    parts = block.get("content") or []
    if kind == "computer":
        image = next((p for p in parts if isinstance(p, dict)
                      and p.get("type") == "image"), None)
        data = ((image or {}).get("source") or {}).get("data") or BLANK_PNG
        out = {"type": "computer_call_output", "call_id": tid,
               "output": {"type": "computer_screenshot",
                          "image_url": f"data:image/png;base64,{data}"}}
        checks = block.get("_safety_checks")
        if checks:
            out["acknowledged_safety_checks"] = checks
        return out
    text = " ".join(p.get("text", "") for p in parts
                    if isinstance(p, dict) and p.get("type") == "text")
    return {"type": "function_call_output", "call_id": tid, "output": text or "ok"}


def _to_input(messages: list) -> list:
    """Internal messages -> Responses API `input` items.

    Assistant items are echoed back verbatim from the `_openai` we stashed, so
    reasoning / message / call items round-trip exactly as the API requires.
    We track which call ids were computer vs function calls (and any pending
    safety checks) so each tool_result is answered with the right output item.
    """
    items = []
    call_kind = {}      # id -> "computer" | "function"
    safety = {}         # id -> pending safety checks to acknowledge
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, list):
            if content:
                items.append(_message_item(role or "user", str(content)))
            continue
        if role == "assistant":
            for block in content:
                raw = block.get("_openai")
                if raw is not None:
                    items.append(raw)                    # verbatim round-trip
                    if block.get("type") == "tool_use":
                        cid = block.get("id")
                        if block.get("name") == "computer":
                            call_kind[cid] = "computer"
                            checks = (raw or {}).get("pending_safety_checks")
                            if checks:
                                safety[cid] = checks
                        else:
                            call_kind[cid] = "function"
                elif block.get("type") == "text" and block.get("text"):
                    items.append(_message_item("assistant", block["text"]))
            continue
        # a user / tool-result turn
        for block in content:
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                items.append(_message_item("user", block["text"]))
            elif btype == "tool_result":
                tid = block.get("tool_use_id")
                kind = call_kind.get(tid, "function")
                enriched = dict(block)
                if tid in safety:
                    enriched["_safety_checks"] = safety[tid]
                items.append(_tool_output_item(tid, enriched, kind))
                # A computer_call_output carries only a screenshot, so surface
                # any error/skip note (e.g. a blocked keystroke) as its own
                # user message rather than losing it.
                if kind == "computer":
                    note = " ".join(
                        p.get("text", "") for p in (block.get("content") or [])
                        if isinstance(p, dict) and p.get("type") == "text")
                    if note:
                        items.append(_message_item("user", note))
    return items


def _item_to_dict(item) -> dict:
    if isinstance(item, dict):
        return item
    for attr in ("model_dump", "dict", "to_dict"):
        dump = getattr(item, attr, None)
        if callable(dump):
            try:
                return dump()
            except TypeError:
                continue
    return {"type": getattr(item, "type", "unknown")}


def _from_response(resp) -> dict:
    """A Responses API response (or a plain dict from a fake) -> internal
    {content: [...], usage: {...}}.

    Every output item is stored verbatim on its internal block under `_openai`
    so it can be echoed back next turn; the parsed fields (text / name / input /
    id) are what the loop reads.
    """
    if isinstance(resp, dict):
        return resp
    content = []
    out = {"content": content}
    usage = getattr(resp, "usage", None)
    if usage is not None:
        details = getattr(usage, "input_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) or 0 if details else 0
        total_in = getattr(usage, "input_tokens", 0) or 0
        out["usage"] = {
            # Split so pricing bills the cached slice at the discounted rate.
            "input": max(total_in - cached, 0),
            "output": getattr(usage, "output_tokens", 0) or 0,
            "cache_read": cached,
            "cache_write": 0,   # OpenAI's automatic caching has no write charge
        }
    for item in (getattr(resp, "output", None) or []):
        raw = _item_to_dict(item)
        itype = raw.get("type")
        if itype == "message":
            text = "".join(
                c.get("text", "") for c in (raw.get("content") or [])
                if isinstance(c, dict) and c.get("type") in ("output_text", "text"))
            content.append({"type": "text", "text": text, "_openai": raw})
        elif itype == "computer_call":
            content.append({"type": "tool_use", "id": raw.get("call_id"),
                            "name": "computer",
                            "input": _map_action(raw.get("action") or {}),
                            "_openai": raw})
        elif itype == "function_call":
            try:
                args = json.loads(raw.get("arguments") or "{}")
            except ValueError:
                args = {}
            content.append({"type": "tool_use", "id": raw.get("call_id"),
                            "name": raw.get("name", ""), "input": args,
                            "_openai": raw})
        else:
            # reasoning and any other item: surface no text, but keep it so it
            # round-trips back to the API unchanged next turn.
            content.append({"type": itype or "unknown", "_openai": raw})
    return out
