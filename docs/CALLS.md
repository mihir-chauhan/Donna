# FaceTime Audio calls

Donna can answer FaceTime Audio calls and place them. Both directions run on
the same brain as the texts: her system prompt, notes, summary, recent
messages and tools, in one warm Claude session per call.

Calls are optional. If the pieces below are not installed, texts still work and
`python -m donna call-status` lists what is missing.

## How the audio flows

```
FaceTime speaker -> BlackHole 2ch -> Donna Ears helper -> Silero VAD -> whisper-server (small.en)
Claude (streamed, sentence by sentence) -> Kokoro TTS -> BlackHole 16ch -> FaceTime microphone
```

- Two virtual audio devices (BlackHole 2ch and BlackHole 16ch) carry the call.
  While a call is live the system default input and output point at them, then
  go back to what they were (`donna/callaudio.py`, uses `SwitchAudioSource`).
- "Donna Ears.app" is a small Swift helper that owns the microphone permission
  and streams the call audio to Donna over a unix socket. Donna's Python cannot
  hold that permission itself.
- Speech to text is whisper.cpp (`whisper-server`, model `ggml-small.en.bin`),
  voice activity detection is Silero VAD (onnx).
- Text to speech is Kokoro (`kokoro-onnx`). If Kokoro fails to load, Donna
  falls back to the macOS `say` voice.
- Talking over Donna cuts her off (barge-in).
- Everything runs locally. Only the Claude turns leave the Mac.

## Requirements

- macOS with Xcode command line tools (`xcrun swiftc` builds the helper).
- Homebrew packages: `whisper-cpp` (gives `whisper-server` and `whisper-cli`),
  `switchaudio-osx`, `ffmpeg`.
- Python packages from `requirements.txt`: `numpy`, `sounddevice`,
  `kokoro-onnx` (pulls in `onnxruntime`, which the VAD uses too).
- Model files in `data/donna/models/`:
  - `ggml-small.en.bin` (whisper.cpp small English model; voice messages use it too)
  - `silero_vad.onnx`
  - `kokoro-v1.0.onnx` and `voices-v1.0.bin` (from the kokoro-onnx releases)
- BlackHole 2ch and 16ch (installed by `call-setup`, see below).
- Donna's own Apple ID signed in to FaceTime on the Mac, and Accessibility
  permission for the Python Donna runs as (FaceTime is driven through the
  Accessibility API: find the ringing call, press Accept or Decline, hang up).

## One-time setup

Run these at the Mac, in Terminal, from the repo:

```
.venv/bin/python -m donna call-setup    # BlackHole + helper + microphone prompt
.venv/bin/python -m donna call-status   # what is still missing
.venv/bin/python -m donna call-test     # loopback test, no real call
```

`call-setup` does three things:

1. Installs `blackhole-2ch` and `blackhole-16ch` if the devices are not found.
   macOS shows its own admin password dialog.
2. Builds and installs the Donna Ears helper (see below).
3. Shows the macOS prompt that lets "Donna Ears" use the microphone. Click
   Allow. The helper only hears FaceTime's audio, through BlackHole.

`call-test` makes Donna speak a phrase into BlackHole 16ch, records it back
through the Ears helper and checks Whisper heard the words. If it passes, the
audio path works.

### Donna Ears.app

- Source: `donna/ears/` (`main.swift`, `Info.plist`, `build.sh`).
- `build.sh` compiles it with `xcrun swiftc`, embeds the Info.plist, and signs
  it ad hoc. It is built into `~/Library/Application Support/Donna/` and only
  rebuilt when the source changes: an ad-hoc signed app gets a new identity on
  every build, and macOS then forgets the microphone permission.
- It runs as its own launch agent, `<prefix>.ears` (default `com.donna.ears`).
- Installed by `python -m donna call-setup`, or on its own:

  ```
  .venv/bin/python -m donna agents install --only ears
  ```

- If the microphone permission was denied, fix it in System Settings, Privacy &
  Security, Microphone, and run `call-status` again.

## Settings

All in `data/donna/config.json`.

| Key | Default | Meaning |
|---|---|---|
| `facetime_calls` | `true` | Answer incoming FaceTime Audio calls |
| `call_people` | the owner | Person ids Donna answers and may call |
| `call_decline_others` | `true` | Decline calls from anyone not in `call_people` |
| `call_listen_device` | `BlackHole 2ch` | Device FaceTime plays into (Donna hears it) |
| `call_speak_device` | `BlackHole 16ch` | Device FaceTime uses as its microphone (Donna speaks into it) |
| `call_voice` | `af_heart` | Any Kokoro voice id, for example `af_bella` |
| `call_voice_speed` | `1.05` | Speech speed |
| `call_model` | `""` | Claude model for calls; empty means `chat_model` |
| `call_effort` | `low` | Effort level for call turns |
| `call_end_silence_ms` | `550` | Silence that ends an utterance |
| `call_barge_in_secs` | `0.45` | How long you must talk to cut her off |
| `call_idle_secs` | `300` | Hang up after this much silence |
| `call_max_minutes` | `90` | Longest call |
| `call_cpu_shield` | `true` | Move other CPU hogs to efficiency cores during a call |
| `lid_shut_awake` | `true` | Keep the Mac awake with the lid shut (see callguard) |
| `call_audio_check_mins` | `10` | How often to check audio streams still start (0 = never) |

Changing the two device names lets you use other virtual cables, as long as one
is an input FaceTime can play into and the other an output FaceTime can use as
a microphone.

## Who gets answered

Only people in `settings.call_people` get a pickup, and only they get calls
from Donna. The default is the owner from `data/donna/people.json`. Everyone
else is declined (`call_decline_others`). The caller is matched through the
person's Contacts entry and `handles` in people.json.

## During a call

- Every turn is written into the chat history as `(call) ...` rows. At hang-up
  a `(call summary)` row and a line in the `calls` note are added, so a later
  text about the call makes sense to Donna.
- Say "bye" and she hangs up.
- The daemon's `donna-calls` thread polls once a second. A call counts as busy
  for idle restarts, but the hot-deploy gate is held per turn, so deploys still
  land mid-call.
- "Call me" in a text makes her call you right away (a one-off call-back). If
  you ring her and she could not pick up, she calls back too.

## callguard: keeping calls possible with nobody at the Mac

`donna/callguard.py` runs on every pass of the calls thread and right before
Donna dials.

- Stuck audio. A macOS permission pop-up nobody clicks (for example "some app
  would like to access the microphone") stops coreaudiod from starting any
  audio stream. The phone rings, the pickup "connects", then FaceTime times out
  and the call fails about 20 seconds later. Every `call_audio_check_mins`
  and before each call, a subprocess tries to open a stream on the call
  device. If it hangs, Donna presses "Don't Allow" on another app's microphone
  prompt (never her own, "Donna Ears" or python). If audio is still stuck she
  texts the `call_people` that someone needs to be at the Mac. Slow is not
  stuck: that text goes out only after a second check, a minute later and
  given 45 seconds, also gets no stream. Calls are still placed while audio is
  stuck, because a ring that drops on pickup still wakes someone.
- Lid shut. Without an external display, macOS drops a lid-shut Mac into dark
  wake about 10 seconds after every wake, whatever `caffeinate` asserts.
  `hold_lid_awake()` clears the kernel's clamshell-sleep bit itself while the
  Mac is dark, so the Mac stays fully awake. No admin rights are needed. It
  only does this while the Mac is on its charger; on battery a shut lid is left
  to sleep. Set `lid_shut_awake` to `false` to turn it off. `sudo pmset -a
  disablesleep 1` or an open lid do the same for good.
- Orphaned rings. If an escalation ends (a text acks it) while its call is
  being set up, the guard clears the stale "ringing" state so the next
  escalation can dial.

## Important reminders: Donna calls until you ack

A reminder can be flagged important ("remind me 3 hours before the report is
due, it is important"). In `reminders.txt` it carries an `#important` tag:

```
[ ] r5 | due 2026-09-29 08:45 | #important Report is due at 11:45am
```

The tool call is `add_reminder(important=true, lead="3 hours")`: the deadline
is `due` and the reminder fires `lead` before it. When it comes due
(`donna/escalate.py`):

- Donna texts it as usual and says she will call, then places a FaceTime Audio
  call (`open -g facetime-audio://<handle>`, with the "Call" confirm pressed
  through Accessibility). She re-calls every `escalate_every_mins` (4) after
  each unanswered ring until you pick up or ack.
- Safety stop: `escalate_max_hours` (3) after the first call she texts that she
  stopped. `0` means never stop. `escalate_max_calls` above 0 adds a count cap.
- Pick up: she says the reminder and stays on the line as normal Donna. The
  reminder is tagged `#acked`.
- Text an ack while it is live ("ack", "got it", "ok", "on it", "stop calling",
  "done"): calls stop before the brain turn, a ringing call is hung up, and she
  confirms in one line. "done" also marks the reminder done. Other wording goes
  through the `ack_reminder` tool. `complete_reminder`, `snooze_reminder`, or
  editing the file (`#acked`, `[x]`) stop it too.
- Voicemail is not a pickup (`donna/voicemail.py`). If the first thing a call
  Donna placed hears is a voicemail greeting, she hangs up, takes the ack back,
  and keeps calling as after any unanswered call.
- Calling Donna while she is escalating counts: she opens with the reminder.
- Quiet hours hold the calls until they end, unless `escalate_in_quiet_hours`.
  The exception is a reminder whose own time falls inside quiet hours (a 6am
  wake-up): you picked that hour on purpose, so it rings then. See
  [QUIET_HOURS.md](QUIET_HOURS.md).
- State survives restarts (`escalations` in the person's `donna.db`). Every step
  is logged to `data/donna/logs/escalations.log`. The first outgoing call card
  is dumped to `logs/facetime-out-ax.txt` to help debug Accessibility changes.

| Key | Default | Meaning |
|---|---|---|
| `escalate_calls` | `true` | Master switch |
| `escalate_dry_run` | `false` | Log "would call", never touch FaceTime |
| `escalate_every_mins` | `4` | Gap between rings |
| `escalate_max_calls` | `0` | Cap on number of calls (0 = none) |
| `escalate_max_hours` | `3` | Stop this long after the first call (0 = never) |
| `escalate_in_quiet_hours` | `false` | Allow calls during quiet hours |
| `escalate_handle` | `""` | Number or Apple ID to call; empty means the person's Messages handle |

## Wake checks

A wake check uses the same loop to find out whether you overslept. On the
rule's `days` at `at` (local time in `quiet_tz`), if the person has not reached
Donna since `since` that day (text, AJAP reply, sign-in code, voice memo or
call), she texts and calls until they pick up or text anything. The rule's
`until` ends it early; otherwise the safety stop applies. A plain text stops
the calls and still gets a normal answer.

`wake_checks` is empty by default. Example in `config.json`:

```json
"wake_checks": [
  {"name": "class", "person": "alex", "days": ["mon", "wed", "fri"],
   "at": "12:30", "since": "09:00",
   "text": "Haven't heard from you since 9am and class is at 1:30."}
]
```

## Workout calls

Optional, off by default (`workout_calls: false`; Donna also has a
`workout_calls` tool to switch it on, off, or change the style). Before each
session on a training calendar, Donna texts and FaceTimes like a wake check.
Any text or a pickup stops it, and it ends `workout_call_until_mins` after the
session starts.

- The calendar is a separate Outlook calendar named `workout_calendar`
  (default `Training`) on the person's Outlook account. Put sessions on it as
  ordinary events; events whose title starts with "Optional:" are skipped
  (`workout_skip_optional`). Days with no session have nothing to call about.
- Calls go out `workout_call_lead_mins` (30) before a session. Sessions that
  start before `workout_morning_before` (09:30) get a wake-up call
  `workout_wake_lead_mins` ahead, and those may ring during quiet hours.
- Call style, `workout_call_style`: `drill` (tough-love drill sergeant, funny,
  never insulting), `calm` (warm, explains why the session matters and how long
  it is), or `alternate` (the default: day by day from `workout_style_start`,
  starting with drill). `workout_style_by_day` maps a `YYYY-MM-DD` date to a
  style to override one day. Each day's style is logged so Donna can ask which
  you liked.
- `workout_call_person` is the person id to call (empty means the owner).
  `workout_race_date` and `workout_race_name` optionally name a goal event she
  can mention.

## Voicemail and call-backs

- Calls Donna places that reach voicemail are detected and treated as unanswered
  (see above).
- A missed call from someone in `call_people` is returned as a call-back, and
  "call me" in a text does the same, ignoring quiet hours. A call-back keeps
  trying for about 9 minutes (a ring every 4) and then stops.

## Troubleshooting

- `call-status` says the helper is not running: `python -m donna agents install
  --only ears`, then `call-status`.
- The phone rings, Donna "answers", then the call drops after about 20 seconds:
  audio is stuck. Look for an unclicked microphone prompt on the Mac; callguard
  tries to dismiss it. Check `data/donna/logs/` for what it did.
- Nothing is heard on the call: check that `call_listen_device` and
  `call_speak_device` match the device names in Audio MIDI Setup, and that the
  microphone permission for Donna Ears is Allow.
- Accessibility changes between macOS versions can break the FaceTime card
  parsing. The first card Donna sees is dumped to
  `data/donna/logs/facetime-ax.txt`; attach it to an issue.
