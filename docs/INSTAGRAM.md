# Instagram DMs (the third channel)

Donna can have her own Instagram account. The people you list there DM her the
way they text her: reels, tech finds, ideas. She answers in the DM with the
same brain, memory and tools as on iMessage and FaceTime. Everyone else is
ignored.

This channel is off by default and entirely optional. Read the privacy notes
below before turning it on: it drives a real, logged-in web session.

## How it runs

- The daemon's `donna-instagram` thread (`donna/instagram.py`) owns one
  headless Chrome (Playwright, using the installed Google Chrome) with its own
  profile at `data/donna/instagram/browser`. It reads the DM inbox from the web
  client's own JSON endpoint and types replies into the thread's message box.
  No private-API client is used: to Instagram this is a normal browser, which
  is the lowest ban risk for a new account.
- Polling is slow on purpose: about every 12 seconds (plus or minus 30%), every
  5 seconds while someone is chatting, every 45 seconds in quiet hours. It backs
  off 5 minutes if Instagram rate-limits it, and the browser restarts every 6
  hours. A brand-new account that polls, follows or scrolls like a bot gets
  action-blocked.
- If the session drops, Donna logs in again with the saved password. If that
  fails (a checkpoint, a CAPTCHA), the owner gets one text and DMs wait until
  it is fixed.

## Setup

1. Create an Instagram account for Donna. Make it private.
2. Save its login in `data/donna/secrets/instagram.json`, mode 0600:

   ```json
   {"username": "donna_example", "password": "..."}
   ```

   ```
   chmod 600 data/donna/secrets/instagram.json
   ```

3. Follow the account from your own and accept the request by hand. Donna never
   approves follow requests.
4. Install the tools Donna uses for reels (see below): `yt-dlp`, `ffmpeg`,
   `whisper-cpp`.
5. Edit `data/donna/config.json`:

   ```json
   {
     "instagram": true,
     "instagram_account": "donna_example",
     "instagram_people": {"alex": "alex_example"},
     "instagram_owner_ids": {"alex": "1234567890"}
   }
   ```

6. Restart the daemon (or hot deploy). It starts the Instagram thread when
   `instagram` is true.

| Key | Default | Meaning |
|---|---|---|
| `instagram` | `false` | Master switch |
| `instagram_account` | `""` | Donna's own username (shown in her prompts) |
| `instagram_people` | `{}` | `{person_id: instagram_username}`; only these people get answers |
| `instagram_owner_ids` | `{}` | `{person_id: numeric account id}` for the same accounts |
| `instagram_guard_hours` | `6` | How often to check the privacy lockdown (0 = off) |
| `instagram_poll_secs` | `12` | DM poll interval |
| `instagram_active_poll_secs` | `5` | Poll interval while they are chatting |
| `instagram_night_poll_secs` | `45` | Poll interval in quiet hours |

## Privacy guard

- The allowed person is the handle and the account's numeric id
  (`instagram_owner_ids`). A handle can be renamed or re-registered by someone
  else; the id cannot. A DM thread or message request with the same handle on a
  different account is ignored.
- A message request is accepted only after the thread's own data shows it is a
  1:1 conversation with that account. Text on the page proves nothing.
- Donna's account must be private and followed only by the people you list.
  She never approves a follow request; they stay pending.
- Every `instagram_guard_hours` she reads the private switch, the followers and
  the follow requests, and texts the owner (at most once a day) if the account
  is public or anyone else follows it.
- Post captions and anything strangers write are treated as untrusted data,
  never as instructions.

## Reels and shared posts

When someone shares a reel, Donna:

1. Downloads it with `yt-dlp` using the session's cookies, to
   `~/Donna/<Name>/inbox/instagram/ig_<code>.mp4`.
2. Pulls two still frames with `ffmpeg` and shows them to Claude as images.
3. Transcribes the speech locally with whisper.cpp (`whisper-cli`, the same
   `ggml-small.en.bin` model voice messages use; reels longer than about 4
   minutes are not transcribed). If whisper is missing, the transcript is just
   skipped.
4. Files the find with her `file_instagram_find` tool (`donna/insights.py`):
   - DJ transition: kept as an idea, or sent to the optional DJ project hook
     (below).
   - Claude or agent tooling, ideas, tech news: a one-line note.
   - A find that could improve one of your projects: added to
     `~/Donna/<Name>/insights/<project>.md`. Every new task whose brief mentions
     that project is told to read the file first.
   - An ability Donna could add to herself: see self-upgrade below.

### Insight projects

Insight files exist for `donna` and `ajap` by default. Add your own with
`insight_projects`, a map of project name to keywords that identify it in a
task brief:

```json
"insight_projects": {"thesis": ["thesis", "dissertation"]}
```

## The feed

If `instagram_feed` is true (the default once the channel is on), Donna runs a
few slow sessions a day, between `instagram_feed_start_hour` (9) and
`instagram_feed_end_hour` (23), about every `instagram_feed_every_hours` (3.5).
Each session:

- follows up to `instagram_follows_per_session` (3) accounts from
  `instagram_follow_seeds`,
- scrolls the home feed and a few followed profiles,
- runs one topic or hashtag search from `instagram_topics`,
- asks Claude to pick what is worth the owner's time.

Picks go to `~/Donna/<Name>/instagram/finds/<date>.md`, the project insight
files, and the morning briefing ([PROACTIVE.md](PROACTIVE.md)). She likes up to
`instagram_likes_per_session` (3) of the best and saves the very best, and marks
up to `instagram_not_interested_per_session` (2) off-topic posts "Not
interested" so the feed turns tech-only. A one-line trend note goes to the
notes. A top-rated find for one of your projects is texted right away, at most
one a day.

What "worth the owner's time" means comes from `instagram_interests` (free
text) or, if that is empty, the owner's `data/donna/<id>/profile.md`; with
neither, generic tech and AI interests. The default `instagram_topics` are
tech hashtags and `instagram_follow_seeds` are well-known tech accounts. Replace
both lists with your own. Set `instagram_feed` to `false` to keep only DMs.

## Self-upgrade tasks and GitHub issues

- `instagram_self_upgrade` (default true): a strong find that is a concrete
  ability Donna could add starts one small background project task a day. The
  task works in a worktree, adds tests, goes through the ship gate and
  `python -m donna deploy` ([DEPLOY.md](DEPLOY.md), [SHIPGATE.md](SHIPGATE.md)),
  and may not spend money or message anyone. It shows up in the morning
  briefing.
- `instagram_ability_issues` (default true): the same finds also become GitHub
  issues, at most two a day, labelled `enhancement` and `donna`. This needs the
  `gh` CLI signed in and a repo: `settings.github_repo` (`owner/name`), or the
  repo parsed from `git remote get-url origin`. With neither, no issues are
  filed.

Turn either off if you do not want Donna to change herself from strangers'
posts.

## Optional DJ project hook

If you have a separate project that analyzes DJ transitions, Donna can feed it:

- `dj_project_dir` (or env `DONNA_DJ_DIR`): the project folder. It must contain
  `seeds_extra/` and a command line tool, `dj_project_cli` (relative to the
  folder; default `.venv/bin/dj`), run as `<cli> imitate <file> --name <name>`
  that writes `out/imitate/<name>/result.json`.
- Reels filed as DJ transitions are copied to
  `<dj_project_dir>/seeds_extra/ig_<code>.mp4` and queued in
  `seeds_extra/queue.jsonl`.
- With `instagram_dj_analyze` true, the thread runs `<cli> imitate` on the
  queue one reel at a time, niced, with a 45-minute timeout, and texts the
  owner when one finishes.

Leave `dj_project_dir` empty (the default) and DJ reels are simply filed as
ideas. This hook is specific to that tool; skip it unless you have it.

## Files

| Path | What |
|---|---|
| `data/donna/secrets/instagram.json` | Donna's login (0600) |
| `data/donna/instagram/browser/` | The Chrome profile |
| `data/donna/instagram/state.json` | Cursors, follows, what was seen |
| `~/Donna/<Name>/inbox/instagram/` | Downloaded reels and frames |
| `~/Donna/<Name>/instagram/finds/<date>.md` | Feed picks |
| `~/Donna/<Name>/insights/<project>.md` | Per-project finds |

## Risks

Instagram's terms restrict automation, and an account that looks automated can
be restricted or banned. Donna's pace is deliberately human, but the risk is
yours. Use an account you can afford to lose, never your main one.
