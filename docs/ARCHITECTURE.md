# Architecture

## The pieces

```
iMessage (chat.db, Messages.app)        FaceTime          Instagram (optional)
          |                                 |                     |
          v                                 v                     v
  donna/messages.py  ------------->  donna/daemon.py  <-------  donna/instagram.py
  (MessagesIO: read 1:1 chats,       one process, one lock       (headless web session)
   send texts and files)             (donna/lock.py), threads:
                                     per-person worker, calls,
                                     reminders, housekeeping,
                                     AJAP host, hot deploys
                                              |
                                              v
                                   donna/brain.py  (one Claude Agent SDK turn
                                   per message burst: persona + profile.md +
                                   style guide + memory + tools)
                                     |            |              |
                     donna/kb.py     |   donna/capabilities.py   |   donna/tools.py
                     (memory: sqlite |   (calendar, mail, notes, |   (memory, tasks, approvals,
                      + notes/*.md)  |    Brightspace, weather,  |    AJAP, calls, sign-in)
                                     |    places, Find My)       |
                                     v                           v
                              donna/tasks.py  (background Claude Code sessions,
                              own folder per task, isolation + ship gate)
```

Around it: `donna/proactive.py` (the 20-minute loop and the morning
briefing, run by its own launch agents), `donna/watch/watch.sh` (a
zero-token task watcher), `donna/quiet.py` (quiet hours), `donna/budget.py`
+ `donna/freellm.py` (Claude budget, free models), `donna/escalate.py`,
`donna/calls.py`, `donna/workouts.py` (FaceTime), `donna/deploy.py` +
`donna/hotreload.py` + `donna/shipgate.py` (shipping changes to the running
daemon), `donna/launchagents.py` (launch agents from `launchd/*.plist.template`),
`donna/onboard.py` and `donna/doctor.py` (setup).

## People are configuration

`donna/persons.py` reads `data/donna/people.json` (written by `python -m
donna onboard`; format in the README). Every module asks it: `persons.IDS`,
`persons.get(id)` (name, Contacts name, workspace `~/Donna/<Name>`,
calendar route, handles, Find My name), `persons.owner()` (who the
proactive loop, calls, Find My, Instagram and workout calls serve) and
`persons.others(id)` (empty with one person). Without people.json it falls
back to the names in AJAP's `data/people.json`; with neither, it raises
`NotConfigured` ("run `python -m donna onboard`"). `DONNA_PEOPLE_FILE`
points elsewhere (tests use `tests/fixtures/people.json`).

Who a person *is* (school, projects, people who matter) lives in
`data/donna/<id>/profile.md` (`donna/profile.py`), loaded into the chat
persona and the proactive prompts at run time. Nothing about any real
person is in the code.

## Why the `ajap` package is bundled

Donna grew inside AJAP (the job applier), and her messaging layer still is
AJAP's: the iMessage send path, the chat.db reader, the reply parser, the
people registry and AJAP's database are imported all over `donna/`. So this
repo bundles the `ajap` package, its Chrome extension (`extension/`) and
`JobFinder/` rather than vendoring half of them. The original AJAP repo
remains the upstream for the job applier; changes to `ajap/` here are
best sent there too.

Which `donna` modules use which `ajap` modules:

| donna module | ajap modules | what for |
|---|---|---|
| `messages.py` | `imessage`, `chatdb`, `replies` | sending texts and files (AppleScript), reading 1:1 chats from chat.db, resolving a person's handles |
| `daemon.py` | `people`, `imessage`, `chatdb`, `db`, `replies` | each person's AJAP config (Messages contact/handle), the quiet-hours hold hook on AJAP's own texts, Full Disk Access help, AJAP stores |
| `ajap_host.py` | `controller`, `config`, `people`, `crew`, `sources`, `webreview` | hosting AJAP headlessly inside the daemon (start/pause/stop runs, discovery, the review page) |
| `ajap_ops.py` | `config`, `controller`, `db`, `inbox`, `jobnums`, `knowledge`, `packet`, `people`, `queueops`, `sources`, `webreview` | what Donna's AJAP tools do (queue, batch review, packets, history, settings) |
| `_ajap_tools.py` | `knowledge` | saved answers / context docs as tools |
| `tools.py` | `assistant` | AJAP status text for chat |
| `proactive.py` | `people`, `db` | AJAP counts for the briefing |
| `persons.py` | `config` | the fallback to AJAP's people registry |
| `doctor.py`, `onboard.py` | `chatdb` | checking Full Disk Access |
| `sim_e2e.py`, `_sim_ajap.py` | `config`, `db`, `people`, `controller`, `notify` | the closed-loop simulators |

The other direction is small: `ajap/controller.py` asks `donna.lock`
whether the Donna daemon owns the Messages chats, and `main.py donna ...`
forwards to `python -m donna`.

### The job applier is optional at run time

Donna works with no jobs configured: no `asset/profile.json`, no AJAP
people registry, nothing queued. `daemon.ajap_config_for()` builds a
stand-in AJAP person (its own folder under `data/people/<id>/`) for anyone
in people.json who isn't in AJAP's registry, so Messages still has a
contact and handle; the AJAP host idles with an empty queue; the AJAP
tools answer "nothing queued". Set `ajap_host: false` in config.json to not
host it at all. docs/AJAP.md covers using it.

## On-disk layout (same as a live install, so an export imports here)

```
<repo>/                      wherever it is cloned (REPO = from __file__)
  data/                      AJAP: ajap.db, config.json, people.json, people/<id>/
  data/donna/                Donna (DONNA_DATA_DIR overrides)
    people.json  config.json  donna.lock  tasks.db  logs/  proactive/  watch/
    secrets/  instagram/  live/
    <id>/  donna.db  notes/*.md  profile.md  tokens/  browser/<service>/  prefs.json
  asset/                     AJAP person 1's resume and profile (git-ignored)
~/Donna/<Name>/              each person's workspace: task folders, inbox/, reminders.txt
~/Library/LaunchAgents/<prefix>.{daemon,proactive,proactive-brief,task-watch,ears}.plist
```

No path in the code names a user: everything derives from `__file__`,
`Path.home()` / `expanduser`, or an environment variable.

## Prod, worktrees and deploys

The checkout the launch agents run is prod (`settings.prod_repo()`: the main
worktree of this git repo, or `DONNA_PROD_REPO`). Tasks that change
Donna's own code get their own worktree `<repo>-task-<id>`; prod is never
edited in place. `python -m donna deploy` (from a worktree) tests, runs the
ship gate, merges, pulls into prod and hot-reloads the running daemon
(docs/DEPLOY.md, docs/SHIPGATE.md).
