<div align="center">

<img src="docs/img/banner.png" alt="Donna: an always-on iMessage personal assistant that handles things" width="100%">

<br>

<p>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-0a84ff?style=flat-square"></a>
  <a href="#tests"><img alt="Tests: 2,981 passing" src="https://img.shields.io/badge/tests-2%2C981%20passing-30d158?style=flat-square"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white">
  <img alt="Platform: macOS 13+" src="https://img.shields.io/badge/platform-macOS%2013%2B-111111?style=flat-square&logo=apple&logoColor=white">
  <img alt="Built on the Claude Agent SDK" src="https://img.shields.io/badge/built%20on-Claude%20Agent%20SDK-d97757?style=flat-square">
  <img alt="Status: open source" src="https://img.shields.io/badge/status-open%20source-8b5cf6?style=flat-square">
</p>

<h3>A co-founder that lives in your iMessage.</h3>

<p>
Donna runs on a Mac that stays on. She keeps your calendar, inbox and<br>
deadlines moving, runs a crew of Claude Code agents in the background,<br>
and texts you first when something needs you.
</p>

<p>
  <a href="#quick-start"><b>Quick start</b></a> ·
  <a href="#what-she-does">Features</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="docs/">Docs</a> ·
  <a href="#roadmap">Roadmap</a>
</p>

</div>

---

## Why Donna

A lot of people have been obsessing over having a Jarvis that does things
for you 24/7 without you even asking. I kept trying different tools, and
none of them did what they claimed. So I built Donna.

She lives in the iMessage thread you already use all day, remembers what
you told her last month, and handles the small stuff before you think of
it. Every 20 minutes she checks your mail, calendar, school and running
work, and every few hours she does the prep that's due: reply drafts,
meeting notes, a review plan before an exam. Anything bigger than a text
becomes a Claude Code agent that works in the background and reports back
when it's done. She asks before she spends money or messages anyone other
than you. The rest she just handles.

You don't configure her, you tell her. Say "stop asking me to confirm
calendar holds" once and it's saved to her preferences as a standing
rule, pinned to her replies. She picks up how you text, who the
people in your life are and how you like things done, so the more you use
her, the better she understands you.

Under the hood, every incoming text (or burst of texts) is one Claude
Agent SDK turn on your own Claude Code login, with your profile, long-term
memory, a texting style learned from you, and tools for calendar, mail,
school, location and files. She can work for one person or a few, each
with their own 1:1 chat, memory and workspace. Nothing about any
particular person is in the code: who she works for is configuration that
a setup wizard writes on your machine.

<div align="center">
<img src="docs/img/conversations.png" alt="Three illustrated iMessage threads with Donna: a morning briefing, a background task that reports back with a PDF, and an important reminder that escalates to a FaceTime call" width="100%">
<br>
<sub>Illustrations of real flows (morning briefing, background tasks, important reminders). Names and places are made up.</sub>
</div>

## What she does

<table>
<tr>
<td width="50%" valign="top">

**🌅 Handles things before you ask**<br>
A 20-minute loop checks your mail, calendar, deadlines and her own running
agents, nudges a stalled one and restarts it if it stays stuck. Every few hours (sooner when
important mail lands) she does the prep that's due: reply drafts for
important emails, a one-page brief for tomorrow's meetings, a review plan
for exams in the next week, a checklist for deadlines in 48 hours. At 8:00 she sends a short briefing plus a detailed PDF, and quiet
hours hold everything that can wait.

</td>
<td width="50%" valign="top">

**📅 Calendar and mail**<br>
Outlook / Microsoft 365 (Microsoft Graph) or Google Calendar (OAuth, or a
read-only ICS link). Reads mail, writes drafts and replies, creates and
moves events. Sending mail and spending money always wait for your "yes".

</td>
</tr>
<tr>
<td valign="top">

**🎓 School**<br>
Brightspace (D2L) through SSO and a headless browser: courses, due dates,
announcements, grades, syllabi and course files. The loop watches the
next week's deadlines for you.

</td>
<td valign="top">

**📞 Calls when it matters**<br>
Reminders you mark important ring as FaceTime Audio calls, and she keeps
calling until you pick up or text "got it" (for up to 3 hours by default).
She also calls when you say "call me" and answers when you call her. Local
voice (Kokoro) and a small Swift helper for listening.

</td>
</tr>
<tr>
<td valign="top">

**🛠️ A first mate for a crew of agents**<br>
"Build me…", "research…", "make slides…" each become a Claude Code agent
in its own folder, up to five at once, and work on an existing repo gets
its own git worktree (isolation ideas borrowed from the open-source
Firstmate project). They report progress, ask when blocked and text the
result with files attached. Stalled tasks get restarted and failed ones
retried. Donna's own code deploys only after an independent QA agent and
a reviewer pass it (an emergency skip exists, and its reason goes into the
PR); tasks on other repos are told to use the same gate.

</td>
<td valign="top">

**🔁 Picks up new tools on her own**<br>
Reels you send her land in an insights file for the project they help,
and the next agent on that project reads it first. Once a day an agent
tests the queued finds against something real and builds what holds up,
her own code included. If her Instagram is on, she also browses her own
feed, and a new ability worth adding starts a self-upgrade task (at most
one a day). Her code ships through `donna deploy`, which refuses a change
without a passed QA and review gate (except a logged emergency skip).

</td>
</tr>
<tr>
<td valign="top">

**📲 Send her reels**<br>
Give her her own (private) Instagram account and DM her reels, posts and
ideas. She watches them (two still frames plus a local transcript), files
each find under the project it helps and answers in the DM with the same
brain and tools as on iMessage. Off by default.

</td>
<td valign="top">

**💬 Texts like a person**<br>
Reads your 1:1 iMessage chat (`chat.db`) and replies through Messages, from
her own Apple ID. Batches bursts of texts into one turn and learns how you
write (length, emoji, punctuation, slang) from your own messages, refining
that style guide every 20 texts so her replies sound like your thread.

</td>
</tr>
<tr>
<td valign="top">

**🧠 Tell her once**<br>
"Remember that…" or "stop doing X" is saved to long-term memory right
away, and when a chat goes quiet a reflection pass folds the rest in:
facts merged, outdated ones replaced. Preferences and never/always rules
are pinned to every reply (newest first, up to 3,500 characters), tasks
you start from chat get the recent chat and the start of each notes file, and she's shown
her recent offers so she doesn't repeat them. Memory is SQLite plus
Markdown notes you can read and edit, per person.

</td>
<td valign="top">

**📍 Live local info**<br>
Weather (National Weather Service, Open-Meteo), places, opening hours and
directions (Google Maps), and Apple Find My for "near me".

</td>
</tr>
<tr>
<td valign="top">

**💸 Budget-aware**<br>
Tracks the day's Claude usage, sends bulk text work to free hosted models,
and can fail over to Codex when Claude hits a plan limit, with the same
tools and approval hooks.

</td>
<td valign="top">

**📦 Moves with you**<br>
Text her "package yourself" and everything (memory, chats, tasks, settings,
credentials) goes into one encrypted `.donna` file you import on a new Mac.

</td>
</tr>
</table>

Optional extra: **AJAP**, a bundled job-application helper
([docs/AJAP.md](docs/AJAP.md)).

<details>
<summary><b>Which features need macOS?</b></summary>

<br>

| Feature | Needs macOS | Docs |
|---|:-:|---|
| iMessage chat (reads `chat.db`, sends through Messages) | ✅ | [MACOS.md](docs/MACOS.md) |
| Memory, standing rules, notes, reminders, style learning | | [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Background tasks (Claude Code sessions, git worktrees, ship gate) | ✱ | [TASKS.md](docs/TASKS.md), [SHIPGATE.md](docs/SHIPGATE.md) |
| Outlook / Microsoft 365 mail and calendar | | [INTEGRATIONS.md](docs/INTEGRATIONS.md) |
| Google Calendar (OAuth or ICS) | | [INTEGRATIONS.md](docs/INTEGRATIONS.md) |
| Brightspace (D2L) courses, due dates, grades | | [INTEGRATIONS.md](docs/INTEGRATIONS.md) |
| Weather, places, hours, directions | | [INTEGRATIONS.md](docs/INTEGRATIONS.md) |
| Find My live location | ✅ | [FINDMY.md](docs/FINDMY.md) |
| FaceTime Audio calls and reminder escalation | ✅ | [CALLS.md](docs/CALLS.md) |
| Quiet hours and the morning summary | | [QUIET_HOURS.md](docs/QUIET_HOURS.md) |
| Proactive loop and briefing | ✱ | [PROACTIVE.md](docs/PROACTIVE.md) |
| Claude budget, free models, Codex failover | | [BUDGET.md](docs/BUDGET.md) |
| Instagram DMs (off by default) | | [INSTAGRAM.md](docs/INSTAGRAM.md) |
| AJAP job helper (optional) | partly | [AJAP.md](docs/AJAP.md) |
| Hot deploys, launch agents | ✅ (launchd) | [DEPLOY.md](docs/DEPLOY.md) |

✱ runs anywhere Claude Code runs; the scheduling uses launchd on macOS.

</details>

## Her loops

Donna doesn't wait to be asked. These run on their own (launchd on macOS):

| How often | What she does |
|---|---|
| Every 20 min | Proactive check: inbox, next 48h of calendar, Brightspace due dates, reminders, her background agents. A task quiet for 45 min gets a nudge; still stuck at 100 min, it's cancelled and restarted as a follow-up task. A failed task gets one follow-up that diagnoses and finishes it. Urgent things (a deadline within 24h, important mail, a failure she couldn't fix) go on the "needs you" list of her next status update; the rest waits for the briefing. |
| Every few hours (sooner when important mail lands) | Prep pass: reply drafts, meeting briefs, exam review plans, deadline checklists. Drafts only, nothing sent. |
| Every 5 min | Zero-token watcher (bash + sqlite, no model) that flags tasks gone quiet or waiting on you. |
| Every 20 min, texted every 2 hours (8am-10pm) | Supervisor: reads every agent's status lines and sends you one combined update instead of a stream of pings. |
| 8:00 every morning | Briefing: a short text plus a detailed PDF. |
| Once a day | Tests the finds you sent her (up to 8 per run) and builds what holds up. |
| A few times a day, if Instagram is on | Browses her own feed for tech finds; an ability worth adding starts at most one self-upgrade task a day. |
| After a conversation goes quiet | Reflection: what you said becomes long-term memory. |

## How it works

```mermaid
flowchart TB
    IM["iMessage<br/>chat.db + Messages"] --> D
    FT["FaceTime Audio"] --> D
    IG["Instagram DMs<br/>(optional)"] --> D
    PR["proactive.py<br/>20-min loop, 8am briefing"] --> D

    D["daemon.py<br/>one process, per-person workers"] --> B

    P["profile.md"] --> B
    S["style guide"] --> B
    KB["kb.py<br/>memory: SQLite + notes"] --> B

    B["brain.py<br/>one Claude Agent SDK turn<br/>per message burst"] --> CAP
    B --> T

    CAP["capabilities.py<br/>calendar, mail, Brightspace,<br/>weather, places, Find My"]
    T["tools.py<br/>memory, tasks, approvals,<br/>calls, sign-in"] --> TK
    TK["tasks.py<br/>background Claude Code sessions,<br/>own folder + ship gate"] --> OUT
    B --> OUT

    OUT(["texts, files and calls back to you"])
```

Around the core: `quiet.py` (quiet hours), `budget.py` + `freellm.py`
(Claude budget, free models), `engine.py` + `codex_engine.py` (Codex
failover), `escalate.py` + `calls.py` (reminder escalation, FaceTime),
`deploy.py` + `hotreload.py` + `shipgate.py` (shipping changes to the running
daemon without a restart), and `onboard.py` + `doctor.py` (setup). The full
tour, including why the `ajap` package is bundled, is in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start

**You need:** macOS 13+, Homebrew, Python 3.11+ (3.12 recommended), git, and
[Claude Code](https://docs.anthropic.com/en/docs/claude-code) signed in to
your Claude plan. A spare Apple ID for Donna to text from. Optional:
BlackHole and the Xcode command line tools (calls), ffmpeg, gh, node,
Playwright's Chromium.

```bash
git clone <your fork> ~/src/Donna     # anywhere except ~/Donna (that's the workspace root)
cd ~/src/Donna
./install.sh --dry-run                 # optional: check deps and walk the wizard, writes nothing
./install.sh                           # deps, .venv, setup wizard, launch agents
```

The wizard asks for each person's first name, Contacts name, iMessage handle
and calendar account (Outlook / Microsoft 365, Google or none), timezone and
quiet hours, Brightspace, a default "near me" place, which integrations to
turn on, and API keys (written to `.env`, never echoed). Then it walks you
through the macOS permissions:

| Permission | For | Why |
|---|---|---|
| Full Disk Access | the python Donna runs | reading `~/Library/Messages/chat.db` |
| Automation | Messages, Contacts | sending texts, resolving handles |
| Accessibility | the same python | Find My, the FaceTime answer button |
| Microphone | "Donna Ears.app" | FaceTime calls |

Then connect accounts and start her:

```bash
.venv/bin/python -m donna login outlook --person <id>   # or: login google / login brightspace
.venv/bin/python -m donna agents install                # daemon, proactive loop + briefing, task watcher, supervisor
.venv/bin/python -m donna status                        # what's running, last turn, connections
```

Text her from your phone. That's it.

<details>
<summary><b>Installer flags and other commands</b></summary>

<br>

`./install.sh` is the same as `./bootstrap.sh`.

| Flag | Does |
|---|---|
| `--check` | print the dependency table only (exit 1 if a required one is missing) |
| `--dry-run` | install nothing, write nothing |
| `--yes` | no questions |
| `--answers FILE` | non-interactive setup (see `config/answers.example.json`) |
| `--no-onboard`, `--no-launchd` | skip the wizard / the launch agents |

| Command | Does |
|---|---|
| `python -m donna onboard` | re-run the setup wizard any time |
| `python -m donna doctor` | check dependencies, permissions, configuration |
| `python -m donna run` | the daemon in the foreground instead of launchd |
| `python -m donna agents status` / `uninstall` | manage the launch agents |
| `python -m donna call-setup` | set up FaceTime calls |
| `python -m donna budget` | Claude budget report, free-model keys |
| `python -m donna export` / `import FILE` | move to a new Mac ([MIGRATION.md](docs/MIGRATION.md)) |
| `python -m donna deploy` | ship a gated change to the running daemon |

Launch agents come from `launchd/*.plist.template` with the label prefix
`com.donna` (`agent_prefix` in config.json or `DONNA_AGENT_PREFIX`; pick a
different one if another Donna already runs on the Mac).

</details>

## Configuration

Everything personal lives in git-ignored files the wizard writes:

| File | What |
|---|---|
| `data/donna/people.json` | who Donna works for: names, handles, calendar route, Find My name |
| `data/donna/config.json` | settings, all optional (defaults in `donna/settings.py`, reference [docs/CONFIG.md](docs/CONFIG.md)) |
| `data/donna/<id>/profile.md` | who each person is, in their own words (template `config/profile.example.md`) |
| `.env` | optional keys and overrides (`.env.example` lists every variable) |

```json
{"version": 1, "owner": "alex", "people": [
  {"id": "alex", "name": "Alex", "contact": "Alex Rivera", "calendar": "outlook",
   "handles": ["+15555550100"], "findmy_name": "Alex Rivera"},
  {"id": "sam", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}
```

`owner` is the person the proactive loop, calls, Find My and Instagram
serve. Each person's files live in `data/donna/<id>/` and their workspace in
`~/Donna/<Name>/`. Every integration can be switched on or off in
`config.json`; [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) lists what each
one needs and walks through adding a new one.

## Project structure

```text
.
├── donna/            the assistant: daemon, brain, memory, tools, tasks, calls, proactive loop
│   ├── ears/         Swift helper that listens on FaceTime calls
│   ├── watch/        zero-token background-task watcher
│   └── bin/          small helper executables (Codex MCP proxy)
├── ajap/             AJAP job helper; also Donna's iMessage send path and chat.db reader
├── claude/           Claude Code skill (ship-gate) and agents (qa-tester, ship-reviewer)
├── config/           example people / config / profile / wizard answers
├── docs/             one page per subsystem
├── launchd/          launch agent templates
├── tests/            pytest suite with fictional people and fakes
├── evals/            runnable eval suite for AJAP's model flows
├── extension/        Chrome extension used by AJAP
├── JobFinder/        local C++ job-list backend (AJAP)
├── bakeoff/          model bake-off on a mock job site (AJAP)
├── scripts/          end-to-end and smoke scripts
├── install.sh        installer + setup wizard (alias of bootstrap.sh)
└── main.py           AJAP entry point
```

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q
```

2,981 tests pass on a fresh clone with a blank home folder. Tests use
fictional people (`tests/fixtures/people.json`) and never touch Messages,
Find My, launchd or a visible browser. The desktop-UI tests skip when Tk
isn't available.

## Roadmap

- [x] iMessage chat, memory, style learning, notes and reminders
- [x] Outlook, Google Calendar, Brightspace, weather, places, Find My
- [x] Background Claude Code tasks with an independent QA + review gate
- [x] Proactive loop, morning briefing, quiet hours
- [x] FaceTime Audio calls and reminder escalation
- [x] Claude budget, free models for bulk text, Codex failover
- [x] Encrypted export / import to move to a new Mac
- [x] Setup wizard and one-command installer
- [x] Public release
- [ ] Run background work on other machines on your tailnet
- [ ] Canvas LMS integration (the path is written up in [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md#example-adding-canvas-lms))

## Contributing

`main` is prod: the checkout Donna runs from stays on `main` and nobody edits
it directly. Work in a git worktree on a short-lived `fix/…` or `feat/…`
branch, keep the tests green, and open a PR. Before a change goes live an
independent QA agent runs it and a read-only reviewer reviews the diff
(`python -m donna gate record`); `python -m donna deploy` refuses a branch
without a passed gate, then merges and hot-deploys it. The full workflow is
in [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/SHIPGATE.md](docs/SHIPGATE.md).

## Security

Donna reads your messages and holds your account tokens. Read
[SECURITY.md](SECURITY.md) before running her, and never commit `.env` or
`data/` (both are git-ignored). Sending mail or texts to other people and
spending money always go through an approval step.

## License

MIT, see [LICENSE](LICENSE). The optional brightspace-mcp-server engine is
installed separately, under its own license.

<div align="center">
<br>
<sub>Built with the Claude Agent SDK and Claude Code.</sub>
</div>
