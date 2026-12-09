"""`python -m donna onboard --non-interactive --from answers.json`."""
import json
import os
import stat

import pytest

from donna import onboard, persons, profile, settings


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    d = tmp_path / "donna"
    monkeypatch.setenv("DONNA_DATA_DIR", str(d))
    monkeypatch.delenv("DONNA_PEOPLE_FILE", raising=False)
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    persons.reset()
    yield tmp_path
    persons.reset()


ANSWERS = {
    "people": [
        {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
         "handles": ["+15555550100"], "calendar": "outlook",
         "sso_user": "alex@example.edu", "profile": "Studies CS at State University."},
        {"name": "Sam", "contact": "Sam Lee", "calendar": "google"}],
    "owner": "alex",
    "timezone": "America/Chicago",
    "quiet_hours": {"enabled": True, "start": 1, "end": 7},
    "school_name": "State University",
    "brightspace_url": "https://school.brightspace.com/",
    "home_location": {"name": "City Library, Springfield, IL", "lat": 39.8, "lon": -89.65},
    "env": {"GROQ_API_KEY": "gsk_test_value_not_real_123456"},
}


def run(tmp_path, answers, *extra):
    src = tmp_path / "answers.json"
    src.write_text(json.dumps(answers))
    env = tmp_path / ".env"
    return onboard.main(["--non-interactive", "--from", str(src),
                         "--env-file", str(env), *extra]), env


def test_writes_people_config_profiles_and_env(fresh, capsys):
    code, env = run(fresh, ANSWERS)
    assert code == 0
    out = capsys.readouterr().out
    root = fresh / "donna"
    people = json.loads((root / "people.json").read_text())
    assert people == {"version": 1, "owner": "alex", "people": [
        {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
         "calendar": "outlook", "handles": ["+15555550100"]},
        {"id": "sam", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}
    assert persons.IDS == ("alex", "sam") and persons.owner() == "alex"
    cfg = json.loads((root / "config.json").read_text())
    assert cfg["quiet_tz"] == "America/Chicago"
    assert (cfg["quiet_start_hour"], cfg["quiet_end_hour"]) == (1, 7)
    assert cfg["brightspace_url"] == "https://school.brightspace.com"
    assert cfg["sso_users"] == {"alex": "alex@example.edu"}
    assert cfg["school_name"] == "State University"
    assert cfg["home_location"]["name"] == "City Library, Springfield, IL"
    s = settings.Settings.load(str(root))
    assert s.quiet_tz == "America/Chicago" and s.call_people == ["alex"]
    assert "Studies CS at State University." in profile.text("alex")
    assert profile.text("sam")              # seeded from the template
    assert (fresh / "ws" / "Alex").is_dir() and (fresh / "ws" / "Sam").is_dir()
    # the key went to .env, 0600, and was never printed
    assert "GROQ_API_KEY=gsk_test_value_not_real_123456" in env.read_text()
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    assert "gsk_test_value" not in out and "GROQ_API_KEY" in out
    assert "python -m donna login outlook --person alex" in out
    assert "python -m donna login google --person sam" in out
    assert "Full Disk Access" in out


def test_rerun_keeps_other_settings_and_hand_edited_profiles(fresh):
    run(fresh, ANSWERS)
    root = fresh / "donna"
    cfg = json.loads((root / "config.json").read_text())
    cfg["chat_model"] = "claude-sonnet-5-5"
    (root / "config.json").write_text(json.dumps(cfg))
    p = profile.path("sam")
    open(p, "w").write("hand edited\n")
    again = dict(ANSWERS, timezone="America/Denver")
    code, env = run(fresh, again)
    assert code == 0
    cfg = json.loads((root / "config.json").read_text())
    assert cfg["chat_model"] == "claude-sonnet-5-5" and cfg["quiet_tz"] == "America/Denver"
    assert open(p).read() == "hand edited\n"         # no "profile" answer: kept
    assert env.read_text().count("GROQ_API_KEY=") == 1


def test_single_person_defaults(fresh):
    code, _ = run(fresh, {"people": [{"name": "Jordan Example"}]})
    assert code == 0
    assert persons.IDS == ("me",) and persons.owner() == "me"
    p = persons.get("me")
    assert (p.name, p.contact, p.calendar) == ("Jordan", "Jordan Example", "none")
    assert persons.other("me") is None


@pytest.mark.parametrize("bad, msg", [
    ({"people": []}, "at least one person"),
    ({"people": [{"name": "A"}], "timezone": "Mars/Base"}, "timezone"),
    ({"people": [{"name": "A", "calendar": "icloud"}]}, "calendar"),
    ({"people": [{"name": "A"}], "brightspace_url": "http://x"}, "https"),
    ({"people": [{"name": "A"}], "quiet_hours": {"start": 25}}, "0-23"),
    ({"people": [{"name": "A"}], "owner": "nobody"}, "owner"),
])
def test_bad_answers_fail_cleanly(fresh, capsys, bad, msg):
    code, _ = run(fresh, bad)
    assert code == 1
    assert msg in capsys.readouterr().out
    assert not (fresh / "donna" / "people.json").exists()


def test_needs_a_file_when_non_interactive(fresh, capsys):
    assert onboard.main(["--non-interactive"]) == 2
    assert "--from" in capsys.readouterr().out


def test_cli_dispatch(fresh, capsys):
    from donna.__main__ import main
    src = fresh / "a.json"
    src.write_text(json.dumps({"people": [{"name": "Jo"}]}))
    assert main(["onboard", "--non-interactive", "--from", str(src),
                 "--env-file", str(fresh / ".env")]) == 0
    assert persons.IDS == ("me",)


def test_export_import_are_reserved(capsys):
    from donna.__main__ import main
    for cmd in ("export", "import"):
        try:
            import donna.migrate  # noqa: F401  (another change adds it)
            pytest.skip("donna/migrate.py is present")
        except ImportError:
            pass
        assert main([cmd]) == 2
        assert "MIGRATION.md" in capsys.readouterr().out


def test_dry_run_writes_nothing(fresh, capsys):
    rc, env = run(fresh, dict(ANSWERS, integrations={"findmy": False, "calls": True,
                                                     "jobs": False, "instagram": False}),
                  "--dry-run")
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN: nothing written" in out
    assert "owner alex" in out and "GROQ_API_KEY" in out
    assert "gsk_test_value" not in out                     # values never shown
    assert not (fresh / "donna").exists() and not env.exists()
    assert not (fresh / "ws").exists()


def test_integration_switches_land_in_config(fresh):
    ans = dict(ANSWERS, integrations={"findmy": False, "calls": False,
                                      "jobs": False, "instagram": True})
    assert run(fresh, ans)[0] == 0
    s = settings.Settings.load()
    assert s.findmy is False and s.call_people == []
    assert s.ajap_host is False and s.ajap_autostart is False and s.instagram is True
    ans["integrations"] = {"calls": True}
    assert run(fresh, ans)[0] == 0
    assert settings.Settings.load().call_people == ["alex"]


def test_unknown_integration_is_rejected(fresh, capsys):
    assert run(fresh, dict(ANSWERS, integrations={"canvas": True}), "--dry-run")[0] == 1
    assert "unknown integration" in capsys.readouterr().out


def test_findmy_off_in_config_means_no_lookup(fresh, monkeypatch):
    from donna import _cap_findmy
    monkeypatch.delenv("DONNA_FINDMY", raising=False)
    run(fresh, dict(ANSWERS, integrations={"findmy": True}))
    assert _cap_findmy.name_for("alex") == "Alex Rivera"
    run(fresh, dict(ANSWERS, integrations={"findmy": False}))
    assert _cap_findmy.name_for("alex") == ""
