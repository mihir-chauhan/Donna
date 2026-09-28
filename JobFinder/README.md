# JobFinder

A local C++ backend that builds and updates a filterable list of job postings, with a
per-job **applied / not-applied** flag that survives every refresh.

Copy `link.example.txt` to `link.txt` (git-ignored) with your own saved searches. Run it, and it pulls each saved search in `link.txt`, merges the results into a SQLite
database (new postings inserted, existing ones refreshed, duplicates collapsed), then
serves a JSON API and a small web UI on `http://127.0.0.1:8080`.

AJAP (the parent project) uses `jobs.db` as one of its discovery sources: it opens the
file read-only and picks up rows with `active = 1 AND applied = 0`. Keep the `jobs`
table's columns stable — adding columns is fine, renaming or removing them breaks AJAP.

## Build

Needs a C++20 compiler, CMake, libcurl and SQLite — all present on stock macOS with
Xcode command line tools.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j8
```

## Run

```sh
./build/jobfinder                 # refresh from link.txt, then serve on :8080
./build/jobfinder --once          # refresh, print a report, exit
./build/jobfinder --no-refresh    # serve the existing database without fetching
./build/jobfinder --interval 60   # also re-refresh every 60 minutes
./build/jobfinder --help
```

Then open <http://127.0.0.1:8080>.

| Option | Meaning |
| --- | --- |
| `--port <n>` / `--host <addr>` | Where to listen (default `127.0.0.1:8080`) |
| `--allow-host <host[:port]>` | Extra `Host` header to accept (needed with `--host 0.0.0.0`) |
| `--db <path>` | SQLite file (default `jobs.db`) |
| `--links <path>` | Saved-search URLs, one per line (default `link.txt`; `#` comments allowed) |
| `--cookie <source>=<header>` | Session cookie for a board, e.g. `--cookie handshake="_session_id=…"` |
| `--pages <n>` | Pages to request per paginated source (default 2; LinkedIn pages hold 10 postings) |
| `--stale-days <n>` | Mark a posting inactive after it has been missing this long (default 3) |
| `--interval <minutes>` | Background refresh timer (default off) |
| `--once` | Refresh and exit without serving |
| `--no-refresh` | Skip the startup refresh |

## Getting jobs in

There are three paths, and you will most likely use the first two together.

**1. Automatic refresh (`POST /api/refresh`, or the "Refresh sources" button).**
Each URL in `link.txt` is routed to the source adapter that handles its host:

| Source | Status |
| --- | --- |
| **LinkedIn** | Works without a login. Filters from your saved-search URL (`f_E`, `f_WT`, `f_JT`, `keywords`, `location`, …) are replayed against LinkedIn's public guest endpoint. Rate-limited, so an occasional `blocked` result is normal. |
| **Handshake** | Needs a session: `--cookie handshake="<your cookie header>"`. Without one the refresh reports it as blocked rather than silently returning nothing. |
| **Indeed** | Fronted by a bot challenge; returns HTTP 403 to plain requests. A session cookie sometimes gets through, otherwise use the bookmarklet. |
| **Anything else** | Falls back to schema.org `JobPosting` data, which covers most company career pages (Greenhouse, Lever, Ashby, Workday and similar). |

A failed source never looks like an empty search. Each entry in the refresh report says
`blocked` (401/403/429/999 or a login/bot wall), `error` (network failure or any other
non-2xx status, e.g. 404/5xx), or `partial` (a later page failed), with a message saying
what to do about it.

**2. The browser bookmarklet — the dependable path for boards that need a login.**
Make a bookmark with this as the URL:

```
javascript:(function(){var s=document.createElement('script');s.src='http://127.0.0.1:8080/bookmarklet.js?'+Date.now();document.body.appendChild(s);})()
```

Open a LinkedIn / Handshake / Indeed search you are signed into, scroll the results, and
click the bookmark. It reads the cards out of the already-rendered page and POSTs them to
`/api/import`, then shows a toast with how many were new. Because your browser already did
the authentication and JavaScript rendering, this works where server-side fetching cannot.
It only works on `https` pages of linkedin.com, joinhandshake.com and indeed.com — the
server refuses cross-origin requests from anywhere else (see Security).

**3. Manually** — the "Add job" button, or `POST /api/jobs`.

## The applied flag

Every job carries a boolean `applied` plus a richer `status`
(`new`, `interested`, `applied`, `interviewing`, `offer`, `rejected`, `skipped`).
The two are kept in agreement: moving a job to `interviewing` or `offer` sets
`applied`, and clearing `applied` walks the status back to `new`. Setting `applied`
stamps `applied_at` with today's date. Concurrent edits to one job are serialised, so two
quick changes (say, notes and tags) never overwrite each other.

**A refresh never touches your data.** The upsert refreshes listing fields (title,
company, location, salary, posted date) and leaves `applied`, `status`, `applied_at`
and `notes` exactly as you left them. Postings that vanish from a board are marked
`active = 0` rather than deleted, and jobs you have applied to are never deactivated.

"Vanished" is decided per source, and only from trustworthy evidence: after a refresh in
which *every* link of that source came back complete (not blocked, not errored, not
partial, and with at least one posting), its postings not seen for `--stale-days` days
are deactivated. A rate-limited LinkedIn run or an expired Handshake cookie retires
nothing. Seeing a posting again (refresh or import) reactivates it. Note that only the
first `--pages` pages of each search are fetched, so a still-open posting that has sunk
below them counts as vanished once the window passes.

Jobs are deduplicated by a stable fingerprint of `source + external_id`, falling back to
the URL without its query string, then to `company + title + location` — so the same
posting seen twice, or a URL that picked up tracking parameters, stays one row.

## API

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/api/jobs` | Filter and page the list (see below) |
| `GET` | `/api/jobs/:id` | One job |
| `POST` | `/api/jobs` | Add one job (JSON body; `title` required) |
| `POST` | `/api/import` | Bulk ingest: `[{…}]` or `{"source":"x","jobs":[…]}` |
| `PATCH` | `/api/jobs/:id` | Change `applied`, `status`, `notes`, `tags`, `active`, `applied_at` |
| `POST` | `/api/jobs/:id/apply` | Flip the flag: `?applied=1`, `?applied=0`, or omit to toggle |
| `DELETE` | `/api/jobs/:id` | Remove a job |
| `POST` | `/api/refresh` | Re-run every link in the links file; returns a per-source report |
| `GET` | `/api/stats` | Totals, and counts by status and source |
| `GET` | `/api/facets` | Distinct sources / companies / locations for filter controls |
| `GET` | `/api/sources` | The links file and the last refresh report |
| `GET` | `/api/export.csv` | Filtered CSV export (same query params as `/api/jobs`) |
| `GET` | `/api/health` | Liveness and config |

`POST`, `PATCH` and `DELETE` must send `Content-Type: application/json`, even with no body.

`/api/jobs` query parameters: `q` (free text over title, company, location, description,
tags), `company`, `location`, `source`, `remote`, `employment_type`, `status`
(comma-separated), `applied` (`1`/`0`), `active` (`1`/`0`), `posted_after`, `seen_after`,
`sort` (`first_seen`, `posted_at`, `company`, `title`, `status`, …), `order` (`asc`/`desc`),
`limit`, `offset`.

```sh
# everything I haven't applied to yet, newest first
curl 'http://127.0.0.1:8080/api/jobs?applied=0&sort=first_seen&order=desc'

# remote C++ internships
curl 'http://127.0.0.1:8080/api/jobs?q=c%2B%2B&remote=remote&employment_type=internship'

# re-run the saved searches
curl -X POST -H 'Content-Type: application/json' http://127.0.0.1:8080/api/refresh

# mark one applied
curl -X PATCH http://127.0.0.1:8080/api/jobs/<id> \
     -H 'Content-Type: application/json' -d '{"applied":true,"notes":"referred"}'
```

## Layout

```
src/
  main.cpp         CLI, startup refresh, background timer, signal handling
  app.{hpp,cpp}    Config, route table, refresh orchestration
  db.{hpp,cpp}     SQLite schema, filtered queries, refresh-safe upsert
  job.{hpp,cpp}    Job model, fingerprinting, applied/status invariants
  sources.{hpp,cpp} JobSource interface + LinkedIn / Handshake / Indeed / JSON-LD adapters
  http_server.*    Dependency-free HTTP/1.1 server (thread per connection, Host/Origin policy)
  http_client.*    libcurl wrapper
  html.*           Tolerant HTML + JSON-LD field extraction
  json.*           Minimal JSON parser and serializer
  util.*           Strings, URLs, dates, hashing, file IO
web/
  index.html, styles.css, app.js   The UI
  bookmarklet.js                   Browser-side importer
```

## Adding a source

Implement `JobSource` in `src/sources.cpp` — `name()`, `handles(url)`, and `fetch()` —
and register it in `builtinSources()` ahead of the catch-all JSON-LD source. Return
`blocked = true` (refusal / wall) or `error = true` (anything else) with a message when a
fetch fails, and `partial = true` if a later page fails, so the refresh report stays
honest and stale-posting cleanup never runs on bad data.

## Security

The server has no authentication, so it relies on being reachable only from this machine
and on refusing requests that web pages could forge:

- **Host check.** The `Host` header must be `127.0.0.1:<port>`, `localhost:<port>` or
  `[::1]:<port>` (plus any `--allow-host`). This defeats DNS-rebinding, where a malicious
  site points its own hostname at 127.0.0.1.
- **Origin allowlist.** A request carrying an `Origin` header must be same-origin (the web
  UI), or come from an `https` page on linkedin.com, joinhandshake.com or indeed.com *and*
  be `POST /api/import` (the bookmarklet). Everything else gets 403, so no other site can
  read, edit or delete your list — or inject jobs that AJAP would then apply to.
  No `Access-Control-Allow-Origin: *` is ever sent.
- **JSON only for writes.** Mutating requests without `Content-Type: application/json` get
  415. HTML forms cannot send that type, and cross-origin `fetch` must preflight it.

Clients that send no `Origin` (curl, scripts) are not browsers and are allowed.

## Notes

- The server binds to `127.0.0.1`. Keep it that way unless you add auth; `--host 0.0.0.0`
  exposes your job list to the whole network (and needs `--allow-host <lan-name>:<port>`).
- Ctrl-C / SIGTERM stops accepting connections, lets in-flight requests finish (idle
  clients time out after 15 s), then exits.
- Cookies passed with `--cookie` are session secrets. They stay in memory and are never
  written to the database, but they will show up in your shell history.
- Scraping a board you are signed into is between you and that board's terms of service.
  The bookmarklet only reads what is already on your screen.
