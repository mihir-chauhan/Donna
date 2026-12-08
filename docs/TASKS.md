# Background tasks

Donna can take on long work in the background (`donna/tasks.py`). Each task is
a Claude Agent SDK session (the Claude Code harness, on your Claude plan)
running in its own folder under the person's workspace, `~/Donna/<Name>/<slug>`.
Tasks run on a private asyncio loop in a daemon thread, so they never block
chat.

Someone starts a task by asking in a text. Donna calls her `start_task` tool,
reports progress, asks you questions when blocked, and texts the result.
Related chat tools: `task_status`, `task_log`, `task_reply`, `cancel_task`.

## Kinds and sizes

| Kind | What it is for | May ship? |
|---|---|---|
| `project` | Build or deploy code, change a repo, Donna's own code, this Mac's setup | yes |
| `research` | A written report | no (scout) |
| `deck` | Slides | no (scout) |
| `general` | Anything else | no (scout) |

Size is `small` (default: a short writeup, a quick build) or `large` (only when
thorough, deep work is wanted). Defaults per kind and size are in `PROFILES` in
`donna/tasks.py`: for example a small research task runs one agent at medium
effort with no skills and a hard spend cap, while a large one allows subagents.
The model is `task_model` in settings (the engine's own fallback comes from the
env var `DONNA_TASK_MODEL`). Past the day's Claude budget, tasks Donna started
herself drop to `budget_downgrade_model` ([BUDGET.md](BUDGET.md)).

States: queued, running, waiting_input, waiting_approval, done, failed,
cancelled. State lives in `data/donna/tasks.db`; per-task logs are in
`data/donna/task_logs/<id>.jsonl`.

## Approvals

Tasks run with permissions bypassed, so a PreToolUse hook
(`donna/_task_classifier.py`) is the gate. Only two things need a person's OK:
spending money and sending email or messages to other people. The task blocks,
Donna asks, and no answer within an hour counts as a deny.

## Isolation

Ideas borrowed from the Firstmate project (github.com/kunchenguid/firstmate),
in `donna/_task_isolation.py`.

- Scout vs ship. `project` tasks ship: they may change code, push and deploy.
  `research`, `general` and `deck` tasks are scouts. They can write only inside
  their own task folder (plus temp dirs and Claude's memory). Pushes, PRs,
  `donna deploy`, `launchctl` and cron changes, and `brew services start` are
  denied, and the task is told to describe what should ship instead.
- A worktree per project task. A new project task whose brief names a git repo
  gets its own worktree, `<repo>-task-<id>`, on branch `task/<id>` off
  `origin/main`, with `.venv` linked to the prod checkout's. This covers
  Donna's own code and any repo path outside `~/Donna`. Two tasks never share a
  checkout. The task is told to remove the worktree when done.
- The prod checkout is never edited in place. "Prod" is the main worktree of
  this repo (the one you cloned and run from, on `main`), found from
  `git worktree list`; `DONNA_PROD_REPO` overrides it. The exceptions are the
  runtime folders `data/`, `.venv/` and `.beads/`.
- Credentials are protected. Files under `secrets/`, `tokens/` and `.env` in a
  prod checkout cannot be edited with the file tools.
- The `rm` guard. A recursive `rm` is denied when its target is broad: the home
  folder or a folder straight under it, a folder that holds the task folder, a
  prod checkout or anything in it, or a system directory. A bare glob
  (`dir/*`) counts as the folder it empties. `cd`, `then`/`do`, `sudo`/`env` and
  `bash -c '...'` are followed; quoted text, comments, redirections and heredoc
  bodies are not commands. Deleting inside the task folder, its own worktree or
  a temp dir is fine. Broad `pkill`/`killall` is also denied, since it would kill
  programs the task did not start.

  This is a seatbelt, not a sandbox. Targets built from other shell variables,
  and `xargs` or `find -exec`, are not judged.

## Private paths

Some folders must never be read, listed, indexed or sent: another app's private
data, a vault, and so on. The list is:

- `settings.private_paths` in `data/donna/config.json`, for example
  `["~/Vault/data"]`
- plus the environment variable `DONNA_PRIVATE_DIRS` (colon-separated)

It is empty by default. A sibling folder (say `~/Vault/app`) stays open. The
list is enforced by the task gate, the chat brain's tool hook, the notes
indexer and `send_file`, and task prompts are told which folders are off
limits. Like the rm guard, it matches paths and path-like text in tool inputs;
an obfuscated shell command can slip past, so treat it as a seatbelt.

## Restart-proof

- Task state is in `tasks.db`, and every active task resumes its Claude
  session when Donna starts.
- After a reboot (boot time is saved per run) the task is told its background
  processes are gone and to restart only unfinished work. If the session cannot
  be restored, it starts fresh from its folder instead of failing.
- The person's messages reach a task at the end of each turn, even while
  background work is still running.
- Background work that goes silent for 3 hours gets a "check your outputs"
  nudge, not a fake finish.

The proactive loop (see [PROACTIVE.md](PROACTIVE.md)) also nudges quiet tasks,
restarts stalled ones and starts follow-ups for failed ones.

## The task watcher

`donna/watch/watch.sh`, launch agent `<prefix>.task-watch`, runs every 5
minutes (and at load). It costs zero tokens: only bash and `sqlite3`. It reads
`tasks.db` and the task logs and texts through Donna's reminders, so quiet
hours apply ([QUIET_HOURS.md](QUIET_HOURS.md)). It texts when a task

- shows no log or file activity for 90 minutes (`DONNA_WATCH_STALL_MIN`),
- has waited over 3 hours for an answer or an OK (`DONNA_WATCH_NEEDS_MIN`), or
- finished without its result text going out.

Install or reload it with the other agents:

```
.venv/bin/python -m donna agents install --only task-watch
.venv/bin/python -m donna agents status
```

Log: `data/donna/watch/watch.log`. Tasks the proactive loop already handled are
skipped.

### Optional: watch a nightly job

The watcher can also keep a scheduled nightly job restart-proof, for example a
job that writes a `state.json` with a `"last_ok": "YYYY-MM-DD"` field. Set these
in the watcher's environment:

| Variable | Meaning |
|---|---|
| `DONNA_WATCH_NIGHTLY_DIR` | Folder holding the job's `state.json` and `logs/nightly.log`. Unset (the default) turns this off |
| `DONNA_WATCH_NIGHTLY_LABEL` | Launch agent label to kickstart (default `com.donna.nightly-skills`) |
| `DONNA_WATCH_NIGHTLY_PERSON` | Person id to ping (default: the owner) |

If the job has no success for the expected night by 5am, the watcher
kickstarts it once. If it still has not succeeded by 9am, it texts. Because
`agents install` writes the plist from the template, add these variables to the
`EnvironmentVariables` of `~/Library/LaunchAgents/<prefix>.task-watch.plist`
after installing and reload it (`launchctl bootout` then `bootstrap`); a later
`agents install` will overwrite them. For a quick test you can also run
`bash donna/watch/watch.sh` by hand with the variables set.

Other variables are for tests: `DONNA_WATCH_DATA`, `DONNA_WATCH_AJAP`,
`DONNA_WATCH_STATE`, `DONNA_WATCH_NOW`, `DONNA_WATCH_NOTIFY`, `DONNA_WATCH_KICK`.
