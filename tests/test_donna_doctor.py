"""`python -m donna doctor`: dependency, permission and config checks."""
import json

import pytest

from donna import doctor, persons


@pytest.fixture(autouse=True)
def quiet_system(monkeypatch):
    """No real subprocesses or permission probes."""
    def fake_run(args, timeout=15):
        name = args[0].rsplit("/", 1)[-1]
        if name == "claude" and "auth" in args:
            return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
        return 0, f"{name} 1.0"
    monkeypatch.setattr(doctor, "_run", fake_run)
    monkeypatch.setattr(doctor, "permissions", lambda: [
        doctor.row("Full Disk Access (Messages)", True, "chat.db readable")])


def names(rows):
    return {r["name"]: r for r in rows}


def test_deps_rows_and_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(doctor.shutil, "which", lambda n: f"/usr/bin/{n}")
    rows = names(doctor.deps())
    for n in ("python", "git", "claude CLI", "claude login", "python packages"):
        assert n in rows
    assert rows["claude login"]["ok"] and "logged in" in rows["claude login"]["detail"]
    assert rows["python"]["ok"]
    assert doctor.main(["--deps-only"]) == 0
    assert "All required checks passed." in capsys.readouterr().out


def test_missing_claude_fails(monkeypatch, capsys):
    real = doctor.shutil.which
    monkeypatch.setattr(doctor.shutil, "which",
                        lambda n: None if n == "claude" else real(n) or f"/usr/bin/{n}")
    monkeypatch.setattr(doctor.os.path, "exists",
                        lambda p, _e=doctor.os.path.exists: False if p.endswith("/claude") else _e(p))
    assert doctor.main(["--deps-only"]) == 1
    out = capsys.readouterr().out
    assert "claude CLI" in out and "MISSING" in out and "install.sh" in out


def test_config_rows_with_the_fixture_people():
    rows = names(doctor.config())
    assert rows["people.json"]["ok"]
    assert "owner alex" in rows["people.json"]["detail"]
    assert "profile alex" in rows


def test_config_says_onboard_without_people(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DONNA_PEOPLE_FILE", raising=False)
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    from ajap import config as ajap_config
    monkeypatch.setattr(ajap_config, "DATA_DIR", str(tmp_path / "nothing"))
    persons.reset()
    try:
        rows = names(doctor.config())
        assert not rows["people.json"]["ok"]
        assert rows["people.json"]["fix"] == "python -m donna onboard"
        assert doctor.main(["--json"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
    finally:
        persons.reset()


def test_repo_inside_the_workspace_root_is_flagged(monkeypatch, tmp_path):
    from donna import settings
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", settings.REPO)
    rows = names(doctor.config())
    assert not rows["repo location"]["ok"]
