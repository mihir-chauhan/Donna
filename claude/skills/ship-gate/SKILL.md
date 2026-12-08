---
name: ship-gate
description: >-
  Dev -> independent QA -> reviewer gate before any code change ships. Use
  before `python -m donna deploy` (deploy refuses without a passed gate), before
  merging/pushing a PR to any repo of yours that runs in production (Donna,
  deployed sites, bots), or when asked to "review
  this", "QA this", "check it before it goes live", "is this ready to ship".
  Spawns the qa-tester and ship-reviewer agents in parallel on the committed
  branch; a script, not you, decides pass/block from their verdict lines.
---

# ship-gate: the builder never grades its own work

Team pattern: you are the dev. `qa-tester` (runs it) and `ship-reviewer`
(reads it, can block) are independent agents with fresh context. The gate
script `donna/shipgate.py` (in your Donna checkout) parses their verdicts and records an
approval keyed on the exact diff; `donna deploy` checks it. Pattern: pinned-worktree review,
issues on FAIL, human gate plus
MIT pstack "prove it works" / "lead judgment" ideas (Lauren Tan, cursor/plugins).

## Steps

1. Finish and COMMIT the change on its branch (worktree), tests green locally.
2. Write the intent in 2-4 sentences: what should now be true, for whom,
   and what must not change. Name the files touched and how to exercise the
   feature (command, URL, function).
3. Pin the commit in a disposable worktree (the
   judges work on a frozen copy, so nothing you type changes what they see):
   `.venv/bin/python -m donna gate pin` -> prints `PINNED <sha> at <path>`
   (outside the Donna checkout: `python3 <donna-checkout>/donna/shipgate.py pin --repo .`).
   Also `TMP=$(mktemp -d)`.
4. In ONE message, spawn both agents (foreground, parallel), giving each the
   PINNED path as the repo to test/review, the base (origin/main), the intent
   and how to run it, and telling each to ALSO write its complete final reply
   verbatim to `$TMP/qa.txt` / `$TMP/review.txt`:
   - `Agent(subagent_type="qa-tester", ...)`
   - `Agent(subagent_type="ship-reviewer", ...)`
   Don't paste your opinion of the change; give facts. Don't tell them it works.
5. From your worktree:
   `.venv/bin/python -m donna gate record --head <sha> --file-issues --qa $TMP/qa.txt --review $TMP/review.txt`
   then `.venv/bin/python -m donna gate unpin <path>`.
   `--head` refuses if you committed after pinning; `--file-issues` opens a
   GitHub issue for a block, and the next passing gate closes it.
6. BLOCKED -> fix every [FAIL] / [Critical] / [Important] (or, if a finding is
   wrong, say why in the commit message), commit, and go back to step 3 with
   fresh agents. Max 3 rounds; after that stop and ask the owner (ask_person) with
   the open findings in one short question.
7. PASSED but the change touches the safety machinery (the gate, deploy, the
   spend/send approval classifier, .githooks/; `record` tells you): ask the owner
   with ask_person in one line what changes and why, and only if he says yes
   run `.venv/bin/python -m donna gate human --ok "<owner, when, their words>"`.
   Never record a yes he didn't give.
8. Ship (`.venv/bin/python -m donna deploy`, or push/merge). Put the gate
   result in your final summary ("QA passed, reviewer approved").

## Rules

- Never edit the agents' replies or write a verdict yourself; the record must
  come from their real output. A missing verdict line = blocked; re-run.
- A new commit after the gate needs a new gate (approval is keyed on the diff).
- `donna deploy --skip-gate "reason"` only for emergencies (prod broken, the owner
  waiting); the reason is written into the PR. Tell the owner you skipped it.
- Tiny doc-only or test-only changes still go through the gate, but you may
  tell the QA agent to only run the suite.
- For non-code deliverables (a report, a DJ mix, an essay) use the same idea
  with a critic subagent, but don't call the gate script.
- If `qa-tester` / `ship-reviewer` aren't registered in your session (some
  Donna task kinds load no user settings), spawn `general-purpose` agents and
  paste the body of claude/agents/qa-tester.md / ship-reviewer.md (copied to ~/.claude/agents/) as the
  first part of each prompt.
