# The ship gate

The builder never grades its own work. Before a change ships, an independent QA
run and an independent code review must both pass, and a script, not a model,
decides pass or block from their verdict lines. The script is
`donna/shipgate.py`; `python -m donna deploy` calls it and refuses a branch
without a passed gate.

## What is and is not in this repo

In this repo: the script that parses verdicts, keys approvals to the change, and
blocks deploys.

Not in this repo: the agents that do the QA and the review, and any skill that
orchestrates them. Bring your own. In the original setup these were a
`ship-gate` Claude Code skill and two Claude Code agents named `qa-tester` and
`ship-reviewer`; any tool or agent works as long as its reply prints the exact
verdict lines below.

## The verdict lines

The QA agent's reply must contain a line like this, alone on its line:

```
QA VERDICT: PASS
```

or `QA VERDICT: FAIL`.

The reviewer's reply must contain:

```
REVIEW VERDICT: APPROVE
```

or `REVIEW VERDICT: REQUEST CHANGES`, followed by findings, one per line,
tagged by severity:

```
- [Critical] ...
- [Important] ...
- [Minor] ...
```

Parsing rules (`parse_qa`, `parse_review`):

- A verdict line must stand alone at the start of a line with exactly one value.
  No quotes, no markdown, no echoed "PASS | FAIL" template. Matching is case
  insensitive.
- Only the last verdict line counts.
- `[Critical]` and `[Important]` are blocking. `[Minor]` is not. Only bullet
  lines after the review verdict are counted as findings.
- An `APPROVE` that is followed by a blocking finding is a block.
- `REQUEST CHANGES` with no `[Critical]` or `[Important]` line is not a valid
  verdict and blocks; re-run the review.
- A missing verdict line blocks.

## The workflow

1. Commit the branch.
2. Pin the exact commit in a disposable detached worktree, so the builder cannot
   change what is being judged:

   ```
   python -m donna gate pin          # prints: PINNED <sha> at <path>
   ```

   Run QA and the review inside that path. QA should run the change for real
   (tests, the feature path end to end, a secret scan, a dependency audit). The
   review is read-only.
3. Save each agent's full reply to a file, then record the verdict:

   ```
   python -m donna gate record --qa qa.txt --review review.txt --head <sha> [--file-issues]
   ```

   - `--head SHA` refuses the record if the branch moved since the pin.
   - `--file-issues` opens one GitHub issue with the findings on a block (one
     per commit); the next passing record for the branch closes it. Needs `gh`.
   - Exit status is 0 on pass, 2 on block, 1 on error.
4. Remove the worktree:

   ```
   python -m donna gate unpin <path>
   ```

   `unpin` only removes worktrees that `pin` made.
5. Check any time:

   ```
   python -m donna gate check
   ```

   It prints `OK: ...` or `BLOCKED: ...` for the branch as it is now.
6. Deploy ([DEPLOY.md](DEPLOY.md)).

All subcommands take `--repo` (default the current directory) and `--base`
(default `origin/main`). The script also runs standalone in any repo:
`python3 <repo>/donna/shipgate.py record ...`.

## What an approval is keyed on

The approval belongs to the change itself: the verbatim patch id of
`merge-base(base, HEAD)..HEAD`. Whitespace counts (a re-indent changes Python),
line numbers do not. A clean rebase keeps the same key; any new commit needs a
fresh gate. Records live in the repo's shared git directory
(`<git-common-dir>/donna-ship-gate/`), are never committed, and are shared by
all worktrees of the repo.

## Human sign-off for safety code

Changes to the safety machinery itself also need a person's yes, even after QA
and review pass. These paths (`HUMAN_GATE_PATHS`) are:

- `donna/shipgate.py` (this gate)
- `donna/deploy.py`
- `donna/_task_classifier.py` (the spend and send approval gate)
- `.githooks/` (the secret-blocking hook)

If a change touches any of them, `gate check` and `deploy` block with a message
naming them. Ask the owner, then record the answer:

```
python -m donna gate human --ok "Alex, text 7:05pm: yes, ship the classifier change"
```

The note is required and should say who approved, how and when. The human
sign-off goes on a gate that has already passed; running it before `record`
fails.

## Emergencies

```
python -m donna deploy --skip-gate "reason it cannot wait"
```

skips QA and review. The reason is mandatory and is written into the PR text (or
posted as a comment on an existing PR). It does not skip the tests unless you
also pass `--skip-tests`. Use it rarely; the audit trail is the point.

## Notes

- The gate catches things the author missed because the reviewers did not write
  the code. Give them the diff and the stated intent, not your conclusion.
- The task engine's own approval gate (spend money, send mail to other people)
  is a different mechanism, in [TASKS.md](TASKS.md).
