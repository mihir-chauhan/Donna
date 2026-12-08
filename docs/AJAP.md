# AJAP: the bundled job applier

AJAP ("Automatic Job Applier") is a macOS app that finds roles, works through
them as a queue, and fills in each application for you. It signs in or creates
the account, fills every field it can prove from your profile, answers the
leftovers with Claude, writes a cover letter, and stops in front of the final
Submit. What happens next is your choice: in manual mode (the default) the
application waits for your approval; in auto mode AJAP submits only the
applications it is fully confident in, and everything else still waits.

It ships inside this repo as the `ajap/` package, with `main.py` as its entry
point. The original standalone project is its upstream; this copy is bundled so
Donna can host it.

## It is optional

Donna works with no jobs configured: texts, calls, reminders and tasks do not
depend on AJAP. If you do not use it, leave the profile and queue empty and set
`ajap_host` to `false` in `data/donna/config.json` so the daemon does not host
it at all.

Use AJAP responsibly. It applies to real jobs as you. Read what it wrote,
especially anything the model wrote, which is flagged in review. Respect each
site's terms.

## Requirements

- macOS, Python 3.11 or newer (3.12 recommended), and the repo's virtualenv (`pip install -r
  requirements.txt`).
- Claude Code, signed in (`claude auth login`). It writes open-ended answers,
  checks relevance and writes cover letters through `claude -p` on your Claude
  plan; no API key is needed. There is no local-model fallback: if Claude is
  missing, logged out or fails, the question is left for you and the letter is
  not written.
- Chromium (`brew install --cask chromium`). AJAP loads its extension into
  Chromium on its own profile (`data/browser-profile/`), separate from everyday
  browsing. Google Chrome ignores `--load-extension`; with Chrome, load
  `extension/` once from `chrome://extensions` with Developer mode on.
- Optional: `OPENAI_API_KEY` (copy `.env.example` to `.env`) for the opt-in paid
  computer-use engine, and `ANTHROPIC_API_KEY` only for the Claude API
  cover-letter engine. The default `autofill` engine needs neither.

## Entry points

Run from the repo root.

```
python3 main.py                     open the AJAP window (same as: python3 main.py gui)
python3 main.py doctor              check every dependency; prints the fix for each failure
python3 main.py profile             load asset/profile.json into the database
python3 main.py poll                run one discovery pass and print a per-source summary
python3 main.py status              queue counts per person
python3 main.py e2e                 end-to-end harness (scripts/e2e.py)

python3 main.py people list         who AJAP applies for
python3 main.py people add "Name"   add a person with their own data folder
python3 main.py people browser <id> make that person's Chromium copy

python3 main.py context add <file>  saved writing (PDF/.txt/.md/.docx) Claude may draw on
python3 main.py context list | remove <id|name> | search "<question>"

python3 main.py donna <command>     Donna's CLI (same as python -m donna <command>)
```

`profile`, `context`, `status` and `doctor` take `--person <id>`. `doctor`
changes nothing; it checks Python, the engine and keys, profile and resume, the
bridge port, extension version, browser, the `claude` CLI and its login, the
review port, Tailscale, SMTP, the JobFinder database and `never_submit`.

The first time the window opens with no profile, a setup wizard walks through
your details, resume, job preferences, default screening answers and submit
mode.

## Your details: asset/

`asset/` is yours and is not committed (see `.gitignore`; only
`asset/README.md` is tracked). Put there:

- your resume as a PDF,
- `profile.json`: your details and preferences (a template is
  `config/profile.example.json`),
- `applied.json`, the ledger AJAP keeps of postings already dealt with.

Then load it with `python3 main.py profile`, or in the app with Profile, Import
from profile.json. A LaTeX resume source (Profile, Resume source) keeps
structure a PDF dump flattens. Read `asset/README.md` for the field list. With
several people, each has their own asset folder (see below).

## Data layout

Everything generated is under `data/` and is gitignored.

```
data/
  ajap.db            SQLite: listings, applications, Q&A, credentials, sessions, apply log
  config.json        shared AJAP settings
  people.json        registry of people (written when a second person is added)
  people/<id>/       per-person data: their own ajap.db, asset/, browser profile, cover_letters/
  browser-profile/   person 1's Chromium profile
  cover_letters/     generated cover letters
  donna/             Donna's own data (not AJAP's)
```

Person 1 ("me" by default) lives in `data/` and `asset/` directly; added people
get `data/people/<id>/`. `AJAP_DATA_DIR` and `AJAP_ASSET_DIR` override the two
base folders.

AJAP's `data/people.json` registry is separate from Donna's
`data/donna/people.json`. They must agree on ids: Donna looks up the AJAP person
with the same id as the Donna person. Without Donna's file, Donna falls back to
the names in AJAP's registry.

## Two or more people on one Mac

Several people can share one AJAP: one queue, one discovery pass, one Claude
engine, while profile, resume, saved answers, credentials, applications, cover
letters, bridge port, browser and review-page password stay per person.
`python3 main.py people add "Name"` creates the entry, and `people browser <id>`
makes that person's renamed Chromium copy (so macOS can pin each person's
windows to their own desktop). Then put their `profile.json` and resume in their
asset folder and run `python3 main.py profile --person <id>`.

## Submit modes and review

- `manual` (default): the application is filled and waits. You get a review
  packet (a PDF with every field, REVIEW marks and the cover letter) and a link
  to a password-protected review page. The page is served from your Mac on
  `review_port` (38766), bound to localhost and, if present, your Tailscale
  address; it is never exposed to the public internet. Approve and submit, or
  Request changes (Claude rewrites the letter and emails again).
- `auto`: AJAP submits only applications it is fully confident in (every
  required field filled from your profile or remembered answers, nothing
  model-written left unreviewed, no CAPTCHA or login blocker).
- The first `approval_warmup_count` (5) applications per person, and the first
  `portal_warmup_count` (5) on each kind of portal-style site, always wait for
  approval even in auto mode.
- `never_submit` (on by default) makes the extension block every form submission
  that is not downstream of a real human interaction, apart from the one
  explicit `submit` command AJAP sends after approval.

## The Chrome extension

`extension/` is a Manifest V3 extension: `content.js` fills the DOM,
`guard_main.js` is the submit guard, `awake_main.js` keeps a job's hidden tab
drawing, and `background.js` talks to AJAP's local bridge. It only ever calls
`http://127.0.0.1:<port>` (default 38765, "Bridge port" in Settings; person 1
uses 38765 and others get their own), and does nothing when AJAP is not running
or no job is armed. AJAP writes the active port to `extension/bridge_port.json`
at startup. Installing it by hand is only needed with Chrome; see
`extension/README.md`.

## Finding jobs and JobFinder

Discovery sources are configured in the app (Find jobs) and `data/config.json`:
saved GitHub job lists (`github_repos`), and JobFinder. Filters (role types,
seasons, exclusions, work authorization) are applied before anything is queued.
Jobs whose boards cannot be filled are listed as "apply manually".

`JobFinder/` is a C++ helper that builds a local, filterable list of postings in
a SQLite file with a per-job applied flag.

```
cd JobFinder
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j8
./build/jobfinder            # refresh from link.txt, then serve on http://127.0.0.1:8080
./build/jobfinder --once     # refresh, print a report, exit
```

Copy `JobFinder/link.example.txt` to `JobFinder/link.txt` (git-ignored) and put your saved-search URLs there, one per line. LinkedIn works
without a login; Handshake needs a session cookie (`--cookie`); other pages fall
back to schema.org `JobPosting` data; a bookmarklet imports from boards that
need a login. AJAP opens `jobs.db` read-only and picks up rows with
`active = 1 AND applied = 0`, so keep the table's columns stable. The database
path is `jobfinder_db_path` in `data/config.json` (default
`JobFinder/jobs.db`, or env `AJAP_JOBFINDER_DB`); it is an absolute path, so
adjust it if you move the repo. Set `enable_jobfinder` to `false` to ignore it.
`JobFinder/README.md` has the full option list, API and security notes. It needs
a C++20 compiler, CMake, libcurl and SQLite, all present with the Xcode command
line tools.

## Donna's AJAP tools

Donna can run and manage AJAP by text. The tools bound to each person
(`donna/tools.py`, `donna/_ajap_tools.py`) are:

- run control: `ajap_status`, `ajap_start`, `ajap_pause`, `ajap_resume`,
  `ajap_stop` ("apply to 5 today" sets a run target; the run stops itself and
  Donna says so), `ajap_command` (skip a job at a company),
- the queue and search: `ajap_queue`, `ajap_find_jobs`, `ajap_pending`,
- applications: `ajap_application` (approve, request changes and so on),
  `ajap_history`, `ajap_batch` (the batch review),
- configuration: `ajap_settings`, `ajap_profile`, `ajap_saved_answers`,
  `ajap_docs`, plus `read_document`.

Jobs are named the way they were texted: a job number ("2", "#5"), a company name
or a listing id. Each job keeps one number across texts.

### The AJAP host in the daemon

Because the Mac is always on and nobody opens the AJAP window, the daemon hosts
AJAP headlessly (`donna/ajap_host.py`, no Tk window). Per person it runs AJAP's
own controller with their bridge on their own port, the review service (so an
"approve 2" texted at midnight goes through), the review page and scheduled
discovery when the shared config turns them on. Watch mode is off, so each job's
window opens in the background. Pacing, submit mode, the approval warm-ups, held
tabs and browser profiles are unchanged.

| Setting (`data/donna/config.json`) | Default | Meaning |
|---|---|---|
| `ajap_host` | `true` | Host AJAP inside the daemon |
| `ajap_autostart` | `true` | After a restart, pick up each person's last requested run |

After `review_batch_size` (15) applications, no new one starts until the person
has gone through the ones waiting on them; Donna texts the numbered list.
During quiet hours AJAP's texts are held for the morning summary
([QUIET_HOURS.md](QUIET_HOURS.md)).

Changes to `ajap/*`, `ajap_host` and `ajap_ops` load at the daemon's next idle
moment after a deploy, not by live reload ([DEPLOY.md](DEPLOY.md)).

## Tests

```
.venv/bin/python -m pytest -q
```

The suite includes a local mock applicant-tracking site (`tests/mock_ats/`) and
a fixture form. `scripts/e2e_browser.py` runs a live Chromium against the mock
site.
