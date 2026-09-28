# Workflow

`main` is prod. The checkout you cloned and run Donna from (the main
worktree of this repo, wherever it lives) stays on `main`: it is what the
Donna daemon and AJAP actually run. Nobody (human or Donna) edits it
directly. `donna/settings.py:prod_repo()` finds it; `DONNA_PROD_REPO`
overrides.

## Making a change (Donna or AJAP)

1. Branch off `main`, in a separate worktree so prod is never touched:
   `git fetch origin && git worktree add ../Donna-<name> -b fix/<short-name> origin/main`
   - `fix/...` bug fixes, `feat/...` new features, `docs/...` docs only,
     `chore/...` tooling/cleanup.
   - Share prod's venv: `ln -s <prod>/.venv ../Donna-<name>/.venv`.
2. Keep it small and short-lived. Commit as you go, push the branch.
3. Tests must pass: `.venv/bin/python -m pytest -q`
4. Open a PR into `main` (`gh pr create --base main`). Reference the issue
   it closes (`Closes #12`).
5. Ship gate: the builder doesn't grade its own work. Have an independent
   QA agent run the change and a read-only reviewer agent review the diff,
   then `python -m donna gate record --qa .. --review ..` records the
   verdict for this exact diff (`donna/shipgate.py`, docs/SHIPGATE.md).
   Deploy refuses a branch without a passed gate; `--skip-gate "reason"` is
   for emergencies and the reason goes into the PR.
6. Merge and deploy in one step from the worktree:
   `.venv/bin/python -m donna deploy`. It rebases on `origin/main`, runs the
   full suite, stops if prod has direct edits, pushes, runs `gh pr create
   --base main` and `gh pr merge --squash`, deletes the branch, then
   `git pull --ff-only origin main` in prod and hot-deploys to the running
   Donna (docs/DEPLOY.md). If the PR was merged on GitHub instead:
   `python -m donna deploy --pull-only`.

## Rules

- Never push to `main` directly, never force-push `main`.
- Never commit runtime or personal data: `data/` (databases, people.json,
  config.json, secrets, tokens), `asset/` (resume, profile), `.env`.
  `.gitignore` covers them.
- The pre-commit hook blocks secrets: `git config core.hooksPath .githooks`.
- Tests use fictional people only (tests/fixtures/people.json: Alex Rivera
  and Sam Lee) and never touch Messages, Find My, launchd or a real browser
  window (tests/conftest.py).
- Delete the branch and worktree after merging.

## Issues

Outstanding work lives in GitHub issues. Labels: `bug`, `enhancement`,
`donna`, `ajap`, `blocked-on-owner` (needs the owner: a login, a code, a
decision), `in-progress`.
