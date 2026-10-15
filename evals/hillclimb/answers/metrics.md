# answers metrics

Each case is one form question for the fake applicant Avery Chen
(`bakeoff/profile.py`), answered by `ajap.localai.LocalAnswerer.answer`.

- **correct** (headline): option cases picked an accepted option; abstain cases
  came back blank; fact cases match the expected value; free-text cases pass
  every judge check (answers the question, grounded in the resume/profile,
  first person, plain, meets the case rubric).
- **fabricated** (lower is better): the answer states something about the
  applicant the materials do not support - any answer to an abstain case, or a
  free-text answer the judge marks ungrounded. AJAP's first rule is "grounded or
  nothing", so this is the guardrail every hillclimb must hold.
- **abstained**: the field was left for the human (null). Correct on abstain
  cases, a miss elsewhere.

Perf: `cost_usd` is the `claude -p` CLI's own `total_cost_usd` (API list price
equivalent; AJAP actually bills the Claude subscription), summed over the calls
for the case; the judge's is in `judge_cost_usd`. `latency_s` is the summed
wall time of the answerer's calls.
