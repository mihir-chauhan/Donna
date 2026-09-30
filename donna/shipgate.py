"""Ship gate: a change ships only after an independent QA agent and a
reviewer agent both passed it: `python -m donna gate record|check`.

The builder never grades its own work. The ship-gate skill
(~/.claude/skills/ship-gate) spawns the `qa-tester` and `ship-reviewer`
agents on the branch, saves their raw replies to files, and calls
`record`. This script, not a model, decides from their fixed verdict lines:

    QA VERDICT: PASS | FAIL
    REVIEW VERDICT: APPROVE | REQUEST CHANGES
    - [Critical] ... / - [Important] ...     (blocking)   - [Minor] ... (not)

A verdict line must stand alone at the start of a line with exactly one
value (no quotes, markdown or an echoed "PASS | FAIL" template). Only the
LAST such line counts, and a blocking finding after it vetoes an APPROVE.
REQUEST CHANGES with no blocking line is not a verdict and blocks.

The approval is keyed on the change itself (verbatim patch-id of
merge-base..HEAD: whitespace counts, line numbers don't),
so a clean rebase keeps it and any new commit needs a fresh gate. Records
live in the repo's shared git dir (donna-ship-gate/), never committed.
`deploy` refuses a branch without one unless given --skip-gate REASON.

v2 adds a review-loop design seen in a public "software factory" project
(re-implemented, not copied):
  pin       a disposable detached worktree at the exact commit for QA and
            review, so the builder can't change what's being judged;
            `record --head SHA` refuses if the branch moved since.
  issues    `record --file-issues`: a block opens one GitHub issue with the
            findings; the next passing record for the branch closes it.
  human     changes to the safety machinery itself (HUMAN_GATE_PATHS: this
            gate, deploy, the spend/send approval classifier, the secret
            hook) also need the owner's yes: ask them, then `gate human --ok`.

Standalone: `python3 <repo>/donna/shipgate.py record ...` works in any repo.
The ship-gate skill and the two agents are Claude Code config, not part of
this repo: docs/SHIPGATE.md says what they must output.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time

QA_RE = re.compile(r"^QA VERDICT:[ \t]*(PASS|FAIL)[ \t]*$", re.I | re.M)
REVIEW_RE = re.compile(r"^REVIEW VERDICT:[ \t]*(APPROVE|REQUEST CHANGES)[ \t]*$", re.I | re.M)
BLOCKING_RE = re.compile(r"^\s*[-*]\s*\[(Critical|Important)\]", re.I | re.M)


def parse_qa(text: str) -> tuple:
    """(passed, reason) from the qa-tester's reply."""
    found = QA_RE.findall(text or "")
    if not found:
        return False, "QA reply has no 'QA VERDICT: PASS|FAIL' line"
    v = found[-1].upper()
    return v == "PASS", f"QA {v}"


def parse_review(text: str) -> tuple:
    """(approved, reason, blocking findings) from the ship-reviewer's reply."""
    text = text or ""
    marks = list(REVIEW_RE.finditer(text))
    if not marks:
        return False, "review has no 'REVIEW VERDICT:' line", []
    last = marks[-1]
    verdict = last.group(1).upper()
    tail = text[last.end():]
    blocking = [ln.strip() for ln in tail.splitlines() if BLOCKING_RE.match(ln)]
    if verdict == "APPROVE" and not blocking:
        return True, "review APPROVE", []
    if verdict == "APPROVE":
        return False, "review says APPROVE but lists blocking findings", blocking
    if not blocking:
        return False, ("review says REQUEST CHANGES with no [Critical]/[Important] "
                       "line: not a valid verdict, re-run the review"), []
    return False, f"review REQUEST CHANGES ({len(blocking)} blocking)", blocking


def _git(repo: str, *args: str, stdin: bytes | None = None, raw: bool = False):
    """Run git; bytes in and out (diffs may hold any encoding) unless decoded."""
    try:
        done = subprocess.run(["git", *args], cwd=repo, input=stdin,
                              capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"git {' '.join(args[:3])}: {e}")
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: "
                           f"{done.stderr.decode(errors='replace').strip()}")
    return done.stdout if raw else done.stdout.decode(errors="replace")


def change_key(repo: str, base: str = "origin/main", rev: str = "HEAD") -> str | None:
    """Id of a change: verbatim patch-id of merge-base..rev."""
    mb = _git(repo, "merge-base", base, rev).strip()
    diff = _git(repo, "diff", "--binary", "--no-color", "--no-ext-diff",
                "--no-textconv", mb, rev, raw=True)
    if not diff.strip():
        return None
    # --verbatim: whitespace counts (a re-indent changes Python behaviour);
    # line numbers still don't, so a clean rebase keeps the same key.
    out = _git(repo, "patch-id", "--verbatim", stdin=diff).split()
    if not out:
        raise RuntimeError("git patch-id gave no id for a non-empty diff")
    return out[0]


# Changing these changes what protects the owner (the ship gate, deploy, the
# spend/send approval gate, the secret-blocking hook): a person signs off.
HUMAN_GATE_PATHS = ("donna/shipgate.py", "donna/deploy.py",
                    "donna/_task_classifier.py", ".githooks/")


def human_paths(repo: str, base: str = "origin/main", rev: str = "HEAD") -> list:
    mb = _git(repo, "merge-base", base, rev).strip()
    files = _git(repo, "diff", "--name-only", "--no-renames", mb, rev).splitlines()
    return [f for f in files if f.startswith(HUMAN_GATE_PATHS)]


def gate_dir(repo: str, create: bool = False) -> str:
    common = _git(repo, "rev-parse", "--git-common-dir").strip()
    if not os.path.isabs(common):
        common = os.path.join(repo, common)
    d = os.path.join(common, "donna-ship-gate")
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _load(path: str) -> dict | None:
    try:
        with open(path) as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _save(path: str, rec: dict) -> None:
    with open(path, "w") as fh:
        json.dump(rec, fh, indent=1)


# ------------------------------------------------ disposable review worktree
PIN_PREFIX = "shipgate-pin-"

def pin(repo: str, rev: str = "HEAD") -> tuple:
    """(path, sha): a detached worktree at `rev` for QA/review to work in."""
    sha = _git(repo, "rev-parse", rev + "^{commit}").strip()
    tmp = tempfile.mkdtemp(prefix=PIN_PREFIX)
    path = os.path.join(tmp, "tree")
    try:
        _git(repo, "worktree", "add", "--detach", path, sha)
    except RuntimeError:
        os.rmdir(tmp)
        raise
    venv = os.path.join(repo, ".venv")
    if os.path.isdir(venv):         # tests run with the repo's own env
        os.symlink(os.path.realpath(venv), os.path.join(path, ".venv"))
    return path, sha


def unpin(repo: str, path: str) -> None:
    """Only ever removes a worktree `pin` made (never another task's tree)."""
    real = os.path.realpath(path)
    parent = os.path.basename(os.path.dirname(real))
    if not (parent.startswith(PIN_PREFIX) and os.path.basename(real) == "tree"):
        raise RuntimeError(f"{path} isn't a worktree made by `gate pin`; not removing it")
    _git(repo, "worktree", "remove", "--force", path)
    try:
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass


# ------------------------------------------------------------ issues (gh)
def _gh(repo: str, *args: str) -> str:
    try:
        done = subprocess.run(["gh", *args], cwd=repo, capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"gh {args[0]}: {e}")
    if done.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {done.stderr.strip()}")
    return done.stdout.strip()


def _issue_body(rec: dict) -> str:
    qa_fails = [ln.strip() for ln in rec.get("qa_tail", "").splitlines()
                if ln.strip().startswith(("- [FAIL]", "* [FAIL]"))]
    lines = [f"Ship gate BLOCKED `{rec['branch']}` at {rec['head'][:10]}.",
             f"QA: {rec['qa']}. Review: {rec['review']}.", ""]
    lines += ["Blocking findings:"] + [f"{b}" for b in rec["blocking"]] if rec["blocking"] else []
    lines += ["", "QA failures:"] + qa_fails if qa_fails else []
    lines += ["", "Fix, commit, and re-run the ship gate; the next passing gate "
              "for this branch closes this issue. (donna/shipgate.py)"]
    return "\n".join(lines)


def file_issue(repo: str, rec: dict) -> str:
    return _gh(repo, "issue", "create", "--title",
               f"Ship gate blocked: {rec['branch']} @ {rec['head'][:7]}",
               "--body", _issue_body(rec)).splitlines()[-1]


def close_issues(repo: str, urls: list, sha: str) -> list:
    closed = []
    for url in urls:
        try:
            _gh(repo, "issue", "close", url, "--comment", f"Ship gate passed at {sha[:10]}.")
            closed.append(url)
        except RuntimeError:
            pass
    return closed


# ------------------------------------------------------------ record / check
def record(repo: str, qa_text: str, review_text: str, base: str = "origin/main",
           head: str | None = None, file_issues: bool = False) -> dict:
    now = _git(repo, "rev-parse", "HEAD").strip()
    if head:
        want = _git(repo, "rev-parse", head + "^{commit}").strip()
        if want != now:
            raise RuntimeError(f"the branch moved since the review (reviewed {want[:10]}, "
                               f"HEAD is {now[:10]}): re-run the gate on the new commit")
    key = change_key(repo, base)
    if not key:
        raise RuntimeError("no change vs " + base + " to gate")
    qa_ok, qa_why = parse_qa(qa_text)
    rv_ok, rv_why, blocking = parse_review(review_text)
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    rec = {"key": key, "at": time.time(), "head": now, "branch": branch,
           "passed": qa_ok and rv_ok, "qa": qa_why, "review": rv_why,
           "blocking": blocking, "qa_tail": (qa_text or "")[-1500:],
           "review_tail": (review_text or "")[-1500:]}
    d = gate_dir(repo, create=True)
    bpath = os.path.join(d, "branch-" + re.sub(r"[^\w.-]", "_", branch) + ".json")
    bstate = _load(bpath) or {}
    if not isinstance(bstate.get("issues"), list):
        bstate["issues"] = []
    if not isinstance(bstate.get("filed_heads"), dict):
        bstate["filed_heads"] = {}
    if rec["passed"] and bstate["issues"]:
        rec["closed_issues"] = close_issues(repo, bstate["issues"], now)
        bstate["issues"] = [u for u in bstate["issues"] if u not in rec["closed_issues"]]
    elif not rec["passed"] and file_issues and now in bstate["filed_heads"]:
        rec["issue"] = bstate["filed_heads"][now]        # one issue per commit
    elif not rec["passed"] and file_issues:
        try:
            rec["issue"] = file_issue(repo, rec)
            bstate["issues"].append(rec["issue"])
            bstate["filed_heads"][now] = rec["issue"]
        except RuntimeError as e:
            rec["issue_error"] = str(e)
    _save(bpath, bstate)
    _save(os.path.join(d, key + ".json"), rec)
    return rec


def approve_human(repo: str, note: str, base: str = "origin/main") -> dict:
    """The owner said yes to a change touching the safety machinery."""
    if not note.strip():
        raise RuntimeError("say who approved and how (e.g. 'Alex, text 7:05pm: yes')")
    key = change_key(repo, base)
    path = os.path.join(gate_dir(repo), f"{key}.json") if key else ""
    rec = _load(path) if key else None
    if not rec or not rec.get("passed"):
        raise RuntimeError("run the QA + review gate first; the human sign-off goes on a passed gate")
    rec["human"] = {"note": note.strip(), "at": time.time()}
    _save(path, rec)
    return rec


def check(repo: str, base: str = "origin/main") -> tuple:
    """(ok, message) for the branch as it is now."""
    key = change_key(repo, base)
    if not key:
        return True, "no change to gate"
    rec = _load(os.path.join(gate_dir(repo), key + ".json"))
    if rec is None:
        return False, ("no QA + review approval for this exact change (new commits "
                       "need a fresh gate). Run the ship-gate skill: "
                       "~/.claude/skills/ship-gate/SKILL.md")
    if rec.get("passed") is not True or rec.get("key") != key:
        why = "; ".join([str(rec.get("qa", "")), str(rec.get("review", ""))]
                        + [str(b) for b in (rec.get("blocking") or [])][:5])
        return False, "the last ship gate for this change did NOT pass: " + why
    human = rec.get("human") if isinstance(rec.get("human"), dict) else None
    touched = human_paths(repo, base)
    if touched and not (human and str(human.get("note") or "").strip()):
        return False, ("QA + review passed, but this change touches the safety machinery ("
                       + ", ".join(touched) + "): ask the owner (ask_person) and record their yes "
                       "with `python -m donna gate human --ok \"<who/when/what they said>\"`")
    extra = f"; human sign-off: {human['note']}" if human else ""
    return True, f"ship gate passed ({rec.get('qa')}, {rec.get('review')}{extra})"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record", help="grade saved QA + review replies for this branch")
    r.add_argument("--qa", required=True, help="file with the qa-tester's full reply")
    r.add_argument("--review", required=True, help="file with the ship-reviewer's full reply")
    r.add_argument("--head", help="the commit QA/review judged (from `gate pin`); refuse if HEAD moved")
    r.add_argument("--file-issues", action="store_true",
                   help="on a block, open a GitHub issue with the findings")
    c = sub.add_parser("check", help="is this branch's change approved?")
    h = sub.add_parser("human", help="record the owner's yes for a safety-machinery change")
    h.add_argument("--ok", required=True, metavar="NOTE")
    pn = sub.add_parser("pin", help="disposable detached worktree at a commit, for QA/review")
    pn.add_argument("--rev", default="HEAD")
    up = sub.add_parser("unpin", help="remove a worktree made by pin")
    up.add_argument("path")
    for p in (r, c, h, pn, up):
        p.add_argument("--repo", default=".")
        p.add_argument("--base", default="origin/main")
    a = ap.parse_args(argv)
    try:
        repo = _git(a.repo, "rev-parse", "--show-toplevel").strip()
        if a.cmd == "pin":
            path, sha = pin(repo, a.rev)
            print(f"PINNED {sha} at {path}")
            return 0
        if a.cmd == "unpin":
            unpin(repo, a.path)
            print("removed " + a.path)
            return 0
        if a.cmd == "human":
            approve_human(repo, a.ok, a.base)
            print("human sign-off recorded")
            return 0
        if a.cmd == "record":
            texts = []
            for path in (a.qa, a.review):
                with open(path, errors="replace") as fh:
                    texts.append(fh.read())
            rec = record(repo, texts[0], texts[1], a.base, head=a.head,
                         file_issues=a.file_issues)
            print(("SHIP GATE PASSED" if rec["passed"] else "SHIP GATE BLOCKED")
                  + f": {rec['qa']}; {rec['review']}")
            for b in rec["blocking"]:
                print("  " + b)
            for k in ("issue", "issue_error"):
                if rec.get(k):
                    print(f"  {k.replace('_', ' ')}: {rec[k]}")
            for u in rec.get("closed_issues") or []:
                print("  closed " + u)
            if rec["passed"]:
                touched = human_paths(repo, a.base)
                if touched:
                    print("  also needs the owner's yes (safety machinery: " + ", ".join(touched)
                          + "): ask the owner, then `python -m donna gate human --ok \"...\"`")
            return 0 if rec["passed"] else 2
        ok, msg = check(repo, a.base)
        print(("OK: " if ok else "BLOCKED: ") + msg)
        return 0 if ok else 2
    except (RuntimeError, OSError) as e:
        print(f"ship gate error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
