# form_fill metrics

One case = one field on one mock ATS form (`gh` Greenhouse-style, `ashby`,
`workday` 5-step wizard, `hard` odd widgets), filled by AJAP's real engine in
headless Chrome and read back from the DOM (bakeoff/fillbench, `det` arm unless
`--arm det_ai`). Ground truth: `bakeoff/profile.py` EXPECT.

- **correct** (headline): the field holds the expected value.
- **wrong** (lower is better): the field holds a different value. Worse than
  empty: a wrong answer gets sent, an empty one gets caught in review.
- **missing**: left empty; AJAP leaves what it cannot prove for the human.

Tags: form, then `required` / `optional`. `summary.json` adds per-form accuracy,
required misses and whether anything was submitted (must be 0).
