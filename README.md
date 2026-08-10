# Donna

Donna is an always-on personal AI agent that runs on a Mac and that you
text over iMessage. Think Donna Paulsen from Suits: a chief of staff who
remembers everything, handles the small stuff before you ask, and texts
you a sharp briefing every morning. Under the hood every incoming message is
one Claude Agent SDK turn (on your Claude Code login), with long-term memory,
a texting style learned from you, and tools for your calendar, mail, school,
location and files. Big jobs become background Claude Code tasks that text
you when they finish.

She can work for one person or several (each with their own 1:1 chat,
memory and workspace). Who she works for is configuration
(`data/donna/people.json`), written by `python -m donna onboard`.

## Features

| Feature | Needs macOS | Notes |
|---|---|---|
| iMessage chat (reads `chat.db`, sends through Messages) | yes | Messages on the Mac signed in to Donna's own Apple ID |
| Memory, notes, reminders, style learning | no | `data/donna/<id>/` |
| Background tasks (Claude Code sessions, git worktrees, ship gate) | no* | docs/TASKS.md, docs/SHIPGATE.md |
| Outlook / Microsoft 365 mail and calendar (Microsoft Graph) | no | `python -m donna login outlook` |
| Google Calendar (OAuth or ICS) | no | `python -m donna login google` |
| Brightspace (D2L) courses, due dates, grades | no | `brightspace_url` + SSO; headless browser |
| Weather, places, hours, directions (live) | no | National Weather Service, Open-Meteo, Google Maps |
| Find My live location for "near me" | yes | docs/FINDMY.md |
| FaceTime Audio calls (answer, call you, escalate important reminders) | yes | BlackHole, Kokoro voice, Swift ears helper: docs/CALLS.md |
| Quiet hours and the morning summary | no | docs/QUIET_HOURS.md |
| Proactive loop (checks everything, preps, 8am briefing) | no* | docs/PROACTIVE.md |
| Claude budget and free hosted models for bulk text | no | docs/BUDGET.md |
| Instagram DMs as a third channel (off by default) | no | docs/INSTAGRAM.md |
| AJAP, the bundled job applier (optional) | partly | docs/AJAP.md |
| Hot deploys, launch agents | yes (launchd) | docs/DEPLOY.md |

\* runs anywhere Claude Code runs; scheduling uses launchd on macOS.
docs/MACOS.md has the full macOS / non-macOS split.

## Quick start

```bash
git clone <your fork> ~/src/Donna      # anywhere except ~/Donna (that's the workspace root)
cd ~/src/Donna
./install.sh --dry-run                  # optional: check deps + walk the wizard, writes nothing
./install.sh                            # checks/installs deps, .venv, setup wizard, launch agents
```

`./install.sh` is the same as `./bootstrap.sh`. `--check` only prints the
dependency table (exit 1 if a required one is missing). Other flags:
`--yes` (no questions), `--no-onboard`, `--no-launchd`, `--answers FILE`
(non-interactive setup), `--dry-run` (install nothing, write nothing).

Nothing about any particular person is in the code: your name, phone /
iMessage handle, email account, school and keys go into git-ignored files
(`data/donna/`, `.env`) that the setup wizard writes on your machine.

What you need: macOS 13+, Homebrew, Python 3.11+ (3.12 recommended), git,
Claude Code (`claude`, signed in to your Claude plan). Optional: BlackHole
2ch/16ch and the Xcode command line tools (FaceTime calls), ffmpeg, gh,
node, Playwright's Chromium.

## Onboarding

```bash
.venv/bin/python -m donna onboard        # interactive; re-run any time
.venv/bin/python -m donna onboard --non-interactive --from config/answers.example.json
```

It asks for each person's first name, Contacts name, iMessage handle and
email/calendar account (Outlook / Microsoft 365, Google or none), an optional
second person, timezone and quiet hours, Brightspace (URL + SSO username), a
default "near me" place, which optional integrations to turn on (Find My,
FaceTime calls, the AJAP job helper, Instagram) and API keys (written to
`.env`, never echoed), and seeds each person's
`data/donna/<id>/profile.md` (who they are, in their words; template
`config/profile.example.md`). Then it explains the macOS permissions and
checks what it can:

- **Full Disk Access** for the python Donna runs: reads `~/Library/Messages/chat.db`.
- **Automation** for Messages and Contacts: sending texts, resolving handles.
- **Accessibility** for the same python: Find My, the FaceTime answer button.
- **Microphone** for "Donna Ears.app": FaceTime calls.

Messages on the Mac must be signed in to the Apple ID Donna texts from (her
own, not yours). Then connect accounts: `python -m donna login outlook
--person <id>`, `login google`, `login brightspace`.

## Configuration

- `data/donna/people.json`: who Donna works for.
  ```json
  {"version": 1, "owner": "alex", "people": [
    {"id": "alex", "name": "Alex", "contact": "Alex Rivera", "calendar": "outlook",
     "handles": ["+15555550100"], "findmy_name": "Alex Rivera"},
    {"id": "me", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}
  ```
  `owner` is the person the proactive loop, calls, Find My, Instagram and
  workout calls serve. `handles` and `findmy_name` are optional.
- `data/donna/config.json`: settings (all optional; defaults in
  `donna/settings.py`, example `config/config.example.json`, reference
  docs/CONFIG.md).
- `data/donna/<id>/profile.md`: per-person profile text Donna reads.
- `.env`: optional keys and overrides (`.env.example` lists every variable).

Data stays where the live layout puts it: `data/donna/<id>/` (memory,
tokens), `data/` (AJAP), `~/Donna/<Name>/` (each person's workspace).

## Moving to a new Mac

Text Donna **"package yourself"**, or run `python -m donna export`. Everything
she knows and works on goes into one encrypted `.donna` file: conversations,
memory, reminders, task history, workspace projects, AJAP data, settings and
credentials. With "package yourself" she texts you a fresh passphrase and
texts again when the file is ready. On the new Mac run `./bootstrap.sh
--no-onboard`, then `python -m donna import FILE`. Import restores
everything, remaps paths, reinstalls the launch agents and verifies every
file and database. See [docs/MIGRATION.md](docs/MIGRATION.md), which also
covers setting up an always-on Mac mini.

## Run

```bash
.venv/bin/python -m donna agents install   # daemon + proactive loop + task watcher at login
.venv/bin/python -m donna agents status
.venv/bin/python -m donna status           # what's running, each person's last turn, connections
.venv/bin/python -m donna doctor           # dependencies, permissions, configuration
.venv/bin/python -m donna run              # the daemon in the foreground (instead of launchd)
```

Launch agents come from `launchd/*.plist.template` with label prefix
`com.donna` (`agent_prefix` in config.json or `DONNA_AGENT_PREFIX`; pick a
different one if another Donna already runs on the Mac). `python -m donna
agents uninstall` removes them. FaceTime calls: `python -m donna call-setup`.

## Integrations

All optional and switchable in `data/donna/config.json`; see
[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) for what each one needs and a
step-by-step for adding a new one (Canvas LMS is the worked example).

## Workflow skill and agents

`claude/` holds the Claude Code skill (`ship-gate`) and agents
(`qa-tester`, `ship-reviewer`) that gate every change to Donna before
`python -m donna deploy` takes it live. The installer offers to copy them
into `~/.claude/`.

## Security

Donna reads your messages and holds your account tokens. Read
[SECURITY.md](SECURITY.md) before running her, and never commit `.env` or
`data/` (both are git-ignored).

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q
```

Tests use fictional people (tests/fixtures/people.json) and never touch
Messages, Find My, launchd or a visible browser.

## More

- docs/ARCHITECTURE.md: how it fits together, and why the `ajap` package is bundled
- docs/MACOS.md: requirements, macOS-only vs portable features
- docs/CONFIG.md: settings reference
- docs/MIGRATION.md: moving to a new Mac (export / import, the .donna format, Mac mini setup)
- docs/INTEGRATIONS.md: built-in integrations and how to add one
- SECURITY.md: what Donna can touch, keeping secrets out of git
- CONTRIBUTING.md: branch / worktree / ship gate / deploy workflow

## License

MIT, see [LICENSE](LICENSE). The optional brightspace-mcp-server engine is
installed separately, under its own license.
