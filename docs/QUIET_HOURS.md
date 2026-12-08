# Quiet hours and the morning summary

Donna works overnight but does not text anyone while they sleep. Texts she
would have sent are queued and delivered with the morning summary.

This applies per person: each person has their own queue in their own
`donna.db`, and nothing crosses between people.

## Quiet hours

Code: `donna/quiet.py`.

- Between `quiet_start_hour` and `quiet_end_hour` (local time in `quiet_tz`, the
  window may wrap midnight), Donna sends no texts. Tasks, AJAP runs and research
  keep working.
- Everything that would have been sent is queued: task updates, reminders,
  approval requests, sign-in prompts, files, and AJAP's own texts (through a
  hold hook the daemon installs into `ajap.imessage`). AJAP's questions wait for
  morning.
- The one exception is when the person texts first. For `quiet_awake_secs`
  after their last message, Donna answers as usual.
- Important-reminder calls are held too, unless `escalate_in_quiet_hours` is
  on or the reminder's own time falls inside the window (a 6am wake-up). See
  [CALLS.md](CALLS.md).
- Setting `quiet_start_hour` equal to `quiet_end_hour` turns the window off.

| Key | Default | Meaning |
|---|---|---|
| `quiet_hours` | `true` | Master switch |
| `quiet_start_hour` | `0` | First hour (0-23) of the window |
| `quiet_end_hour` | `8` | Hour the window ends (exclusive) |
| `quiet_tz` | `America/New_York` | IANA time zone; `python -m donna onboard` sets it |
| `quiet_awake_secs` | `1800` | How long after their last text she may answer |

## The morning summary

Code: `donna/morning.py`, with the timing in `donna/daemon.py`.

Once a day, at `daily_brief_hour` in `quiet_tz` (after quiet hours end), Donna
texts one summary per person, plus a PDF if it runs long. It is built from that
person's own data only. It covers:

- important new email
- today's calendar
- due dates
- overnight work: tasks finished, still going or waiting, and AJAP
  submissions and what is pending
- anything waiting on the person

After the summary, held files are sent, then AJAP's held texts verbatim (they
carry reply codes; long ones go out as a PDF).

If Donna was down at the summary hour, it is still sent until
`daily_brief_latest_hour`. After that, the held items are passed on without a
summary.

| Key | Default | Meaning |
|---|---|---|
| `daily_brief` | `true` | Send the morning summary |
| `daily_brief_hour` | `8` | Hour it goes out |
| `daily_brief_latest_hour` | `12` | Stop trying to send it from this hour on |

### The proactive briefing

For the owner, the summary uses the briefing the proactive loop prepared at
7:40 when one exists (`python -m donna proactive brief`; see
[PROACTIVE.md](PROACTIVE.md)). That is a plain-text message plus a detailed PDF
written by one model call from the night's journal and live checks. If a
briefing is still being built, the daemon waits up to 10 minutes for it. If
there is none, it runs the ordinary summary turn described above. Everyone other
than the owner always gets the ordinary summary.

## Changing the settings

Edit `data/donna/config.json` (only the keys you want to change; the rest keep
the code's defaults). Examples:

```json
{"quiet_start_hour": 23, "quiet_end_hour": 7, "quiet_tz": "America/New_York",
 "daily_brief_hour": 7}
```

The running daemon reads `config.json` at start and after a hot deploy, so
restart it to apply a change right away:
`launchctl kickstart -k gui/$(id -u)/<prefix>.daemon` (default prefix `com.donna`).
To turn everything off, set `quiet_hours` and `daily_brief` to `false`; texts
then go out whenever they are produced.
