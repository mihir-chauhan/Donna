# Configuration reference

Three files, all under `data/donna/` (git-ignored; `DONNA_DATA_DIR` moves
the folder), plus `.env`:

| File | Written by | What |
|---|---|---|
| `people.json` | `python -m donna onboard` | who Donna works for (below) |
| `config.json` | onboarding, then by hand; some tools save to it | settings: any field of `donna/settings.py:Settings`; unknown keys are ignored |
| `<id>/profile.md` | onboarding, then by hand | who that person is, in their words (template `config/profile.example.md`) |
| `<repo>/.env` | bootstrap (copy of `.env.example`), onboarding (keys) | API keys and path overrides; a real environment variable wins |

Examples: `config/people.example.json`, `config/config.example.json`,
`config/answers.example.json` (for `onboard --non-interactive --from`).

## people.json

```json
{"version": 1, "owner": "alex", "people": [
  {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
   "calendar": "outlook", "handles": ["+15555550100", "alex@example.com"],
   "findmy_name": "Alex Rivera"},
  {"id": "me", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}
```

| Key | Meaning |
|---|---|
| `owner` | the person the proactive loop, FaceTime calls, Find My, Instagram and workout calls serve |
| `id` | stable id: `data/donna/<id>/` and the AJAP person id ("me" is AJAP's person 1) |
| `name` | the first name Donna uses; also the workspace folder `~/Donna/<name>` |
| `contact` | their name in the Contacts app; their iMessage handle is looked up from it |
| `calendar` | `outlook` (Microsoft Graph), `google` (OAuth or ICS) or `none` |
| `handles` | optional phone numbers / Apple ID emails that are theirs (added to the Contacts lookup) |
| `findmy_name` | optional name Find My shows for them (default for the owner: `contact`; others: no Find My) |

One person is fine; with two or more each has a separate 1:1 chat and
memory, and Donna keeps each person's private details to that person.

## config.json: the settings you are most likely to set

| Key | Default | Meaning |
|---|---|---|
| `quiet_tz` | `America/New_York` | timezone for quiet hours, the briefing, budgets |
| `quiet_hours`, `quiet_start_hour`, `quiet_end_hour` | on, 0, 8 | no texts overnight (docs/QUIET_HOURS.md) |
| `daily_brief`, `daily_brief_hour` | on, 8 | the morning summary |
| `school_name` | "" | used in prompts ("they study at ...") |
| `brightspace_url` | "" | e.g. `https://school.brightspace.com` (`DONNA_BRIGHTSPACE_URL` wins) |
| `sso_users` | {} | `{person id: school SSO username}` (`DONNA_SSO_USER` wins) |
| `brightspace_mcp_home` | "" | where brightspace-mcp-server is installed (`DONNA_BS_HOME` wins) |
| `home_location` | {} | `{"name", "lat", "lon"}`: the default place for "near me" (`DONNA_HOME_LOCATION` wins) |
| `github_repo` | "" | `owner/name` for issues and the ship gate ("" = parsed from `git remote`) |
| `agent_prefix` | "" | launch agent label prefix ("" = `com.donna`; `DONNA_AGENT_PREFIX` wins) |
| `private_paths` | [] | folders Donna and her tasks never read or send (plus `DONNA_PRIVATE_DIRS`) |
| `findmy` | on | read Apple Find My for "where am I" / "near me" (off = use `home_location` only) |
| `never_mention` | {} | `{person id: [regex, ...]}`: names that person never wants in a text, call or briefing (`donna/blocklist.py`) |
| `task_updates` | `quiet` | background news: `quiet` = only results of tasks you asked for text you, the rest waits for the 2-hourly digest; `silent` = everything waits; `live` = everything texts (`donna/supervise.py`) |
| `codex_failover`, `codex_*`, `engine_monitor_secs` | see settings.py | switch chat/tasks to Codex when Claude hits a limit (`donna/engine.py`) |
| `budget_pace`, `budget_pace_tasks` | see settings.py | slow background jobs down to stay inside the Claude budget (`donna/pacing.py`) |
| `call_people` | [owner] | who FaceTime calls are answered for (docs/CALLS.md) |
| `facetime_calls`, `escalate_calls`, `workout_calls` | on, on, off | FaceTime features |
| `wake_checks` | [] | "call me if I haven't texted by ..." rules (docs/CALLS.md) |
| `workout_call_person`, `workout_calendar`, `workout_race_name`, `workout_race_date` | owner, "Training Plan", "", "" | workout calls |
| `proactive_exams` | [] | `[["CS 101 midterm", "2026-10-06"], ...]` for the proactive loop |
| `proactive_watch` | [] | `[{"name", "path", "note", "task", "github": {"repo", "search"}}]` projects whose status goes into the briefing |
| `proactive_hands_off` | [] | senders (addresses or regexes) whose threads Donna never drafts for |
| `training_plan` | "" | a plan.json of workout sessions for the briefing |
| `insight_projects` | {} | `{"project": ["keyword", ...]}` for insights files |
| `instagram` + `instagram_*` | off | the Instagram channel (docs/INSTAGRAM.md) |
| `dj_project_dir`, `instagram_dj_analyze` | "", off | optional DJ project hook for Instagram reels |
| `ajap_host`, `ajap_autostart` | on, on | host the job applier in the daemon (docs/AJAP.md) |
| `budget_*`, `free_*` | see settings.py | the Claude budget and free models (docs/BUDGET.md) |
| `chat_model`, `task_model`, `reflect_model`, `job_effort` | see settings.py | models and effort per job |
| `gated_tools` | see settings.py | tool names that need an approval (spending, sending to others) |

Every other field, with comments, is in `donna/settings.py`.

## Environment variables

`.env.example` lists every variable the code reads, grouped (API keys,
Donna paths and overrides, the task watcher, AJAP).
