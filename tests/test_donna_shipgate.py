"""Ship gate: QA + review verdicts decide, keyed on the exact change."""
import subprocess

import pytest

from donna import deploy, shipgate

APPROVE = "Looked at everything.\n\nREVIEW VERDICT: APPROVE\n- [Minor] a nit\n"
PASS = "ran pytest: 12 passed\nQA VERDICT: PASS\n"


def test_qa_verdict_is_the_last_verdict_line():
    assert shipgate.parse_qa(PASS)[0]
    assert not shipgate.parse_qa("QA VERDICT: PASS\nthen it broke\nQA VERDICT: FAIL")[0]
    assert not shipgate.parse_qa("looks fine to me")[0]          # no verdict = no pass


def test_review_verdict_rules():
    assert shipgate.parse_review(APPROVE)[0]
    # a verdict quoted in the reasoning doesn't count; the last one does
    ok, why, blocking = shipgate.parse_review(
        "the format is 'REVIEW VERDICT: APPROVE'\nREVIEW VERDICT: REQUEST CHANGES\n"
        "- [Critical] deploy.py:12 drops the error\n")
    assert not ok and blocking == ["- [Critical] deploy.py:12 drops the error"]
    # APPROVE with a blocking finding after it is vetoed
    assert not shipgate.parse_review("REVIEW VERDICT: APPROVE\n- [Important] x\n")[0]
    # REQUEST CHANGES without a blocking line is not a verdict
    ok, why, _ = shipgate.parse_review("REVIEW VERDICT: REQUEST CHANGES\n- [Minor] nit\n")
    assert not ok and "not a valid verdict" in why
    assert not shipgate.parse_review("")[0]


def _repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n")
    run("add", ".")
    run("commit", "-qm", "base")
    run("switch", "-qc", "feat/x")
    (repo / "a.py").write_text("x = 2\n")
    run("commit", "-qam", "change")
    return str(repo), run


def test_approval_is_keyed_on_the_exact_change(tmp_path):
    repo, run = _repo(tmp_path)
    ok, msg = shipgate.check(repo, base="main")
    assert not ok and "ship-gate" in msg
    rec = shipgate.record(repo, "QA VERDICT: FAIL\n", APPROVE, base="main")
    assert not rec["passed"]
    assert not shipgate.check(repo, base="main")[0]              # a failed gate blocks
    assert shipgate.record(repo, PASS, APPROVE, base="main")["passed"]
    assert shipgate.check(repo, base="main")[0]
    (tmp_path / "r" / "a.py").write_text("x = 3\n")              # a new commit
    run("commit", "-qam", "more")
    assert not shipgate.check(repo, base="main")[0]              # needs a fresh gate


def test_cli_record_and_check(tmp_path, capsys):
    repo, _ = _repo(tmp_path)
    (tmp_path / "qa.txt").write_text(PASS)
    (tmp_path / "rv.txt").write_text(APPROVE)
    assert shipgate.main(["check", "--repo", repo, "--base", "main"]) == 2
    assert shipgate.main(["record", "--repo", repo, "--base", "main",
                          "--qa", str(tmp_path / "qa.txt"),
                          "--review", str(tmp_path / "rv.txt")]) == 0
    assert "SHIP GATE PASSED" in capsys.readouterr().out
    assert shipgate.main(["check", "--repo", repo, "--base", "main"]) == 0


def test_deploy_refuses_an_ungated_branch(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path)
    monkeypatch.setattr(deploy, "PROD", str(tmp_path / "prod"))
    monkeypatch.setattr(deploy, "direct_edits", lambda r: [])
    real = shipgate.check
    monkeypatch.setattr(shipgate, "check", lambda r: real(r, base="main"))
    with pytest.raises(deploy.DeployError, match="ship gate"):
        deploy.ship_branch(repo)


def test_deploy_skip_gate_goes_past_the_gate(tmp_path, monkeypatch, capsys):
    repo, _ = _repo(tmp_path)
    monkeypatch.setattr(deploy, "PROD", str(tmp_path / "prod"))
    monkeypatch.setattr(deploy, "direct_edits", lambda r: [])
    # past the gate, the next step (fetching origin) fails in this bare repo
    with pytest.raises(deploy.DeployError, match="fetch"):
        deploy.ship_branch(repo, skip_gate="prod is down")
    assert "ship gate SKIPPED (--skip-gate): prod is down" in capsys.readouterr().out


def test_templates_and_decorated_verdicts_do_not_count():
    assert not shipgate.parse_qa("QA VERDICT: PASS | FAIL\n")[0]         # echoed contract
    assert not shipgate.parse_review("REVIEW VERDICT: APPROVE | REQUEST CHANGES\n")[0]
    for late in ("> QA VERDICT: PASS", "`QA VERDICT: PASS`", "**QA VERDICT: PASS**",
                 "    QA VERDICT: PASS"):
        assert not shipgate.parse_qa("QA VERDICT: FAIL\n" + late + "\n")[0], late
    assert shipgate.parse_qa("qa verdict: pass  \n")[0]


def test_non_utf8_changes_and_a_clean_rebase_keep_working(tmp_path):
    repo, run = _repo(tmp_path)
    (tmp_path / "r" / "latin.txt").write_bytes(b"caf\xe9\n")
    run("add", "latin.txt")
    run("commit", "-qm", "latin-1 file")
    gdir = shipgate.gate_dir(repo)
    assert not shipgate.check(repo, base="main")[0]
    assert not (tmp_path / "r" / ".git" / "donna-ship-gate").exists()   # check writes nothing
    assert shipgate.record(repo, PASS, APPROVE, base="main")["passed"]
    run("switch", "-q", "main")                        # main moves on
    (tmp_path / "r" / "b.py").write_text("y = 1\n")
    run("add", "b.py")
    run("commit", "-qm", "other work")
    run("switch", "-q", "feat/x")
    run("rebase", "-q", "main")
    assert shipgate.check(repo, base="main")[0]        # same change, still approved
    assert gdir.endswith("donna-ship-gate")


def test_cli_errors_are_reported_not_raised(tmp_path, capsys):
    repo, _ = _repo(tmp_path)
    assert shipgate.main(["record", "--repo", repo, "--base", "main",
                          "--qa", str(tmp_path / "missing"), "--review", str(tmp_path / "missing")]) == 1
    assert shipgate.main(["check", "--repo", str(tmp_path)]) == 1      # not a git repo
    assert capsys.readouterr().out.count("ship gate error") == 2


def test_a_whitespace_only_change_needs_a_fresh_gate(tmp_path):
    repo, run = _repo(tmp_path)
    (tmp_path / "r" / "a.py").write_text("if x:\n    foo()\n")
    run("commit", "-qam", "guarded call")
    assert shipgate.record(repo, PASS, APPROVE, base="main")["passed"]
    (tmp_path / "r" / "a.py").write_text("if x:\n  foo()\n")      # re-indent only
    run("commit", "-qam", "reindent")
    assert not shipgate.check(repo, base="main")[0]


def test_non_utf8_reply_files_are_read(tmp_path, capsys):
    repo, _ = _repo(tmp_path)
    (tmp_path / "qa.txt").write_bytes(b"caf\xe9 ok\nQA VERDICT: PASS\n")
    (tmp_path / "rv.txt").write_text(APPROVE)
    assert shipgate.main(["record", "--repo", repo, "--base", "main",
                          "--qa", str(tmp_path / "qa.txt"),
                          "--review", str(tmp_path / "rv.txt")]) == 0


def test_pin_makes_a_disposable_worktree_at_the_commit(tmp_path):
    repo, run = _repo(tmp_path)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    path, sha = shipgate.pin(repo)
    assert sha == head
    assert open(f"{path}/a.py").read() == "x = 2\n"
    (tmp_path / "r" / "a.py").write_text("x = 99\n")         # builder keeps typing
    run("commit", "-qam", "later")
    assert open(f"{path}/a.py").read() == "x = 2\n"           # the pinned tree doesn't move
    # the review was of `sha`; recording against a moved branch is refused
    with pytest.raises(RuntimeError, match="moved since the review"):
        shipgate.record(repo, PASS, APPROVE, base="main", head=sha)
    shipgate.unpin(repo, path)
    assert "shipgate-pin" not in subprocess.run(["git", "worktree", "list"], cwd=repo,
                                                capture_output=True, text=True).stdout


def test_a_block_files_an_issue_and_the_next_pass_closes_it(tmp_path, monkeypatch):
    repo, run = _repo(tmp_path)
    calls = []

    def fake_gh(r, *args):
        calls.append(args)
        return "https://github.com/o/r/issues/9" if args[:2] == ("issue", "create") else ""
    monkeypatch.setattr(shipgate, "_gh", fake_gh)
    rv = "REVIEW VERDICT: REQUEST CHANGES\n- [Critical] a.py:1 - wrong - fix it\n"
    rec = shipgate.record(repo, "- [FAIL] boom\nQA VERDICT: FAIL\n", rv, base="main",
                          file_issues=True)
    assert rec["issue"].endswith("/issues/9")
    body = calls[0][calls[0].index("--body") + 1]
    assert "[Critical] a.py:1" in body and "[FAIL] boom" in body
    (tmp_path / "r" / "a.py").write_text("x = 3\n")
    run("commit", "-qam", "fix")
    rec = shipgate.record(repo, PASS, APPROVE, base="main")
    assert rec["closed_issues"] == ["https://github.com/o/r/issues/9"]
    assert calls[-1][:3] == ("issue", "close", "https://github.com/o/r/issues/9")
    # no issue filing unless asked
    calls.clear()
    (tmp_path / "r" / "a.py").write_text("x = 4\n")
    run("commit", "-qam", "again")
    shipgate.record(repo, "QA VERDICT: FAIL\n", APPROVE, base="main")
    assert calls == []


def test_safety_machinery_changes_also_need_alexs_yes(tmp_path):
    repo, run = _repo(tmp_path)
    (tmp_path / "r" / "donna").mkdir()
    (tmp_path / "r" / "donna" / "deploy.py").write_text("GATE = False\n")
    run("add", ".")
    run("commit", "-qm", "loosen deploy")
    with pytest.raises(RuntimeError, match="gate first"):
        shipgate.approve_human(repo, "Alex: yes", base="main")
    shipgate.record(repo, PASS, APPROVE, base="main")
    ok, msg = shipgate.check(repo, base="main")
    assert not ok and "donna/deploy.py" in msg and "gate human" in msg
    with pytest.raises(RuntimeError, match="who approved"):
        shipgate.approve_human(repo, "  ", base="main")
    shipgate.approve_human(repo, "Alex, text 7:05pm: yes ship it", base="main")
    ok, msg = shipgate.check(repo, base="main")
    assert ok and "Alex, text 7:05pm" in msg


def test_a_corrupt_record_blocks_instead_of_crashing(tmp_path):
    repo, _ = _repo(tmp_path)
    shipgate.record(repo, PASS, APPROVE, base="main")
    key = shipgate.change_key(repo, "main")
    with open(f"{shipgate.gate_dir(repo)}/{key}.json", "w") as fh:
        fh.write("[1, 2]")
    assert not shipgate.check(repo, base="main")[0]


def test_deploy_wants_a_real_skip_reason(capsys):
    assert deploy.main(["--skip-gate", "   "]) == 1
    assert "needs a real reason" in capsys.readouterr().out


def test_unpin_only_removes_pinned_trees(tmp_path):
    repo, run = _repo(tmp_path)
    other = str(tmp_path / "other-task")
    run("worktree", "add", "--detach", other, "HEAD")
    with pytest.raises(RuntimeError, match="made by `gate pin`"):
        shipgate.unpin(repo, other)
    assert (tmp_path / "other-task" / "a.py").exists()


def test_one_issue_per_blocked_commit_and_malformed_records_block(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path)
    made = []
    monkeypatch.setattr(shipgate, "_gh", lambda r, *a: made.append(a) or "https://x/issues/1")
    for _ in range(2):
        rec = shipgate.record(repo, "QA VERDICT: FAIL\n", APPROVE, base="main", file_issues=True)
    assert len(made) == 1 and rec["issue"] == "https://x/issues/1"
    key = shipgate.change_key(repo, "main")
    path = f"{shipgate.gate_dir(repo)}/{key}.json"
    for bad in ('{"passed": true}', '{"passed": "yes", "key": "%s"}' % key):
        with open(path, "w") as fh:
            fh.write(bad)
        assert not shipgate.check(repo, base="main")[0]


def test_a_non_dict_human_signoff_does_not_count(tmp_path):
    import json as _json
    repo, run = _repo(tmp_path)
    (tmp_path / "r" / ".githooks").mkdir()
    (tmp_path / "r" / ".githooks" / "pre-commit").write_text("exit 0\n")
    run("add", ".")
    run("commit", "-qm", "hook")
    shipgate.record(repo, PASS, APPROVE, base="main")
    key = shipgate.change_key(repo, "main")
    path = f"{shipgate.gate_dir(repo)}/{key}.json"
    rec = _json.load(open(path))
    rec["human"] = "x"
    _json.dump(rec, open(path, "w"))
    ok, msg = shipgate.check(repo, base="main")
    assert not ok and ".githooks/pre-commit" in msg
