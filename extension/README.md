# AJAP Autofill extension

Deterministically fills the parts of a job application that don't need
judgment, then reports what's left so the Claude agent only works on the hard
bits. Cuts both the time and the token cost of an application, and makes
dropdown choices exact instead of probabilistic.

## Install (one time)

1. Chrome → `chrome://extensions`
2. Turn on **Developer mode** (top right)
3. **Load unpacked** → select this `extension/` folder

That's it. It only ever talks to `http://127.0.0.1:<port>`, which is AJAP
running on your own machine — if AJAP isn't running, or has no job armed, the
extension does nothing at all. The port (default 38765, "Bridge port" in
Settings) is written by AJAP to `bridge_port.json` in this folder each time it
starts, and the extension reads it from there.

## Why an extension rather than remote debugging

Since Chrome 136, `--remote-debugging-port` is ignored unless paired with a
non-default `--user-data-dir`. Driving the DOM over the DevTools Protocol would
therefore mean a throwaway Chrome profile, losing the logged-in sessions and
lower bot-detection that are the reason AJAP uses your real Chrome. An
extension runs inside your real profile.

## How it works

```
AJAP arms a job  ──▶  bridge (127.0.0.1:<port>)
                            ▲   │ actions
                     fields │   ▼
                      content.js fills the DOM
                            │
                            ▼ report: filled + unfilled
                      AJAP handles what's left over the command
                      channel (read_form, fill_field, fill_login,
                      attach_file, page_state, ...)
```

**Nothing is submitted without authorization.** `content.js` (isolated world)
and `guard_main.js` (the page's own world) block every form submission that is
not downstream of a real human click. The one exception is AJAP's `submit`
command, which the bridge only forwards for an application you approved (or
that auto mode judged fully confident); it lets exactly one submission through
and the guard re-arms.

**The job's tab keeps drawing while hidden.** AJAP works in a window behind
yours, often on a Mac with its lid shut, and Chrome gives a hidden page no
animation frames and no intersection/resize callbacks — so careers sites that
draw themselves with those never showed their Apply button or their form
(Climatek, TicketNest, ClipCast, 2026-09-30). `awake_main.js` (page world) gives the
job's tab those things back and tells the page it is visible; `content.js`
decides which tab that is and keeps the beat. No other page is touched.
It also follows, in the job's own tab, a new tab the page tries to open when
AJAP presses Apply (`window.open`) and Chrome's pop-up blocker refuses because
the click is not a person's.
`scripts/live_walk.py --hidden` dry-runs a real posting as a hidden tab.

All the judgment lives in Python (`ajap/fieldmap.py`) so it's unit-tested
without a browser; `content.js` is deliberately just a pair of hands. A field is
only filled when the mapping is unambiguous — a dropdown option must match
*exactly* after normalization, because a near-miss is how you apply to the wrong
university campus.

## Debugging

- Service worker log: `chrome://extensions` → AJAP Autofill → "service worker"
- Page log: DevTools console on the application tab
- Bridge health: `curl http://127.0.0.1:38765/health` (or your configured port)
