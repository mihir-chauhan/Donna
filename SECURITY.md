# Security notes

Donna runs with a lot of access on purpose: she reads your Messages database,
signs in to your mail, calendar and school accounts, runs Claude Code with
shell access, and can text and call people. Treat the Mac she runs on like a
server that holds your accounts.

## What she can touch

- **Messages**: reads `~/Library/Messages/chat.db` (Full Disk Access for her
  python) and sends texts through Messages.app. She answers only the 1:1
  chats of the people in `data/donna/people.json`; everyone else is ignored.
- **Accounts**: Outlook / Google / Brightspace tokens and browser profiles
  are stored under `data/donna/<id>/` (git-ignored). Back them up only in
  encrypted form (`python -m donna export` writes an AES-256-GCM `.donna`
  file protected by a passphrase that is never saved to disk).
- **Shell**: background tasks are Claude Code sessions with tool access in
  their own folder under `~/Donna/<Name>/`. Each task works in its own git
  worktree for code changes, and changes to Donna herself go through the
  ship gate (independent QA + review) before `python -m donna deploy`
  accepts them.
- **Reaching other people**: sending an email draft, inviting attendees or
  messaging anyone other than the owner needs the owner's explicit yes
  (`GATED` / `needs_approval` in `donna/capabilities.py`).
- **Private folders**: list folders Donna must never read in
  `private_paths` (config.json) or `DONNA_PRIVATE_DIRS`; tasks are blocked
  from them by a hook (`donna/private_paths.py`).

## Keeping secrets out of git

- `.env`, `data/`, `asset/*`, `*.db`, exports and credential files are in
  `.gitignore`. Never commit them; never paste keys into config.json.
- `.githooks/` has a pre-commit check (`scripts/precommit_check.py`): run
  `git config core.hooksPath .githooks` once per clone.
- Before publishing a fork, scan it: `gitleaks detect --source . -v` and
  `trufflehog filesystem . --only-verified`.

## Hardening checklist

- Give Donna her own Apple ID for Messages (people text her, not you).
- Use a dedicated macOS user account with FileVault on.
- Grant Full Disk Access / Accessibility only to the venv's python, not to
  Terminal as a whole.
- Keep quiet hours on, and keep `task_updates` at `quiet` so background
  noise goes to the 2-hourly digest instead of your phone.
- Review `data/donna/<id>/profile.md`: it is sent to the model on every turn.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository (Security ->
Report a vulnerability) rather than a public issue.
