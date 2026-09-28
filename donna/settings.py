"""Donna's settings and paths. data/donna/config.json overrides the defaults.

    data/donna/
      config.json          these settings
      donna.lock           held by the one process that handles messages
      logs/                daemon logs (launchd)
      <person>/donna.db    conversation log (+FTS), summaries, approvals, state
      <person>/notes/      long-term memory, one markdown file per topic
      sim/                 closed-loop simulation transcripts and scores
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _owner_list() -> list:
    """[the owner] from people.json, [] before onboarding."""
    try:
        from . import persons
        return [persons.owner()]
    except Exception:
        return []


def data_root() -> str:
    """DONNA_DATA_DIR overrides (tests, the simulator)."""
    return os.environ.get("DONNA_DATA_DIR") or os.path.join(REPO, "data",
                                                            "donna")


def person_dir(person_id: str, root: str = None) -> str:
    return os.path.join(root or data_root(), person_id)


@dataclass
class Settings:
    chat_model: str = "claude-sonnet-5-5"     # one turn per incoming message
    chat_effort: str = "medium"
    task_model: str = "claude-opus-5-5"       # heavy work (tasks.py)
    reflect_model: str = "claude-sonnet-5-5"  # memory upkeep, style guide
    # Claude out (limit, spend cap, quota, auth) -> everything runs on GPT
    # through the Codex CLI with the same tools (engine.py, codex_engine.py);
    # a monitor probes Claude and switches back. Off = Claude only.
    codex_failover: bool = True
    engine_monitor_secs: float = 300.0        # how often the monitor looks
    codex_models: dict = field(default_factory=lambda: {
        "opus": "gpt-6-astra", "sonnet": "gpt-6-sol", "haiku": "gpt-6-luna",
        "fable": "gpt-6-astra", "mythos": "gpt-6-astra"})
    codex_chat_model: str = "gpt-6-sol"       # texts and calls: fast first
    codex_chat_effort: str = "low"
    codex_task_model: str = "gpt-6-astra"     # background tasks
    codex_task_effort: str = "high"
    # Names a person never wants mentioned, {person id: [regex, ...]}
    # (blocklist.py): every text, call reply and the briefing drop the
    # sentences that carry them. Empty = nothing is filtered.
    never_mention: dict = field(default_factory=dict)
    # Effort (low | medium | high | xhigh | max) per background model job
    # (llm.effort_for); a missing or unknown one runs at the model's default
    # (high on Sonnet 5.5, medium on Opus 5.5). Sorting and summing jobs
    # don't need deep thinking; raise effort before reaching for a bigger model.
    job_effort: dict = field(default_factory=lambda: {
        "triage": "low",          # proactive: which new emails matter
        "picks": "low",           # instagram: what in the feed is worth keeping
        "style": "low",           # style guide refresh
        "call_summary": "low",    # FaceTime call wrap-up
        "reflect": "medium",      # memory notes + conversation summary
        "anticipate": "medium",   # proactive prep pass (tools, many turns)
        "briefing": "high"})      # the morning briefing (Opus)
    # Claude budget (budget.py). The plan's weekly limit, measured in
    # API-list dollars of usage (budget_weekly_cap_usd: a starting guess for
    # a large plan; re-measured every time Claude reports "weekly limit"
    # while budget_auto_calibrate). budget_reserve_frac of it is never
    # planned for: it stays free for chat and the tasks the person asks for.
    # The rest is spread over the days left in the week (budget_daily_usd > 0
    # fixes the daily figure instead). Past the day's budget: the bulk text
    # jobs in budget_free_jobs go to free hosted models (freellm.py), tasks
    # Donna starts herself run on budget_downgrade_model, and pipelines that
    # ask `donna budget check` hold. budget_free_always: jobs that go free
    # even under budget. budget_private_jobs carry personal content and only
    # go to providers that don't train on or keep inputs.
    budget_enabled: bool = True
    budget_weekly_cap_usd: float = 3000.0
    budget_auto_calibrate: bool = True
    budget_reserve_frac: float = 0.20
    budget_daily_usd: float = 0.0
    # "hour": burn the whole cap evenly to the reset, each hour's slice =
    # what is left / hours left (pacing.py); budget_reserve_frac is then how
    # far ahead of the even line the week may get. "day": the rule above.
    budget_pace: str = "day"
    # Tasks whose Claude/Codex use follows the hourly pace (pacing.py): a
    # task whose title or folder name holds one of these words.
    budget_pace_tasks: list = field(default_factory=lambda: ["ajap"])
    # Used when no recent rate-limit event carries Claude's own reset time
    # (set it to your plan's weekly reset).
    budget_week_reset_day: str = "fri"
    budget_week_reset_hour: int = 22
    budget_downgrade_model: str = "claude-sonnet-5-5"
    # Stream-json logs of pipelines whose Claude runs leave no transcript
    # (`claude -p --no-session-persistence`); counted like transcripts.
    budget_extra_logs: list = field(default_factory=list)
    budget_free_jobs: list = field(default_factory=lambda: [
        "triage", "picks", "style", "call_summary", "reflect", "bulk"])
    budget_free_always: list = field(default_factory=list)
    budget_private_jobs: list = field(default_factory=lambda: [
        "triage", "style", "call_summary", "reflect"])
    # Free hosted providers, in the order tried; free_models pins a model id
    # per provider (default: the best match in the provider's live list).
    # free_private_providers: who may see private jobs ([] = the providers
    # freellm marks private: Cerebras and Groq).
    free_providers: list = field(default_factory=lambda: [
        "cerebras", "groq", "gemini", "openrouter"])
    free_private_providers: list = field(default_factory=list)
    free_models: dict = field(default_factory=dict)
    chat_max_turns: int = 24
    chat_timeout_secs: float = 240.0
    poll_secs: float = 4.0
    # Reflect after a conversation has been quiet this long, or once this
    # many messages have piled up unreflected.
    reflect_quiet_secs: float = 10 * 60
    reflect_every_msgs: int = 30
    # Style guide refined by Claude every this many of their messages.
    style_refine_every: int = 20
    recent_messages: int = 24
    # What goes in front of Donna's texts, per person (none: Donna texts from
    # her own Apple ID, so her bubbles are plainly hers).
    prefix: dict = field(default_factory=dict)
    reminders_every_secs: float = 60.0
    # Host AJAP (the job-application bot) headlessly in the daemon, and pick
    # up the runs people had going when it restarts (donna/ajap_host.py).
    ajap_host: bool = True
    ajap_autostart: bool = True
    # Quiet hours (quiet.py): no texts from start to end hour in quiet_tz;
    # what would go out is queued for the morning summary. Answering them
    # is fine for quiet_awake_secs after they text.
    # Background task news (supervise.py): "quiet" = progress, Donna's own
    # tasks' results and first failures go to her supervision inbox, and
    # the owner gets one combined status every 2 hours (8am-10pm); "silent" =
    # results of tasks they asked for too; "live" = text everything (old way).
    task_updates: str = "quiet"
    quiet_hours: bool = True
    quiet_start_hour: int = 0
    quiet_end_hour: int = 8
    quiet_tz: str = "America/New_York"      # set by `donna onboard`
    quiet_awake_secs: float = 30 * 60
    # Morning summary (morning.py) at this hour in quiet_tz, once a day; if
    # Donna was down then, still sent until daily_brief_latest_hour.
    daily_brief: bool = True
    daily_brief_hour: int = 8
    daily_brief_latest_hour: int = 12
    # FaceTime Audio calls (calls.py): answer the people in call_people
    # (default: the owner in people.json), decline everyone else. Voice:
    # Kokoro voice id; model "" = chat_model.
    facetime_calls: bool = True
    call_people: list = field(default_factory=_owner_list)
    call_decline_others: bool = True
    call_model: str = ""
    call_effort: str = "low"
    call_voice: str = "af_heart"
    call_voice_speed: float = 1.05
    call_listen_device: str = "BlackHole 2ch"    # FaceTime's speaker
    call_speak_device: str = "BlackHole 16ch"    # FaceTime's microphone
    call_end_silence_ms: int = 550
    call_barge_in_secs: float = 0.45
    call_idle_secs: float = 5 * 60
    call_max_minutes: float = 90
    call_poll_secs: float = 1.0
    # callguard.py: with the lid shut, hold the Mac out of clamshell sleep;
    # every call_audio_check_mins (0 = never) make sure audio streams still
    # start (a permission pop-up nobody clicks blocks them all).
    lid_shut_awake: bool = True
    call_audio_check_mins: float = 10.0
    # Important reminders (escalate.py): FaceTime Audio them when one is due
    # and re-call every escalate_every_mins until they pick up or text an
    # ack. No call-count cap (escalate_max_calls 0; >0 caps it); the only
    # stop is escalate_max_hours after the first call, with a text saying
    # so (0 = never stop). Quiet hours hold the calls
    # unless escalate_in_quiet_hours. escalate_dry_run: log, never call.
    escalate_calls: bool = True
    escalate_dry_run: bool = False
    escalate_every_mins: float = 4.0
    escalate_max_calls: int = 0        # 0 = no cap on the number of calls
    escalate_max_hours: float = 3.0    # safety stop after the first call
    escalate_in_quiet_hours: bool = False
    escalate_handle: str = ""          # default: their Messages phone number
    # Wake checks (escalate.py): on `days` at `at` (local, quiet_tz), if the
    # person hasn't texted since `since` that day, text them and call like an
    # important reminder until they pick up or text anything (or `until`, if
    # the rule sets one; else escalate_max_hours).
    # Example: {"name": "class", "person": "<id>", "days": ["mon", "wed"],
    #  "at": "12:30", "since": "09:00",
    #  "text": "Haven't heard from you since 9am and class is at 1:30."}
    wake_checks: list = field(default_factory=list)
    # Workout calls (workouts.py): before each session on the training
    # calendar, text + FaceTime like a wake check (any text or a pickup stops
    # it; it ends workout_call_until_mins after the start). Morning sessions
    # (before workout_morning_before) get a wake-up call that may ring in
    # quiet hours. Style: "alternate" (day by day from workout_style_start,
    # drill first), "drill" or "calm"; workout_style_by_day overrides a date.
    workout_calls: bool = False
    workout_call_person: str = ""             # "" = the owner
    workout_calendar: str = "Training Plan"
    workout_call_lead_mins: float = 30.0
    workout_wake_lead_mins: float = 30.0
    workout_morning_before: str = "09:30"
    workout_call_until_mins: float = 15.0
    workout_calls_in_quiet_hours: bool = False
    workout_skip_optional: bool = True
    workout_call_style: str = "alternate"
    workout_style_start: str = "2026-01-01"
    workout_style_by_day: dict = field(default_factory=dict)
    workout_race_date: str = ""               # "YYYY-MM-DD" of a goal race
    workout_race_name: str = ""
    # Instagram DMs (instagram.py): Donna's own account is the third channel.
    # instagram_people: person -> their Instagram username; only they get
    # answered (message requests from them are accepted). Poll every
    # instagram_poll_secs (±30%), instagram_active_poll_secs while they're
    # chatting. The feed: a slow session every instagram_feed_every_hours
    # between the start/end hours (local), following a few seed accounts
    # each time; picks go to the briefing, notes and project insights.
    # instagram_account: Donna's own username (shown in her prompts).
    # Apple Find My for "where am I" / "near me" (donna/_cap_findmy.py);
    # false = never read it (the default place in home_location is used).
    findmy: bool = True
    instagram: bool = False
    instagram_account: str = ""
    instagram_people: dict = field(default_factory=dict)
    # instagram_owner_ids: person -> the numeric id of that account. A handle
    # can be renamed or re-registered by someone else, the id can't: a thread
    # (or message request) whose id doesn't match is ignored.
    # The account is private and only instagram_people may follow it; Donna
    # never approves a follow request. Every instagram_guard_hours she checks
    # that this still holds and texts the owner if it doesn't (0 = off).
    instagram_owner_ids: dict = field(default_factory=dict)
    instagram_guard_hours: float = 6.0
    instagram_poll_secs: float = 12.0
    instagram_active_poll_secs: float = 5.0
    instagram_night_poll_secs: float = 45.0
    # Optional DJ project hook: DJ-transition reels are copied into
    # <dj_project_dir>/seeds_extra/ and, with instagram_dj_analyze, rendered
    # one at a time with that project's CLI (dj_project_cli, relative to
    # the folder; run as `<cli> imitate <file> --name <name>`).
    # "" (default) = no DJ project; such reels are filed as ideas.
    instagram_dj_analyze: bool = False
    dj_project_dir: str = ""
    dj_project_cli: str = ".venv/bin/dj"
    instagram_feed: bool = True
    # Scrolling is low priority and read-only by default: about
    # two sessions a day, skipped while the 1-minute load is above
    # instagram_feed_max_load, no follows, likes or "Not interested".
    instagram_feed_every_hours: float = 8.0
    instagram_feed_max_load: float = 6.0
    instagram_feed_start_hour: int = 9
    instagram_feed_end_hour: int = 23
    instagram_follows_per_session: int = 0
    instagram_likes_per_session: int = 0
    instagram_not_interested_per_session: int = 0
    instagram_ability_issues: bool = True
    instagram_self_upgrade: bool = True
    # What the feed is for (FEED_SYSTEM); "" = the owner's profile.md.
    instagram_interests: str = ""
    instagram_topics: list = field(default_factory=lambda: [
        "#agenticai", "#claudecode", "#llm", "#machinelearning",
        "#robotics", "#devtools", "#startups", "#technews", "#aiagents"])
    instagram_follow_seeds: list = field(default_factory=lambda: [
        "claudeai", "anthropic", "huggingface", "github", "techcrunch",
        "verge", "ycombinator"])
    # ---------------------------------------------------------- about you
    # Written by `python -m donna onboard`; who each person is lives in
    # data/donna/<id>/profile.md (see config/profile.example.md).
    # school_name: "" = not a student (no school wording in prompts).
    school_name: str = ""
    # Brightspace (D2L): base URL (env DONNA_BRIGHTSPACE_URL wins) and each
    # person's SSO username (env DONNA_SSO_USER wins for everyone).
    brightspace_url: str = ""
    sso_users: dict = field(default_factory=dict)
    # brightspace-mcp-server engine (_cap_brightspace_mcp.py): where it is
    # installed (env DONNA_BS_HOME wins).
    brightspace_mcp_home: str = ""
    # The default place for "near me" / weather when Find My has nothing:
    # {"name": "City Library, Springfield, IL", "lat": 39.8, "lon": -89.65}.
    home_location: dict = field(default_factory=dict)
    # The GitHub repo of this code ("owner/name"; "" = from `git remote`),
    # for self-improvement issues and the ship gate.
    github_repo: str = ""
    # Directories Donna and her tasks must never read, list or send
    # (another app's private data, a vault...). env DONNA_PRIVATE_DIRS
    # (colon-separated) adds to it. Example: ["~/Vault/data"].
    private_paths: list = field(default_factory=list)
    # Proactive loop extras (proactive.py), all optional:
    #   proactive_exams: [["CS 101 midterm", "2026-10-06"], ...]
    #   proactive_watch: [{"name": "Thesis", "path": "~/Donna/Alex/thesis",
    #                      "note": "what to look for"}, ...]  folders/files
    #       whose newest log lines and STATUS go into the briefing
    #   proactive_hands_off: sender addresses/regexes Donna never drafts to
    #   training_plan: a plan.json of workout sessions ({"sessions": [...]})
    #   insight_projects: {"project": ["keyword", ...]} for insights.py
    # Launch agent labels: <agent_prefix>.daemon etc. ("" = com.donna;
    # env DONNA_AGENT_PREFIX wins). launchagents.py.
    agent_prefix: str = ""
    proactive_exams: list = field(default_factory=list)
    proactive_watch: list = field(default_factory=list)
    proactive_hands_off: list = field(default_factory=list)
    training_plan: str = ""
    insight_projects: dict = field(default_factory=dict)
    # During a call, move other CPU hogs to the efficiency cores (restored
    # after) so the voice keeps up in real time.
    call_cpu_shield: bool = True
    # Tool names (substrings, lower case) that spend money or send something
    # to someone else: each call needs an approved confirmation first.
    gated_tools: list = field(default_factory=lambda: [
        "send_email", "email_send", "send_mail", "reply_email", "send_message",
        "send_draft", "send_invite",
        "send_imessage", "text_someone", "purchase", "buy", "checkout",
        "payment", "pay_", "subscribe", "signup_paid", "place_order"])

    @classmethod
    def load(cls, root: str = None) -> "Settings":
        path = os.path.join(root or data_root(), "config.json")
        s = cls()
        try:
            with open(path) as fh:
                raw = json.load(fh) or {}
        except (OSError, ValueError):
            raw = {}
        names = {f.name for f in fields(cls)}
        for k, v in raw.items():
            if k in names:
                setattr(s, k, v)
        return s

    def save(self, root: str = None) -> str:
        root = root or data_root()
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, "config.json")
        with open(path, "w") as fh:
            json.dump(asdict(self), fh, indent=2)
        return path


_GIT_CACHE: dict = {}       # per process: the origin URL, the worktree list


def github_repo(settings: "Settings" = None) -> str:
    """"owner/name" of this code on GitHub: settings.github_repo, else
    parsed from `git remote get-url origin` in REPO ("" if neither)."""
    s = settings or Settings.load()
    if getattr(s, "github_repo", ""):
        return s.github_repo.strip()
    import re
    import subprocess
    if "remote" not in _GIT_CACHE:
        try:
            _GIT_CACHE["remote"] = subprocess.run(
                ["git", "-C", REPO, "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            _GIT_CACHE["remote"] = ""
    url = _GIT_CACHE["remote"]
    m = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def prod_repo() -> str:
    """The checkout Donna runs from ("prod", on main): env DONNA_PROD_REPO,
    else the main worktree of the git repo this code is in (so a task
    worktree or a dev worktree still finds it), else REPO."""
    env = os.environ.get("DONNA_PROD_REPO") or ""
    if env:
        return os.path.realpath(os.path.expanduser(env))
    import subprocess
    if "worktrees" not in _GIT_CACHE:     # git facts don't change under us
        try:
            _GIT_CACHE["worktrees"] = subprocess.run(
                ["git", "-C", REPO, "worktree", "list", "--porcelain"],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            _GIT_CACHE["worktrees"] = ""
    out = _GIT_CACHE["worktrees"]
    for line in out.splitlines():
        if line.startswith("worktree "):
            return os.path.realpath(line[len("worktree "):].strip())
    return REPO
