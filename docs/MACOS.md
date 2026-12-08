# macOS requirements

Donna is built for an always-on Mac (a Mac mini or a laptop that stays
plugged in). `./bootstrap.sh --check` and `python -m donna doctor` check
everything below.

## Requirements

| What | Required | Why |
|---|---|---|
| macOS 13 or newer | yes | Messages, FaceTime, Find My, launchd APIs used here |
| Homebrew | yes (for bootstrap) | python, ffmpeg, gh, BlackHole |
| Python 3.11+ (3.12 recommended) | yes | the app; `.venv` |
| git | yes | tasks use worktrees; deploys |
| Claude Code CLI, signed in | yes | Donna's brain and tasks run on your Claude plan |
| Playwright Chromium or Google Chrome | for browser features | Brightspace, Outlook-on-the-web fallback, Instagram, AJAP |
| BlackHole 2ch + 16ch | for FaceTime calls | routes call audio to and from Donna |
| Xcode command line tools (swiftc) | for FaceTime calls | builds "Donna Ears.app" (the microphone helper) |
| ffmpeg | optional | voice notes, Instagram reels |
| gh | optional | deploys, GitHub issues |
| node | optional | only the brightspace-mcp-server engine |

The Mac's Messages app must be signed in to the Apple ID Donna texts from
(her own, separate from yours). People text that number or address.

## Permissions (System Settings > Privacy & Security)

| Permission | For | Granted to |
|---|---|---|
| Full Disk Access | reading `~/Library/Messages/chat.db` | the python binary the launch agent runs (the real one behind `.venv/bin/python`) |
| Automation: Messages, Contacts | sending texts and files, looking up handles | the same python (asked on first use) |
| Accessibility | Find My locations, answering FaceTime | the same python |
| Microphone | hearing FaceTime calls | "Donna Ears.app" (asked when it first runs) |
| Contacts | resolving people's handles | the same python |

## What is macOS-only

| macOS only | Portable (runs on Linux too) |
|---|---|
| iMessage in and out (`donna/messages.py`, `ajap/imessage.py`, `ajap/chatdb.py`) | the CLI (`python -m donna ...`), onboarding, doctor |
| FaceTime calls, escalation and workout calls (`calls.py`, `facetime.py`, `escalate.py`, `callguard.py`) | memory, notes and reminders files |
| "Donna Ears.app" (Swift, AVFoundation) | background tasks (Claude Code), worktrees, ship gate |
| Find My (`_cap_findmy.py`, Accessibility API) | Outlook / Microsoft Graph, Google Calendar |
| Contacts lookups | Brightspace (headless Chromium) |
| launchd launch agents (`launchagents.py`) | weather, places, directions |
| caffeinate / lid-shut handling | the Claude budget and free models |
| Apple Notes / Reminders are NOT used (reminders are a text file) | Instagram (headless Chromium) |
| | export / import (`donna/migrate.py`, separate) |
| | AJAP's form filling (Chromium + extension); its iMessage notices are macOS-only |

On a non-macOS machine there is no message channel, so the daemon has
nothing to answer: what still runs is the CLI, the proactive loop (its
texts go nowhere until a channel exists), tasks started by hand, and the
job applier's browser automation. Schedule with cron or systemd instead of
`agents install`.
