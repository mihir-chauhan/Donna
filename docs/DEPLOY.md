# Development and deploy workflow

Donna is meant to be changed while she runs. The rule is simple: the checkout
you cloned and run from is prod, nobody edits it by hand, and every change goes
through a branch, tests, the ship gate and `python -m donna deploy`.

## Prod

- Prod is the checkout the launch agents run from, kept on `main`. Wherever you
  cloned the repo is where it lives; there is no fixed path.
- Code finds it as the main worktree of the git repo (`git worktree list`), so a
  dev or task worktree still resolves to it. Set `DONNA_PROD_REPO` to override.
- The running apps own `data/` and `asset/`. Changes there do not count as
  "direct edits" and are never part of a deploy; do not commit them.

## Making a change

1. Work in a separate worktree on a short-lived branch, so prod is never
   touched:

   ```
   git fetch origin
   git worktree add ../Donna-dev -b fix/short-name origin/main
   cd ../Donna-dev
   ln -s <prod>/.venv .venv          # share prod's virtualenv
   ```

   Branch names: `fix/...` bug fixes, `feat/...` features, `docs/...` docs only,
   `chore/...` tooling.
2. Enable the secret-blocking pre-commit hook once per clone:
   `git config core.hooksPath .githooks` (it runs `scripts/precommit_check.py`).
3. Make the change and commit as you go. Keep it small.
4. Run the tests: `.venv/bin/python -m pytest -q`.
5. Run the ship gate on the committed branch ([SHIPGATE.md](SHIPGATE.md)):
   an independent QA run and an independent code review, recorded with
   `python -m donna gate record`. Deploy refuses a branch without a passed gate.
6. Deploy:

   ```
   .venv/bin/python -m donna deploy
   ```

7. Delete the branch and worktree when done (`deploy` already deletes the
   branch and detaches the worktree at `origin/main`).

Never push to `main` directly and never force-push it.

## `python -m donna deploy`

Run it from the branch worktree, never from prod.

```
python -m donna deploy                     test, PR, merge, pull into prod, go live
python -m donna deploy --pull-only         main already has it (merged on GitHub): pull and go live
python -m donna deploy --status            what is live, what waits for a restart
python -m donna deploy --skip-gate REASON  emergencies: ship without QA + review
python -m donna deploy --skip-tests        emergencies: skip the test suite
```

Steps, in order:

1. Refuses if run from prod, from `main`, or with uncommitted changes, or if
   prod has direct edits.
2. Checks the ship gate for this exact change (`donna/shipgate.py`), or records
   the `--skip-gate` reason, which goes into the PR text.
3. Fetches `origin/main` and rebases the branch on it (aborting and stopping on
   conflicts).
4. Runs the full test suite (`pytest tests/`). Tests that fail and then pass on
   an immediate retry are reported as flaky and do not block.
5. Pushes the branch, opens a PR with `gh pr create --base main` (if none is
   open), and merges it with `gh pr merge --squash`. This needs the `gh` CLI
   signed in to your fork.
6. Deletes the remote branch, runs `git pull --ff-only origin main` in prod, and
   refuses to go live if prod has commits that are not on `origin/main`.
7. Goes live (below).

`DONNA_PROD_REPO` tells it where prod is when auto-detection is wrong.
`DONNA_DATA_DIR` overrides the data folder it talks to.

## Going live: hot reload

`donna/hotreload.py` lets new code run without a restart and without disturbing
running tasks, AJAP runs or sign-ins. Changed files are classified:

- Live in seconds, no restart: message handling (`daemon`, `brain`, `tools`,
  `voice`, `attachments`, `style`, `capabilities`, the `_cap_*` tools, task
  prompts, settings, the proactive and morning modules; the list is
  `hotreload.FRONT`). The daemon waits for any reply being written to finish,
  then reloads those modules with `importlib.reload` and moves the live `Donna`
  object onto the new class. It is all or nothing: if any module fails to
  reload, every module gets its old code back and a restart is queued instead.
- Loads at the next idle moment: the task engine (`tasks.py`), AJAP (`ajap/*`,
  `ajap_host`, `ajap_ops`), sign-ins, the knowledge base, Messages IO. Idle
  means no reply being written, no running task (a task waiting on a question
  counts for its first hour), no AJAP run applying and no sign-in in progress.
  Then Donna exits and launchd starts her again. Tasks resume from their
  sessions and AJAP runs from `ajap_autostart`.
- Nothing needed: tests, docs, the extension, CLIs such as `deploy` itself.

Safety around reloads:

- Messages: the chat cursor is stored before a turn together with the batch
  being answered. A turn cut off by a crash or kill is answered once on the next
  start, and those texts are never read twice. A normal stop waits for a reply
  in progress.
- New `Donna.__init__` attributes also go in `daemon._RELOAD_DEFAULTS` (the live
  object was built by the old `__init__`).
- Keep `_worker` and `_housekeeping` loops thin: code in `_poll_pass` and
  `_housekeeping_pass` is what reloads.
- Settings are re-read from `config.json` on a hot deploy.

If the running daemon predates hot deploys, or is not running, `deploy` says so
and starts an idle-restart watcher (it restarts the daemon once it has been
idle, and only if the new code imports).

Control files are in `data/donna/deploy/`: `request.json`, `result-<id>.json`,
`live.json` and `deploys.jsonl`. `deploy --status` reads them.

## Launch agents

The daemon and helpers run as launch agents written from `launchd/*.plist.template`:

```
.venv/bin/python -m donna agents install [--only a,b] [--with-ears] [--dry-run]
.venv/bin/python -m donna agents status
.venv/bin/python -m donna agents uninstall [--only a,b]
.venv/bin/python -m donna agents print NAME
```

| Name | Label (default prefix) | Runs |
|---|---|---|
| `daemon` | `com.donna.daemon` | `python -m donna run`, kept alive |
| `proactive` | `com.donna.proactive` | `proactive tick` every 20 minutes |
| `proactive-brief` | `com.donna.proactive-brief` | `proactive brief` daily at 7:40 |
| `task-watch` | `com.donna.task-watch` | the task watcher, every 5 minutes |
| `ears` | `com.donna.ears` | the FaceTime microphone helper (opt in) |

- The prefix is `settings.agent_prefix` or the env var `DONNA_AGENT_PREFIX`
  (`--prefix` per command). Pick a different one if another Donna install uses
  `com.donna.*` on the same Mac.
- Templates are filled with the repo path (wherever it is cloned), the venv's
  python, the data and log folders.
- Plists go to `~/Library/LaunchAgents`, or the folder in `DONNA_LAUNCHAGENTS_DIR`
  (or `--dir`). Agents are loaded with `launchctl bootstrap` only when writing to
  the real `~/Library/LaunchAgents`; a plist written anywhere else (tests, a dry
  run, `--no-load`, `DONNA_AGENTS_NO_LOAD=1`) is never loaded.
- `python -m donna status` shows the daemon's state and the agents Donna set up.

## Tests

```
.venv/bin/python -m pytest -q
```

Tests use temporary data folders and never touch real Messages, Find My or
FaceTime. `python -m donna sim` and `python -m donna e2e` run closed-loop
simulations against a fake Messages channel.
