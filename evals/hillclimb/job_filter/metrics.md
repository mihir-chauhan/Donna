# job_filter metrics

Each case is one listing run through `ajap.filters.matches(listing, cfg, profile)`
with the filter settings pinned in `evals/cases/job_filter.json` (an example filter config). Labels say what Alex wants, written by hand.

- **correct**: the filter's queue/skip decision equals the label.
- **false_queue**: a listing that should be skipped was queued (wasted application).
- **false_skip**: a listing that should be queued was skipped (missed opportunity).

`summary.json` adds precision / recall (on "queue") and specificity (on "skip").
