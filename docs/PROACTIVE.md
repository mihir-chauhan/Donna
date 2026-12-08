# The proactive loop and the morning briefing

Donna checks on all the work herself and prepares things before you ask
(`donna/proactive.py`). It works for the owner in `data/donna/people.json`.

## Install

```
.venv/bin/python -m donna agents install                       # all core agents
.venv/bin/python -m donna proactive install                    # just these two
```

Both write launch agents from `launchd/*.plist.template` (see the
agent commands in [DEPLOY.md](DEPLOY.md) and `python -m donna agents status`):

| Launch agent | Runs | When |
|---|---|---|
| `<prefix>.proactive` | `python -m donna proactive tick` | every 20 minutes |
| `<prefix>.proactive-brief` | `python -m donna proactive brief` | daily at 7:40 |

The default prefix is `com.donna` (`settings.agent_prefix` or the env var
`DONNA_AGENT_PREFIX`).

## Commands

```
python -m donna proactive tick [--no-anticipate]   one pass of the loop
python -m donna proactive brief [--dry-run]        build today's briefing
python -m donna proactive anticipate [--dry-run]   run the prep pass now
python -m donna proactive status                   last log lines
python -m donna proactive install [--no-load]      write (and load) the two agents
```

- `brief --dry-run` builds a `<date>-dry` briefing under `briefings/` and sends
  nothing.
- `anticipate --dry-run` prints the prompt the prep agent would get.
- `tick --no-anticipate` runs the checks only.

## What a tick does

1. Checks (cheap, no model unless noted):
   - Background tasks: state, task logs and folder activity.
   - AJAP: queue, review items, approvals (an error is recorded in the snapshot; it does not stop the tick).
   - The Outlook inbox: new mail is triaged by a one-turn Sonnet call as
     urgent, brief or skip, and whether a reply is expected. This needs the
     owner's Outlook connected (`python -m donna login outlook`).
   - Brightspace: new due dates, announcements and grades (needs Brightspace
     configured: `brightspace_url` and `sso_users` in `config.json`, or the env vars
     `DONNA_BRIGHTSPACE_URL` and `DONNA_SSO_USER`).
   - The calendar for the next 3 days: conflicts and "Due:" items.
   - Reminders, exam countdowns (`proactive_exams`), the training plan
     (`training_plan`), watched folders and issues (`proactive_watch`), and
     the exit status of the other `<prefix>.*` launch agents.
   A source that is not set up is reported as down in the log and skipped; the
   rest still run.
2. Acts on broken work:
   - A running task quiet for 45 minutes gets a status nudge. Still quiet at 100
     minutes, it is cancelled and restarted as a follow-up task.
   - A failed task gets one follow-up task that diagnoses and finishes it,
     unless a later task already redid it. A follow-up that fails too is
     escalated.
   - Stale watcher reminders are cleared. A failed launch agent is kickstarted
     once a day.
   - Task actions go to the daemon as files in `data/donna/proactive/requests/`.
     The daemon owns the task engine and runs them in its housekeeping pass.
3. Anticipates: every 4 hours, shortly before the briefing, or when mail that
   needs a reply arrives, a Sonnet agent with Donna's tools prepares what is
   coming: meeting and call prep, exam review plans, deadline checklists (saved
   under `~/Donna/<Name>/proactive/prep/<date>/`) and Outlook reply drafts. Its
   tool set leaves out everything that sends or writes to the outside world:
   `send_email_draft`, calendar writes and reminder writes.
4. Texts only what is urgent: a deadline within 24 hours, an important email, or
   a failure it could not fix. Texts go out as a reminder due now, so quiet
   hours still hold them. There is a cap of 3 a day, nothing is texted twice,
   and nothing is texted before the morning briefing (it goes into the briefing
   instead).

## The briefing

`<prefix>.proactive-brief` at 7:40 builds the day's briefing: an Opus call
writes it from the night's journal, the live checks and the weather. The
result is a plain-text message (no markdown, no emojis, about 1100 characters)
plus a detailed PDF. At `daily_brief_hour` (default 8:00) the daemon's morning
summary sends that prepared briefing and the PDF. If there is none, it waits up
to 10 minutes for a build in progress, then falls back to the ordinary summary
turn. See [QUIET_HOURS.md](QUIET_HOURS.md).

Only work shown in the journal as an action or prepared item is claimed as
"handled"; the briefing prompt forbids inventing work.

## Files

Everything lives under `data/donna/proactive/`:

| File | What is in it |
|---|---|
| `proactive.log` | Human-readable log of what each tick saw and did |
| `journal/<date>.jsonl` | Structured action, found, prepared, urgent and problem events |
| `state.json` | What was already reported or texted, handled tasks, seen mail |
| `snapshot.json` | The latest facts |
| `briefings/<date>.txt`, `.md`, `.json` | Each day's briefing (text, PDF source, metadata) |
| `requests/` | Task actions waiting for the daemon |
| `handled/` | Markers for tasks the loop already dealt with |

The task watcher (`donna/watch/watch.sh`, see [TASKS.md](TASKS.md)) skips its
own stall ping for tasks the loop is already handling.

## Optional configuration

Set these in `data/donna/config.json`. All are optional; the loop works without
them.

```json
{
  "proactive_exams": [["CS 101 midterm", "2026-10-06"]],
  "proactive_watch": [
    {"name": "Thesis", "path": "~/Donna/Alex/thesis",
     "note": "what to look for", "task": "a1b2c3d4",
     "github": {"repo": "owner/name", "search": "label:bug"}}
  ],
  "proactive_hands_off": ["boss@example.com", "^registrar@.*"],
  "training_plan": "~/Donna/Alex/training/plan.json"
}
```

- `proactive_exams`: a list of `[title, "YYYY-MM-DD"]` (or
  `{"what", "date"}`). Appears as a countdown in the briefing and triggers
  review-plan prep within 7 days.
- `proactive_watch`: open items the owner is sitting on, re-read every tick.
  Each entry has a `name` and optionally:
  - `path`: a folder (its `STATUS.md`, `STATUS`, `REPORT.md` or `PLAN.md` head
    and the newest log's last lines are read) or a file (its last lines).
  - `note`: what to look for.
  - `task`: a task id whose state is added.
  - `github`: `repo` and a `search` string; matching issues are listed with
    `gh issue list` (needs the `gh` CLI signed in).
- `proactive_hands_off`: sender addresses or regexes. Donna never drafts a reply
  in those threads and does not offer to; reminding the owner is fine.
- `training_plan`: path to a `plan.json`, either a list or
  `{"sessions": [...]}` of `{"title", "start", "end", "pool"?, "milestone"?}`
  with `start`/`end` as `YYYY-MM-DDTHH:MM`. Today's and tomorrow's sessions
  go into the briefing.

Also relevant:

- `job_effort` sets the reasoning effort per background job. The proactive jobs
  are `triage` (low), `anticipate` (medium) and `briefing` (high). Setting
  `job_effort` replaces the whole table, so list every job. Raise effort before
  reaching for a bigger model.
- `budget_*` and `free_*` (see [BUDGET.md](BUDGET.md)) can move mail triage to a
  free hosted model when the day's Claude budget is spent.

## Who the owner is

Prompts that need to know about the owner (mail triage, prep, the briefing, the
Instagram feed) include `data/donna/<id>/profile.md`. It is free-form markdown
written by the owner: school or work, projects, people who matter, how they like
things done. `python -m donna onboard` creates one from the template
`config/profile.example.md`, and you can edit it by hand. The first 6000
characters are used, and HTML comment lines are ignored. A missing file just
means generic prompts.
