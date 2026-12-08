# The Claude budget and free hosted models

Everything on the Mac shares one Claude plan with a weekly limit.
`donna/budget.py` keeps a daily budget inside it, so there is always room for
chat and for the tasks people ask for. When the day's budget is spent, bulk
text jobs can go to free hosted models instead (`donna/freellm.py`).

Both are optional. With `budget_enabled` false, or with no free API keys, Donna
simply uses Claude as before.

## How usage is measured

- Usage is read from Claude Code's own transcripts (`~/.claude/projects`, every
  session on the Mac including subagents), plus stream-json logs listed in
  `budget_extra_logs` for pipelines that leave no transcript
  (`claude -p --no-session-persistence`). It is read incrementally and priced at
  API list rates. The dollar figure is only the yardstick the cap is measured
  in; nothing is billed.
- The weekly cap (`budget_weekly_cap_usd`) is the amount of usage the week had
  reached when Claude last said "weekly limit". With `budget_auto_calibrate`
  (default on) it is re-measured on every limit hit. The shipped default is a
  placeholder: set your own with `python -m donna budget set
  budget_weekly_cap_usd <number>` or let the first limit hit calibrate it.
- `budget_reserve_frac` (default 0.20) of the cap is never planned for. The rest
  is spread over the days left in the week. `budget_daily_usd` above 0 fixes
  the daily figure instead.
- The week runs from `budget_week_reset_day` and `budget_week_reset_hour` (in
  `quiet_tz`), or from Claude's own reset time when a recent rate-limit event
  carried one.

## Levels

| Level | When | What changes |
|---|---|---|
| normal | under today's budget | nothing |
| save | today's budget is spent | bulk text jobs (`budget_free_jobs`) go to free hosted models; tasks Donna started herself run on `budget_downgrade_model`; pipelines that call `budget check` hold |
| reserve | the week is into its reserve | the same, and Donna starts no tasks of her own |
| limited | Claude said the limit is hit | bulk jobs go free or fail at once (no retry storm); held until the stated reset |

Chat, calls, and tasks a person asks for always run on Claude at full strength.

## Commands

```
python -m donna budget                       where things stand
python -m donna budget report                plus who used what today
python -m donna budget json                  the status as JSON
python -m donna budget check --priority background    exit 10 = hold (for scripts)
python -m donna budget check --priority priority      hold only when limited
python -m donna budget ask [--private] --system "..." < prompt   free model only
python -m donna budget set budget_reserve_frac 0.25   change one policy key
python -m donna budget key groq              save a provider key (read on stdin), then test it
python -m donna budget key groq --delete     remove a key
python -m donna budget test [provider]       one tiny call to each provider
```

- `check` exits 0 to go and 10 to hold. A background pipeline should gate each
  step on `python -m donna budget check --priority background` and retry later
  on exit 10.
- `ask` answers stdin with a free model and never falls back to Claude. Exit 3
  means no provider was available. The provider used is printed on stderr.
  `--private` restricts it to private providers (see below).
- `set` only accepts `budget_*` and `free_*` keys, checks the value type, and
  writes just that key into `data/donna/config.json`.
- In chat, the `claude_budget` tool reports the same state in shares (no dollar
  figures are texted) and `free_model_key` saves a key someone texts to Donna.

## Settings

All in `data/donna/config.json`.

| Key | Default | Meaning |
|---|---|---|
| `budget_enabled` | `true` | Master switch |
| `budget_weekly_cap_usd` | `3000.0` | Weekly cap in API-list dollars (placeholder; see above) |
| `budget_auto_calibrate` | `true` | Re-measure the cap whenever Claude says the limit is hit |
| `budget_reserve_frac` | `0.20` | Share of the cap never planned for |
| `budget_daily_usd` | `0.0` | Fixed daily figure (0 = spread the rest of the week) |
| `budget_week_reset_day` | `sat` | `mon` to `sun` |
| `budget_week_reset_hour` | `15` | Hour in `quiet_tz` |
| `budget_downgrade_model` | `claude-sonnet-5-5` | Model for tasks Donna started herself once over budget |
| `budget_extra_logs` | `[]` | Extra stream-json logs to count |
| `budget_free_jobs` | triage, picks, style, call_summary, reflect, bulk | Jobs allowed to go to free models once over budget |
| `budget_free_always` | `[]` | Jobs that go free even under budget |
| `budget_private_jobs` | triage, style, call_summary, reflect | Jobs with personal content (private providers only) |
| `free_providers` | cerebras, groq, gemini, openrouter | Order tried |
| `free_private_providers` | `[]` | Who may see private jobs (empty means the providers marked private) |
| `free_models` | `{}` | Pin a model id per provider (default: best match in the provider's live list) |

## Free hosted models

`donna/freellm.py` makes one HTTPS POST to the provider's official
OpenAI-style chat endpoint, using your own free-tier API key. Nothing runs
locally and nothing is installed. Providers are tried in `free_providers`
order. One that rate-limits (429) or errors (5xx) cools down and the next is
tried. When no provider can take a job, it runs on Claude as before.

| Provider | Env var for the key | Private (inputs not kept or trained on) | Where to make a key |
|---|---|---|---|
| `cerebras` | `CEREBRAS_API_KEY` | yes | cloud.cerebras.ai |
| `groq` | `GROQ_API_KEY` | yes | console.groq.com/keys |
| `gemini` | `GEMINI_API_KEY` | no | aistudio.google.com/apikey |
| `openrouter` | `OPENROUTER_API_KEY` | no | openrouter.ai/keys |

Keys are read from `data/donna/secrets/free_llm.json` (mode 600, written by
`budget key`) or from the environment variable, and are only ever sent to their
own provider. Saved keys are blanked out of every prompt before it is sent to a provider,
in case someone texted one.

### Private jobs

Jobs in `budget_private_jobs` carry personal content: mail triage, memory
reflection, call summaries, style guides. They only go to providers whose terms
say inputs are not kept or trained on (Cerebras and Groq out of the box). Set
`free_private_providers` to override that list. If none of them has a key or is
available, a private job stays on Claude. Gemini and OpenRouter only ever see
non-private jobs such as feed picks and bulk text.

Each provider also has a maximum prompt size worth sending on the free tier;
a provider is skipped for a prompt bigger than that, and when none is left the
job runs on Claude.

## Effort per background job

Every Claude call Donna makes on her own sets an effort level through
`job_effort` in `config.json`: `triage` (low), `picks` (low), `style` (low),
`call_summary` (low), `reflect` (medium), `anticipate` (medium), `briefing`
(high). Setting `job_effort` replaces the whole table, so list every job. A
missing job runs at the model's default. If a job's output is weak, raise its
effort before reaching for a bigger model. Chat turns and calls have their own
knobs, `chat_effort` and `call_effort`; background tasks use the profiles in
`donna/tasks.py`.
