# Moving Donna to a new Mac

Everything Donna knows and works on goes into one encrypted `.donna` file,
and `donna import` puts it back on the new machine.

## What's in the file

| Part | From | Notes |
|---|---|---|
| Conversations and memory | `data/donna/<person>/donna.db`, `notes/` | live databases are snapshotted consistently |
| Task history | `data/donna/tasks.db`, `task_logs/`, `<person>/task_history/` | |
| Settings and state | `data/donna/config.json`, `people.json`, budget, proactive, Instagram/X state | |
| Credentials | `<person>/tokens/`, `secrets/`, `.env` | protected by the file's encryption; `--no-secrets` leaves them out |
| AJAP | `data/` (applications, saved answers, people, docs, cover letters), `asset/` (resume, profile) | |
| Workspace | `~/Donna/<Name>/`: reminders, notes, inbox, every project | `--workspace light` (default) skips media (audio/video), model weights and arrays, `build`/`dist`/`cache`/`logs` folders and files over 50 MB; `full` keeps everything; `none` leaves the workspace out |
| Claude Code setup | `~/.claude`: CLAUDE.md, SKILLS-ROUTING.md, settings.json, skills, agents, project memory | not session transcripts; `--no-claude` leaves it out |
| Launch agents | `~/Library/LaunchAgents/com.donna.*`, `com.ajap.*` | re-pointed at the new paths on import |

What's always left out: `.venv`/`node_modules`/caches (rebuilt by setup),
logs, simulator runs, locks, sockets, older `.donna` files, and downloaded
voice models (`--include-models` keeps them). Browser profiles are also left
out (`--include-browsers` keeps them). Their cookies are encrypted with the old
Mac's keychain, so sites need a new sign-in either way. The manifest's
`skipped` list says what was left out and why.

## The file format

`DONNAPKG` magic, a JSON header (format version, scrypt salt and parameters,
nonce prefix), then 1 MiB frames of AES-256-GCM over a `.tar.gz` stream. Each
frame is bound to the header, its position and a last-frame flag, so a
truncated, reordered or edited file fails to open. Inside: `manifest.json`
(version, source machine and paths, people, sections, skipped files, launch
agents), the files, and `checksums.json` (sha256 of every file).

Before the file is moved into place, export decrypts it end to end and
checks every checksum, so a damaged package is never reported as ready.
Files that changed while being packed are kept as read and listed in the
manifest (`changed_while_packing`).

The passphrase isn't saved in any file. With "package yourself" it exists
only in your chat with Donna. Without it, nobody can open the file,
including you.

## 1. On the old Mac

Text Donna **"package yourself"**. She starts the export in the background,
texts you a freshly generated passphrase, and texts again
when the file is ready (minutes, or longer for big workspaces). You can say
"package yourself to /Volumes/MyDrive" to write the file straight onto a USB
drive or into an iCloud Drive folder, or "package yourself, full workspace".

Or from a terminal in the repo:

```bash
.venv/bin/python -m donna export --dry-run                 # what would go in, and sizes
.venv/bin/python -m donna export --out /Volumes/MyDrive/donna.donna
```

Then stop the old Donna so two Macs don't answer the same texts:

```bash
.venv/bin/python -m donna agents uninstall      # Donna's own launch agents
launchctl bootout gui/$UID/<label>               # any other com.donna.* jobs
# (an install from the original AJAP repo: `python -m donna uninstall` and
#  launchctl bootout gui/$UID/com.ajap.donna)
```

## 2. Move the file

AirDrop, a USB drive, an external disk or iCloud Drive all work. The file is
encrypted, so a shared drive is fine.

## 3. On the new Mac

1. Sign Messages into **Donna's Apple ID** (the account people text), and
   FaceTime if you use calls.
2. Install Claude Code and sign in (`claude`, then `/login`).
3. Clone the repo and install it, without onboarding (the import brings
   your settings):
   ```bash
   git clone <your Donna repo> ~/Donna-app && cd ~/Donna-app
   ./bootstrap.sh --no-onboard --no-launchd
   ```
   Clone it outside `~/Donna` (that folder is Donna's workspace).
4. Import:
   ```bash
   .venv/bin/python -m donna import ~/Downloads/donna-20261015-1730.donna --inspect   # look first
   .venv/bin/python -m donna import ~/Downloads/donna-20261015-1730.donna
   ```
   Import checks the format version, verifies every checksum before it
   changes anything, and refuses to overwrite an install that already has
   conversations unless you pass `--force` (the old data is moved aside, not
   deleted). Next, it rewrites old paths (old home folder, repo and workspace)
   to the new ones in text files and in database text columns (search
   indexes are rebuilt to match), renames `~/.claude/projects/<old path>`
   memory folders to the new path so Claude Code still finds them, and resets
   the Messages read positions so Donna starts from new texts. Then it
   installs this repo's own launch agents fresh from `launchd/` and puts the
   other `com.donna.*` jobs back with new paths, loading them (`--no-load`
   writes them without loading) and runs `PRAGMA integrity_check` on every database. The full
   report is saved to `data/donna/import-report.json`.
5. Grant the macOS permissions again (they are per machine, see
   [MACOS.md](MACOS.md)): Full Disk Access for the Python that runs Donna
   (to read `chat.db`), Automation for Messages, Accessibility (Find My,
   FaceTime) and Microphone (calls).
6. Sign in again where a browser profile was used: `python -m donna login
   brightspace --person <id>`, Instagram and X. Outlook/Google API tokens
   travel in the file and normally keep working.
7. Claude Code memory under `~/.claude/projects/` moves with the repo and
   workspace paths. Claude names those folders by turning every `/` and `-`
   into `-`, so memory for a sibling folder of the repo (say `AJAP-dev`) can
   land under a name that matches no folder. Rename it by hand if you need it.
8. Projects with their own launch agents (marked "isn't on this machine
   yet" in the import output) need their venvs rebuilt. Rebuild one, then run
   `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/<label>.plist`.
9. Text Donna something. She should answer from the new Mac and remember everything.

## Moving to a Mac mini (always-on)

Do the steps above, then:

- System Settings > Energy: turn on "Prevent automatic sleeping when the
  display is off" and "Start up automatically after a power failure".
- Users & Groups: turn on automatic login for Donna's user. Launch agents only
  run in a logged-in session, so without this nothing starts after a reboot.
- A headless mini still needs a display session for FaceTime and Find My.
  An HDMI dummy plug, or Screen Sharing once after boot, provides one.
- Keep it on Ethernet, and turn on Screen Sharing/SSH for remote maintenance.

## Coming from the original AJAP-repo install

Packages made by the original install (where Donna lived inside the AJAP
repo) import the same way. On import Donna:

- installs her own agents as `com.donna.daemon` etc. instead of copying
  `com.ajap.donna`,
- copies the school sign-in file to `secrets/<id>/sso.json`,
- writes `data/donna/people.json` from the package's list of people.

That install hard-coded a few things this repo keeps in
`data/donna/config.json` (see [CONFIG.md](CONFIG.md)). Set them after
import if you used them: `instagram: true` plus `instagram_account`,
`training_plan`, `dj_project_dir` / `dj_project_cli`, `proactive_watch`,
`brightspace_url` / `sso_users` / `school_name`, and `home_location`.
Then run `python -m donna doctor`.
