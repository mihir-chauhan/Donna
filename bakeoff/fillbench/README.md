# fillbench: AJAP's filler vs. jev-ultrafast

Measures form fillers on AJAP's local mock ATS (`tests/mock_ats`): wall time
and field accuracy against the fake applicant in `bakeoff/profile.py`. Nothing
here touches a real employer, and no arm can submit: AJAP's engine never does,
the benchmark's bridge refuses the `submit` command, and the jev arm's clicks
go through `ajap.flow.classify` first.

| arm | what runs |
|---|---|
| `det` | `ajap.deterministic.AutofillAgent` + `ajap.fieldmap` + `extension/content.js`, Claude answers off |
| `det_ai` | the same with the Claude leftovers pass on: what AJAP does live |
| `jev` | [browser-use/jev-ultrafast](https://github.com/browser-use/jev-ultrafast), its own loop, unmodified |
| `det_jev` | `det`, with TypeSafe's Jev answering leftover questions (`jevanswer.py`) |
| `det_jev_ai` | `det_jev`, and Claude for essays and whatever Jev is unsure of |
| `jev_oracle` | jev's loop driven by a policy that knows the answers: the loop's floor |

The AJAP arms run the shipping engine, planner and page script; only the
transport differs (`detbridge.py` carries the extension's messages over
DevTools to a headless tab instead of through the installed extension).

## Running it

Its dependencies are kept out of AJAP's own environment:

    uv venv -p 3.12 /tmp/fillbench-venv
    uv pip install -p /tmp/fillbench-venv/bin/python websocket-client 'httpx[http2]' \
        requests pypdf git+https://github.com/browser-use/jev-ultrafast
    /tmp/fillbench-venv/bin/python -m bakeoff.fillbench.run \
        --arms det,det_ai --forms gh,ashby,workday,hard --reps 3
    /tmp/fillbench-venv/bin/python bakeoff/fillbench/report.py

The Jev arms need `TYPESAFE_API_KEY`. Keep it in a file outside the repo and
pass `--env-file`; it is read into the process and written nowhere. With
`TEXT_MODEL_API_KEY` also set, the `jev` arm types what upstream's small text
model writes; without it, a second Jev question picks one of the applicant's
facts for the field.

## Reading the numbers

- The arms are not handed identical facts. The AJAP arms get the applicant as
  AJAP's own `profile.json` (`applicant.PROFILE_JSON`); the Jev arms get the
  whole scoring fact sheet (`bakeoff/profile.py`'s `PROFILE`, which also holds
  e.g. the preferred office and a saved "why interested" line) plus
  `jevarm.EXTRA_FACTS`. In the 2026-10-07 run this shows in one place: on
  `hard`, jev-ultrafast alone got `contact` right (4/10 against 3/10) by
  pressing an icon-only button, and "preferred contact method: Email" is a
  fact only the Jev arms were given. Everywhere else the Claude arm matched or
  beat the Jev arms.
- Every recorded `jev` run typed values through the fact-choice path, not
  upstream's text model (no `TEXT_MODEL_API_KEY` was available). `results.md`
  says which path produced its `jev` rows.
- `jev_oracle` is scripted for the `gh` form only.
- `det_ai` and `det_jev_ai` call the real `claude -p` and do not check
  `donna budget` first; they are meant to be run by hand.
- A run writes the fake resume to `bakeoff/assets/` (git-ignored).

`results.jsonl` holds every run; `results.md` is the table. Findings and the
recommendation from the 2026-10-07 run are in the PR that added this folder.
