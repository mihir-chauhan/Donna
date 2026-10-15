# AJAP evals

A small, runnable eval suite that measures what AJAP can do, laid out so the
`evals` skill (`~/.claude/skills/evals`, from Anthropic's claude-api
`shared/evals` guides) can hill-climb against it: tune a prompt, or cut cost
while holding quality.

| flow | what it measures | entry point | grading | cost |
|---|---|---|---|---|
| `job_filter` | queue the listings Alex wants, skip the rest (38 hand-labelled listings) | `ajap.filters.matches` | label match; precision / recall / specificity in summary.json | $0 |
| `form_fill` | fields filled correctly on 4 mock ATS forms (69 fields) | `bakeoff/fillbench` `det` arm: AutofillAgent + fieldmap + content.js in headless Chrome | DOM read-back vs `bakeoff/profile.py` EXPECT | $0 (`--arm det_ai`: Claude on, paid) |
| `answers` | Claude-written answers to leftover form questions (26 questions) | `ajap.localai.LocalAnswerer.answer` via `claude -p` | options/abstain/facts programmatic; free text by an Opus judge | ~$0.45 per rep (list-price equivalent, billed to the Claude plan) |

The fake applicant (Avery Chen, `bakeoff/profile.py`) is used everywhere: no
personal data in cases, traces or results.

```bash
.venv/bin/python -m evals.run job_filter
.venv/bin/python -m evals.run form_fill --reps 2
.venv/bin/python -m evals.run answers --reps 2
.venv/bin/python -m evals.run answers --variant v2 --effort low --reps 2
.venv/bin/python -m evals.run status
```

`form_fill` needs a separate venv for the bench (websocket-client):
`uv venv -p 3.12 ~/.cache/ajap-evals/bench-venv && uv pip install -p ~/.cache/ajap-evals/bench-venv/bin/python -r requirements.txt websocket-client 'httpx[http2]' requests pypdf`.

## Layout and rules

`evals/hillclimb/<flow>/` holds `_state.json` (metrics, split, harness sha),
`metrics.md`, `narrative.md`, and one directory per variant (`baseline`, `v1`,
...; other names are ignored by the report) with `results.jsonl` (one row per
case and rep, written as it finishes), `errors.jsonl` (timeouts, serving and
harness failures: never scored, re-run on resume), `summary.json`, `run.json`
(git commit, CLI version, model, effort) and `traces/` (git-ignored).
`report.html` is rebuilt after each run by the skill's lite report builder.

- **Resume** is idempotent at (case, rep): rerun the same command after a crash.
- **Harness gate**: the runner refuses to run after `evals/*.py`, the case
  files or the files in `_state.json` `harness_paths` changed, until the eval
  owner reruns with `--approve-harness`. A hillclimb round never passes it.
- **Served model check**: a reply from a different model than requested is an
  error, not a score. The judge may not be the model under test's family.
- **Budget**: paid flows run `donna budget check --priority background` first.
- **Model calls** go through `evals/claude_cli.py`, which runs AJAP's own
  `claudecode.text_command` with `--output-format json` so each row records the
  served model, usage, stop reason and the CLI's `total_cost_usd`.
