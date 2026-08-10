"""App configuration and paths for AJAP."""
from __future__ import annotations


import dataclasses
import json
import os
from dataclasses import dataclass, field

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("AJAP_DATA_DIR", os.path.join(PROJECT_ROOT, "data"))
DOCS_DIR = os.path.join(DATA_DIR, "docs")
DB_PATH = os.path.join(DATA_DIR, "ajap.db")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
# Person 1's asset folder and the extension every browser copy is synced from.
# AJAP_ASSET_DIR is read per call (see asset_dir_for), not here, so a test run
# can redirect it after import.
ASSET_DIR = os.path.join(PROJECT_ROOT, "asset")
EXTENSION_DIR = os.path.join(PROJECT_ROOT, "extension")

ENV_PATH = os.path.join(PROJECT_ROOT, ".env")


def load_env(path: str = ENV_PATH) -> None:
    """Load KEY=VALUE lines from a .env file into os.environ.

    A real environment variable always wins (we never overwrite one that's
    already set), so you can keep ANTHROPIC_API_KEY in ~/.zshrc *or* drop it in
    a .env file here — whichever is present is used. Called at app startup.
    """
    if not os.path.exists(path):
        return
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):]
                if "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                # An empty "KEY=" line (as in .env.example) means unset.
                if key and value and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


SIMPLIFY_LISTINGS_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships"
    "/dev/.github/scripts/listings.json"
)
ZSHAH_CSV_URL = (
    "https://raw.githubusercontent.com/zshah101/"
    "Automated-List-Of-Summer-2027-and-Fall-2026-Tech-Internships"
    "/main/data/internships.csv"
)

LEGACY_BRIDGE_PORT = 8765


@dataclass
class AppConfig:
    # Which engine fills the form.
    #
    # "autofill"    -> the default. The Chrome extension fills every field it
    #                  can prove from your profile, and Claude (`claude -p` on
    #                  your Claude plan, see `answers_engine` below) answers
    #                  the leftovers. No API key and nothing billed per call.
    #                  Needs neither Accessibility nor Screen Recording, and
    #                  never submits: it fills, then hands the page to you.
    # "api"         -> OpenAI GPT-6 Astra computer use, via the Responses API
    #                  (OPENAI_API_KEY), billed to OpenAI credits.
    # "codex"       -> GPT through the Codex CLI signed in with ChatGPT
    #                  (`codex login`), billed to the ChatGPT plan instead of
    #                  API credits. Drives the screen through AJAP's MCP tools
    #                  (ajap/codexcli.py); same never-submit rules as "api".
    #
    # The `api` engine is opt-in. It exists for the vision-driven work the
    # extension genuinely cannot do — reading an unlabelled canvas form, driving the
    # mouse — and it is the only one that costs money.
    engine: str = "autofill"
    # The rest of this block is consulted only by "api".
    # GPT-6 Astra is OpenAI's state-of-the-art computer-use model. Form filling
    # is mechanical vision+click, so low reasoning effort suits it — and effort
    # drives cost twice over, because lower effort also means fewer,
    # more-consolidated tool calls, and input cost grows with the turn count
    # (every turn re-sends the history). Astra bills $10/$50 per MTok.
    model: str = "gpt-6-astra"
    effort: str = "low"  # low | medium | high | xhigh | max (-> OpenAI reasoning)
    max_turns_per_application: int = 120
    # 0 = keep every screenshot and rely on prompt caching (cheaper than pruning,
    # which rewrites history and invalidates the cache). >0 prunes to that many.
    max_images_in_context: int = 0
    # Bound on one Begin->Stop session, so a bad night can't drain the account.
    max_applications_per_run: int = 25
    # The "codex" engine. Blank model = the Codex CLI's default for your
    # ChatGPT plan. `effort` above maps to Codex's model_reasoning_effort.
    codex_model: str = ""
    # How screenshots reach the model: "image" returns them inline from the
    # MCP tool; "file" saves a PNG for Codex's own view_image tool to open.
    codex_screenshots: str = "image"
    codex_path: str = ""       # blank = find `codex` on PATH / Homebrew

    # The `api` engine: instead of stopping to ask you mid-form, defer questions
    # it can't answer and blockers (CAPTCHA/login), fill the rest, leave the
    # tab open and park the job for Review. False = ask on the Home screen.
    defer_questions: bool = True

    # Deterministic autofill via the Chrome extension. The agent waits this
    # long for the extension's report before falling back to filling by sight.
    enable_autofill_bridge: bool = True
    # The bridge writes this port to extension/bridge_port.json, where the
    # extension reads it, so changing it here is enough. 8765 is a popular dev
    # port and collided with other local tools, hence the unusual default.
    autofill_port: int = 38765
    # Let a dropdown fall back to the closest option when nothing matches
    # exactly. `autofill` only — that engine never submits and flags every
    # approximate pick for review, which is what makes relaxing the rule safe.
    # Set False to keep the strict exact-match behavior everywhere.
    autofill_closest_match: bool = True
    # Which standalone checkboxes to tick automatically:
    #   "all"     every one, whatever it says (operator's choice — this will
    #             tick claims about you, such as veteran status or work
    #             authorisation, whether or not they are true)
    #   "consent" acknowledgements only: terms, privacy policy, "I certify the
    #             information is accurate" — never marketing, never a claim
    #   "off"     none
    # Pick-many groups are excluded in every mode. Whatever is ticked is listed
    # in review, and nothing is submitted without you.
    checkbox_mode: str = "consent"
    # Second pass over whatever the deterministic rules could not answer:
    # Claude through `claude -p`, billed to your Claude plan (the resume,
    # profile and question go to Anthropic under your account). An answer is
    # only applied if it is grounded in the resume/profile and, for a dropdown,
    # is genuinely one of the options; everything it answers is flagged for
    # review. There is no fallback: if Claude is missing, logged out or fails,
    # the question is left for you. (The key keeps its old name so existing
    # config.json files still load.)
    use_local_ai: bool = True
    # Who writes those answers. "claude_code" is the only engine; older
    # values ("qwen", "gemma") load as it.
    answers_engine: str = "claude_code"
    answers_model: str = "sonnet"        # `claude --model` alias or full name
    answers_timeout_secs: int = 60
    # The resume as LaTeX. Preferred over the PDF because the source keeps the
    # structure — headings, dates, bullet grouping — that a text dump flattens.
    resume_source_path: str = ""
    # Chime when a form is filled and waiting on you. macOS names from
    # /System/Library/Sounds (Glass, Ping, Submarine, Hero, ...).
    notify_on_ready: bool = True
    notify_sound: str = "Glass"
    # Watch mode: bring each tab to the front so you can see it being filled.
    # Off means tabs load in the background and the queue runs without you —
    # only safe for `autofill`, which fills through the DOM; the screen-driving
    # engines act on whatever is actually in front.
    # On by default: with no mouse control, watching the page fill is the only
    # way to see what the app is doing while it does it.
    watch_mode: bool = True
    # Master interlock. With this on, the extension blocks every form
    # submission that is not downstream of a real human interaction — except
    # the one explicit `submit` command AJAP sends after an application is
    # approved (manual mode) or judged fully confident (auto mode). Nothing on
    # the page, and no model, can submit on its own.
    never_submit: bool = True
    # Walk the application: press Apply, fill, press Next, repeat, and stop the
    # moment a Submit control appears. Never presses Submit — see ajap/flow.py.
    walk_pages: bool = True
    max_pages_per_application: int = 8
    # Where no rule finds the way to the form (a careers page, a dialog, an
    # odd button), Claude reads the page and picks the next control or link
    # (ajap/navigator.py): at most this many times per application. Never a
    # submit-like control; see flow.is_safe_nav_click.
    use_navigator: bool = True
    navigator_max_steps: int = 6
    navigator_model: str = "sonnet"
    navigator_timeout_secs: float = 90.0
    # When the rules and the navigator both have no step, the pilot looks:
    # a screenshot with every control numbered, and Claude picks one step
    # (ajap/pilot.py) — click, search, open a link, scroll, back, or stop
    # with a reason (closed, CAPTCHA, the form is here). Same gates: never a
    # submit, typing only into a search box. Without a screenshot (a window
    # Chrome won't capture) it decides from the numbered list alone.
    use_pilot: bool = True
    pilot_max_steps: int = 10
    pilot_model: str = "sonnet"
    pilot_timeout_secs: float = 120.0
    pilot_screenshots: bool = True
    # A screenshot per walk step in the job's trail (review_packets/<job>/
    # trail/), so a stuck job's packet shows where it stopped.
    trail_screenshots: bool = True
    # A board posting (LinkedIn, Indeed, ...) with no known ATS link is still
    # queued: the walk opens it in your browser (signed in) and follows its
    # Apply to the employer's site. Off: listed as "apply manually" instead.
    walk_board_postings: bool = True
    # Poll a company's Greenhouse / Lever / Ashby board under the tokens its
    # name suggests (at most once a week) to resolve its board postings.
    guess_ats_boards: bool = True
    # Look an unresolved board posting up on the web (Claude with web search)
    # for its application link, at most this many per discovery cycle.
    web_resolve_per_cycle: int = 15
    # Give each job its own browser window, so a held application (waiting for
    # your approval) is easy to find and is closed once it is submitted.
    window_per_job: bool = True
    # Which browser to open. Chromium loads AJAP's extension by itself on its
    # own profile; branded Google Chrome ignores --load-extension, so there the
    # extension must be loaded by hand once (chrome://extensions).
    browser_app: str = "Chromium"
    # Branded Chrome only: which of its profiles opens this person's jobs, by
    # folder name ("Default", "Profile 1", ...; see Chrome's Local State).
    # Blank = whichever profile Chrome last used.
    chrome_profile: str = ""
    # How long the `autofill` engine waits for the extension's report before
    # parking the job. Covers the tab loading, claiming the job and running its
    # pass; the only cost of waiting is wall-clock.
    autofill_wait_secs: float = 12.0
    # How long one fill of a page may take. A tab behind your windows fills
    # slowly (Chrome throttles it), and a fill cut off here was recorded as
    # nothing at all: a packet with only a cover letter.
    autofill_command_secs: float = 240.0
    # After a click: how long to wait for the next page to differ, and for a
    # page on another site (an ATS the Apply redirected to) to answer.
    page_change_secs: float = 20.0
    page_arrive_secs: float = 45.0
    # How long the posting gets to answer at all. It opens in a window nobody
    # is looking at (often a Mac with its lid shut), where pages load slowly,
    # and a page that drew nothing while hidden is loaded once more.
    first_page_secs: float = 40.0
    page_tool_timeout_secs: float = 30.0

    # Desktop apps the agent may bring to the front (account verification needs
    # the operator's mail client). Deliberately a short allowlist.
    allowed_apps: list = field(default_factory=lambda: ["Mail", "Google Chrome"])

    # ---- Submitting ----
    # "manual": every filled application waits for your approval — in the app,
    #           or on the emailed review page — before AJAP presses Submit.
    # "auto":   AJAP submits by itself, but only an application it is fully
    #           confident in (every required field filled from your profile or
    #           remembered answers, nothing model-written left unreviewed, no
    #           CAPTCHA/login blocker). Anything less falls back to manual.
    submit_mode: str = "manual"
    # Each person's first this-many applications always wait for their
    # explicit approval, even with submit_mode "auto" (counted per person:
    # applications they approved that were then submitted). 0 = no warm-up.
    approval_warmup_count: int = 5
    # ... and so do the first this-many on each kind of portal-style site
    # (Workday, iCIMS, Taleo, SuccessFactors, Oracle...: ajap/ats.py), counted
    # per kind: these are the sites where a new kind of mistake is likeliest.
    # 0 = off.
    portal_warmup_count: int = 5
    # Batch review (runs hosted by Donna, donna/ajap_host.py): after this
    # many applications are processed, no new one starts until the person
    # has gone through the ones that wait on them (Donna texts the numbered
    # list); confident ones still go per submit_mode. 0 = no batches.
    review_batch_size: int = 15
    # Text each person a PDF "review packet" (every field filled, the cover
    # letter, what needs them) whenever an application waits on them
    # (packet.py). The file is always written for the review page's download.
    review_packet: bool = True
    # Keep the filled tab open while it waits for approval, because many
    # application forms cannot be saved and resumed later.
    hold_tab_for_review: bool = True
    # How many filled applications may wait for approval with their tab open.
    # At the limit: "close_oldest" closes the oldest held tab (it is reopened
    # and refilled from its recap when approved); "pause" stops starting new
    # applications until you review some.
    max_held_tabs: int = 15
    held_tab_policy: str = "close_oldest"
    # Keep the Mac awake (caffeinate) while applications are running or tabs
    # are held for approval, so approvals from your phone can still submit.
    keep_awake: bool = True
    # Pace: at most this many applications started per hour / per day
    # (0 = no limit).
    max_per_hour: int = 10
    max_per_day: int = 40

    # ---- Accounts ----
    # Create an account / sign in on application portals that require one,
    # using the credential store (one email, a generated password per site).
    # CAPTCHAs and emailed verification codes are handed to you.
    auto_accounts: bool = True
    account_email: str = ""  # blank = the email in your profile
    # How long the walk waits for a file upload in progress to finish before
    # it looks for the page's Next / Submit.
    upload_wait_secs: int = 20
    # How long a sign-in / sign-up gets to show its result (a new page, an
    # error, "check your email") before AJAP decides it did not go through.
    auth_result_secs: int = 20
    # Read the account email's inbox (IMAP, read-only) for the verification
    # code a site just sent (ajap/inbox.py), and type it into the held tab.
    # Off until set up; then that step no longer waits for you. Links in
    # emails are never opened. imap_user blank = account_email (else
    # smtp_user); imap_password
    # blank = smtp_password (a Gmail app password works for both); imap_host
    # blank = worked out from the address (imap.gmail.com for Gmail).
    inbox_enabled: bool = False
    imap_host: str = ""
    imap_user: str = ""
    imap_password: str = ""
    # How long to wait for such an email before handing the step to you.
    inbox_wait_secs: int = 90

    # ---- Cover letters ----
    # "claude_code" Claude through `claude -p` (your Claude Pro/Max plan;
    #               default; no fallback — a failure leaves no letter and a
    #               review note saying so)
    # "claude_api"  Claude through the Anthropic API (ANTHROPIC_API_KEY, billed)
    # "off"         never write one; leave cover-letter fields for you
    # Older values ("gemma", "qwen") load as "claude_code".
    cover_letter_engine: str = "claude_code"
    cover_letter_model: str = "claude-sonnet-5"  # used by the Claude options

    # ---- Review page + email ----
    # A login-protected page served from this Mac showing each application's
    # recap (cover letter, every answer) with Edit / Request changes / Approve.
    # Bound to 127.0.0.1 and, when present, this Mac's Tailscale address —
    # never to the public internet.
    review_enabled: bool = True
    review_port: int = 38766
    # The link put in emails, e.g. http://my-mac.tail1234.ts.net:38766 .
    # Blank = worked out from the Tailscale address, else localhost.
    review_base_url: str = ""
    review_password_hash: str = ""  # set from the app; never stored in plain text
    email_enabled: bool = False
    # "per_application": one email as each application is ready for review.
    # "when_waiting": one email listing everything that needs you, sent when
    #                 AJAP has to wait (pace limit, held-tab limit, empty queue)
    #                 or has revised an application. Sign-in codes are always
    #                 emailed at once, since they expire.
    email_mode: str = "per_application"
    # The full question-and-answer recap and cover letter of a submitted
    # application are kept this many days, then deleted; the Applied entry
    # (company, role, link, date, outcome) is kept.
    recap_retention_days: int = 7
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""       # your Gmail address
    smtp_password: str = ""   # a Gmail *app password*, not your real password
    notify_email: str = ""    # where recaps go; blank = smtp_user

    # ---- How AJAP reaches you ----
    # "imessage" (default): a message through Messages on this Mac, to
    #            `imessage_contact` looked up in Contacts (falling back to
    #            `imessage_handle`). Same content and timing as the emails,
    #            following email_mode above.
    # "email":   the SMTP email above (needs email_enabled).
    # "off":     neither; review in the app only.
    notify_channel: str = "imessage"
    # A name in the Contacts app. Blank = this person's default (their
    # "contact" in Donna's data/donna/people.json).
    imessage_contact: str = ""
    # A phone number or Apple ID email, used when the contact lookup fails.
    imessage_handle: str = ""
    # Two-way Messages (replies.py): questions AJAP could not answer are
    # texted with a suggested answer, and your replies in Messages are read
    # back (from ~/Library/Messages/chat.db — needs Full Disk Access) and
    # used: answers, "use it", sign-in codes, approvals.
    imessage_replies: bool = True
    # Put review-page links in texts. Off by default: the page is served from
    # this Mac (127.0.0.1 unless Tailscale is set up), so a link is useless on
    # a phone. Texts stay short (what's needed + the reply code) and the
    # detail goes as an attached PDF (the review packet, packet.py). Emails
    # always carry their links; the review page itself works either way.
    text_review_links: bool = False
    # How often replies are looked for while AJAP is open (seconds).
    imessage_poll_secs: float = 10.0
    # The Messages assistant (assistant.py): other messages in the chat are
    # answered from this person's AJAP data ("what did I apply to today?").
    # "all" every message | "addressed" only ones starting "ajap …" (or
    # clearly about the job search) | "off". Blank = "all": this Mac's
    # Messages is its own Apple ID, so each person's chat is a 1:1 chat with
    # the assistant.
    imessage_assistant: str = ""

    page_load_secs: int = 5  # initial wait after opening a URL before acting

    # Polling
    # Discovery on a timer. Off means the queue only changes when you press
    # Refresh — useful once you have a queue you want to work through as-is,
    # rather than one that grows underneath you.
    auto_poll: bool = True
    # Five hours. The two repo sources rebuild on their own schedule and the
    # ATS boards are polled out of politeness, not urgency — a queue that
    # grows four or five times a day is a list you can work through, where
    # one that grows hourly is a list that moves under you. "Refresh now"
    # on the Queue tab covers the case where you want it sooner.
    poll_interval_secs: int = 18000
    enable_simplify: bool = True
    enable_zshah: bool = True
    enable_ats_direct: bool = True  # local re-implementation of the automated-list engine
    ats_board_cap: int = 250  # max boards polled per cycle (politeness cap)
    ats_workers: int = 12
    # JobFinder (the C++ LinkedIn/Handshake/Indeed collector in JobFinder/).
    # Its board links are resolved to a fillable Greenhouse/Lever/Ashby posting
    # where one exists; the rest are listed as "apply manually".
    enable_jobfinder: bool = True
    jobfinder_db_path: str = os.environ.get(
        "AJAP_JOBFINDER_DB", os.path.join(PROJECT_ROOT, "JobFinder", "jobs.db"))
    # Any GitHub repo that lists jobs (a README table, listings.json or a CSV),
    # e.g. "https://github.com/SimplifyJobs/New-Grad-Positions".
    github_repos: list = field(default_factory=list)

    # Queue order: "newest" (most recently posted first), "found" (order
    # discovered) or "job_type" (new grad, then internships, then co-ops; each
    # newest first). Your manual priorities always come first.
    queue_order: str = "newest"
    # Work every US posting before any outside the US.
    us_first: bool = True
    # Skip Workday portals. Still on by default: the walk now creates the
    # account, signs in and fills Workday's pages, but turn this off only
    # once you have watched a few go through (they wait for approval).
    skip_workday: bool = True

    # Filters
    # What kinds of role to look for: "internship", "new_grad", "coop".
    job_types: list = field(
        default_factory=lambda: ["internship", "new_grad", "coop"])
    terms: list = field(
        default_factory=lambda: ["Summer 2027", "Fall 2026", "Spring 2027"])
    # Plain-language description of roles you want; the agent uses this to judge
    # borderline titles on the actual application page and skip non-technical
    # ones (marketing, design, finance, …) that slipped past the keyword filter.
    wanted_roles: str = ("software engineering, robotics, research, machine "
                         "learning / AI, data, hardware / embedded, and similar "
                         "technical or engineering fields")
    undergrad_only: bool = True
    include_keywords: list = field(default_factory=list)  # empty = all intern roles
    exclude_keywords: list = field(
        default_factory=lambda: ["PhD", "Master's", "MBA", "Graduate Student"]
    )
    # Role categories to skip entirely — you want software/robotics/research and
    # similar technical roles, not IT/QA or non-technical business/admin roles.
    # Matched on whole words so "IT" won't hit "digital" and "Sales" won't hit
    # "Salesforce"; all-caps short entries (IT, QA, HR) are matched
    # case-sensitively. Borderline roles (Product, Operations, Growth, Business
    # Development) are intentionally left OUT so they stay queued for judgment.
    # Editable on the Find jobs screen.
    exclude_roles: list = field(default_factory=lambda: [
        # IT / QA and close cousins
        "IT", "Information Technology", "Help Desk", "Helpdesk", "Service Desk",
        "Desktop Support", "IT Support", "Technical Support", "Support Engineer",
        "QA", "Quality Assurance", "QA Engineer", "QA Analyst", "SDET",
        "Test Engineer", "Tester", "Engineer in Test",
        # clearly non-technical business / admin / ops-support roles
        "Marketing", "Marketer", "Sales", "HR", "Human Resources", "Recruiting",
        "Recruiter", "Talent Acquisition", "Payroll", "Accounting", "Accountant",
        "Bookkeeper", "Clerk", "Administrative", "Receptionist",
        "Customer Service", "Customer Success", "Customer Experience",
        "Social Media", "Public Relations", "Legal", "Paralegal",
    ])
    exclude_companies: list = field(default_factory=list)
    skip_citizens_only: bool = False
    skip_no_sponsorship: bool = False

    # ---- Runtime only: which person this config is for ----
    # Filled in by people.Person.config() on a per-person copy of the shared
    # config; never written to config.json and ignored when read from it (see
    # RUNTIME_FIELDS). Blank means "the single-person defaults": read paths
    # through the *_for(cfg) helpers below rather than these fields directly.
    person_id: str = ""
    person_name: str = ""
    data_dir: str = ""
    asset_dir: str = ""
    browser_profile_dir: str = ""
    extension_dir: str = ""

    def __post_init__(self):
        # The local-model engines are gone; a config that still names one
        # runs with Claude Code rather than failing or writing nothing.
        self.answers_engine = normalize_answers_engine(self.answers_engine)
        self.cover_letter_engine = normalize_cover_letter_engine(
            self.cover_letter_engine)

    # `path=None` rather than `path=CONFIG_PATH`: a module-level default is
    # bound once, at import, so anything that points CONFIG_PATH somewhere else
    # afterwards — a test, a second data directory — is silently ignored and the
    # real config file is read and written instead.
    def save(self, path: str = None) -> None:
        """Write the shared settings to config.json.

        A per-person config (person_id set) while data/people.json exists is
        split instead: the fields that person owns go to their entry in
        people.json, everything else to config.json — so saving from any
        screen never writes one person's Gmail into the shared file.
        """
        if self.person_id:
            from . import people
            if people.save_config(self, path):
                return
        self.write(path)

    def write(self, path: str = None) -> None:
        """Write every saved field as-is (runtime fields excluded)."""
        path = path or CONFIG_PATH
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = {k: v for k, v in dataclasses.asdict(self).items()
                if k not in RUNTIME_FIELDS}
        with open(path, "w") as f:
            json.dump(data, f, indent=2)

    @classmethod
    def load(cls, path: str = None) -> "AppConfig":
        """The shared settings in config.json (runtime fields left blank).

        For the settings one person actually runs with, use
        people.effective_config(person_id), which applies that person's
        overrides and paths on top of this.
        """
        path = path or CONFIG_PATH
        if not os.path.exists(path):
            return cls()
        with open(path) as f:
            raw = json.load(f)
        known = {f.name for f in dataclasses.fields(cls)} - set(RUNTIME_FIELDS)
        cfg = cls(**{k: v for k, v in raw.items() if k in known})
        # 8765 was the old default and collides with common dev servers; a
        # saved copy of it is the old default, not a choice.
        if cfg.autofill_port == LEGACY_BRIDGE_PORT:
            cfg.autofill_port = cls.autofill_port
        return cfg


def normalize_answers_engine(value) -> str:
    """Claude Code is the only answers engine; "qwen"/"gemma" map to it."""
    return "claude_code"


def normalize_cover_letter_engine(value) -> str:
    """"claude_code", "claude_api" or "off" (blank). An old local-model value
    ("gemma", "qwen") or anything unknown is "claude_code"."""
    engine = str(value or "").strip().lower()
    if not engine:
        return "off"
    return engine if engine in ("claude_code", "claude_api", "off") \
        else "claude_code"


# Set per person at runtime; never saved, never loaded.
RUNTIME_FIELDS = ("person_id", "person_name", "data_dir", "asset_dir",
                  "browser_profile_dir", "extension_dir")


# ---------------------------------------------------------------- paths
#
# Every file that belongs to one person is found through these, from the
# (effective, per-person) config. A blank runtime field falls back to today's
# single-person location, read at call time so tests can redirect the globals.
# `cfg` may be None or any object; missing attributes count as blank.

def data_dir_for(cfg=None) -> str:
    return getattr(cfg, "data_dir", "") or DATA_DIR


def asset_dir_for(cfg=None) -> str:
    return (getattr(cfg, "asset_dir", "") or os.environ.get("AJAP_ASSET_DIR")
            or ASSET_DIR)


def db_path_for(cfg=None) -> str:
    base = getattr(cfg, "data_dir", "")
    return os.path.join(base, "ajap.db") if base else DB_PATH


def docs_dir_for(cfg=None) -> str:
    base = getattr(cfg, "data_dir", "")
    return os.path.join(base, "docs") if base else DOCS_DIR


def cover_letters_dir_for(cfg=None) -> str:
    return os.path.join(data_dir_for(cfg), "cover_letters")


def browser_profile_dir_for(cfg=None) -> str:
    return (getattr(cfg, "browser_profile_dir", "")
            or os.path.join(data_dir_for(cfg), "browser-profile"))


def extension_dir_for(cfg=None) -> str:
    return getattr(cfg, "extension_dir", "") or EXTENSION_DIR


def ledger_path_for(cfg=None) -> str:
    return os.path.join(asset_dir_for(cfg), "applied.json")


def profile_json_path_for(cfg=None) -> str:
    return os.path.join(asset_dir_for(cfg), "profile.json")


def ensure_dirs(cfg=None) -> None:
    os.makedirs(data_dir_for(cfg), exist_ok=True)
    os.makedirs(docs_dir_for(cfg), exist_ok=True)
