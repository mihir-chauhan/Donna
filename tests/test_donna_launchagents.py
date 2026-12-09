"""Launch agents from launchd/*.plist.template, written to a temp dir and
never loaded (donna/launchagents.py)."""
import os
import plistlib

import pytest

from donna import launchagents as la
from donna import launchd, settings


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    d = tmp_path / "LaunchAgents"
    monkeypatch.setenv("DONNA_LAUNCHAGENTS_DIR", str(d))
    monkeypatch.delenv("DONNA_AGENT_PREFIX", raising=False)
    calls = []
    monkeypatch.setattr(la, "_launchctl", lambda *a: calls.append(a) or (0, ""))
    return d, calls


def load(path):
    with open(path, "rb") as fh:
        return plistlib.load(fh)


def test_every_template_renders_to_a_valid_plist():
    for name in la.ALL:
        data = plistlib.loads(la.render(name).encode())
        assert data["Label"] == f"com.donna.{name}"
        assert "{{" not in la.render(name)


def test_install_writes_core_agents_with_this_checkout(agents_dir):
    d, calls = agents_dir
    paths = la.install()
    assert sorted(os.path.basename(p) for p in paths) == sorted(
        f"com.donna.{n}.plist" for n in la.CORE)
    daemon = load(d / "com.donna.daemon.plist")
    assert daemon["ProgramArguments"][1:] == ["-m", "donna", "run"]
    assert daemon["WorkingDirectory"] == settings.REPO
    assert daemon["KeepAlive"] is True and daemon["RunAtLoad"] is True
    assert daemon["StandardErrorPath"].startswith(settings.data_root())
    assert daemon["EnvironmentVariables"]["HOME"] == os.path.expanduser("~")
    tick = load(d / "com.donna.proactive.plist")
    assert tick["ProgramArguments"][-2:] == ["proactive", "tick"]
    assert tick["StartInterval"] == 1200
    brief = load(d / "com.donna.proactive-brief.plist")
    assert brief["StartCalendarInterval"] == {"Hour": 7, "Minute": 40}
    watch = load(d / "com.donna.task-watch.plist")
    assert watch["ProgramArguments"] == [
        "/bin/bash", os.path.join(settings.REPO, "donna", "watch", "watch.sh")]
    assert watch["EnvironmentVariables"]["DONNA_WATCH_AJAP"] == settings.REPO
    # a plist outside the real ~/Library/LaunchAgents is never loaded
    assert calls == []
    assert not la.may_load(str(d))


def test_prefix_and_uninstall(agents_dir, monkeypatch):
    d, calls = agents_dir
    monkeypatch.setenv("DONNA_AGENT_PREFIX", "org.example.donna")
    la.install(names=["daemon"])
    assert (d / "org.example.donna.daemon.plist").exists()
    assert load(d / "org.example.donna.daemon.plist")["Label"] == "org.example.donna.daemon"
    assert launchd.LABEL == "org.example.donna.daemon"
    rows = {r["name"]: r for r in la.status()}
    assert rows["daemon"]["installed"] and not rows["proactive"]["installed"]
    removed = la.uninstall()
    assert [os.path.basename(p) for p in removed] == ["org.example.donna.daemon.plist"]
    assert calls == []


def test_bad_prefix_is_refused(monkeypatch):
    monkeypatch.setenv("DONNA_AGENT_PREFIX", "bad prefix;rm")
    with pytest.raises(ValueError):
        la.prefix()


def test_never_loads_the_real_dir_in_tests(monkeypatch):
    monkeypatch.delenv("DONNA_LAUNCHAGENTS_DIR", raising=False)
    # conftest sets DONNA_AGENTS_NO_LOAD=1: even the real folder isn't loaded
    assert not la.may_load(la.real_agents_dir())


def test_cli(agents_dir, capsys):
    d, calls = agents_dir
    assert la.main(["install", "--dry-run"]) == 0
    assert "would write" in capsys.readouterr().out
    assert not d.exists()
    assert la.main(["install", "--only", "daemon,task-watch"]) == 0
    assert "written (not loaded)" in capsys.readouterr().out
    assert sorted(os.listdir(d)) == ["com.donna.daemon.plist", "com.donna.task-watch.plist"]
    assert la.main(["status"]) == 0
    assert "com.donna.daemon" in capsys.readouterr().out
    assert la.main(["print", "proactive"]) == 0
    assert "<string>tick</string>" in capsys.readouterr().out
    assert la.main(["install", "--only", "nope"]) == 2
    assert la.main(["uninstall"]) == 0
    assert os.listdir(d) == []
    assert calls == []


def test_dir_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(la, "_launchctl", lambda *a: pytest.fail("launchctl called"))
    out = tmp_path / "elsewhere"
    assert la.main(["install", "--dir", str(out), "--only", "proactive"]) == 0
    assert (out / "com.donna.proactive.plist").exists()


def test_main_dispatches_agents(agents_dir):
    from donna.__main__ import main
    d, _ = agents_dir
    assert main(["agents", "install", "--only", "daemon"]) == 0
    assert (d / "com.donna.daemon.plist").exists()


def test_never_takes_over_another_installs_agents(agents_dir):
    d, calls = agents_dir
    d.mkdir(parents=True, exist_ok=True)
    other = d / "com.donna.proactive.plist"
    other.write_text("<plist><dict><key>WorkingDirectory</key>"
                     "<string>/opt/other-donna</string></dict></plist>")
    with pytest.raises(RuntimeError, match="another Donna install"):
        la.install()
    assert not (d / "com.donna.daemon.plist").exists()      # nothing written
    assert "other-donna" in other.read_text()
    paths = la.install(force=True)
    assert "other-donna" not in other.read_text() and len(paths) == len(la.CORE)
    la.install()                      # our own agents: re-install is fine


def test_import_never_runs_launchctl_outside_the_real_dir(tmp_path, monkeypatch):
    from donna import migrate
    ran = []
    monkeypatch.setattr(migrate.subprocess, "run",
                        lambda *a, **k: ran.append(a) or None)
    src = tmp_path / "x.plist"
    with open(src, "wb") as fh:
        plistlib.dump({"Label": "com.donna.site",
                       "ProgramArguments": ["/bin/echo", "hi"]}, fh)
    where = {"launchagents": str(tmp_path / "LA"), "repo": str(tmp_path),
             "donna_data": str(tmp_path / "data")}
    out = migrate.install_agents([str(src)], [], where, load=True,
                                 log=lambda *_: None)
    assert out[0]["ready"] and not out[0]["loaded"] and ran == []



def test_ears_is_one_per_user_and_never_taken_over(agents_dir, monkeypatch):
    from donna import ears
    d, calls = agents_dir
    monkeypatch.setattr(ears, "build", lambda force=False: False)
    d.mkdir(parents=True, exist_ok=True)
    (d / "com.donna.ears.plist").write_text("<plist>other install</plist>")
    with pytest.raises(RuntimeError, match="already set up"):
        la.install(["ears"])
    with pytest.raises(RuntimeError, match="already set up"):
        ears.install()
    assert "other install" in (d / "com.donna.ears.plist").read_text()
    assert calls == []                              # never launchctl
    la.install(["ears"], force=True)                # explicit take-over
    assert ears.owner() == settings.REPO
    la.install(["ears"])                            # ours now: fine again
    other = d.parent / "other-repo"
    other.mkdir()
    open(ears.OWNER, "w").write(str(other))
    with pytest.raises(RuntimeError):
        la.install(["ears"])
    assert la.uninstall(["ears"]) == []             # theirs: left alone


def test_uninstall_leaves_another_installs_agents(agents_dir):
    d, calls = agents_dir
    d.mkdir(parents=True, exist_ok=True)
    theirs = d / "com.donna.proactive.plist"
    theirs.write_text("<string>/opt/other-donna</string>")
    la.install(["daemon"])
    removed = la.uninstall(["daemon", "proactive"])
    assert [os.path.basename(p) for p in removed] == ["com.donna.daemon.plist"]
    assert theirs.exists()


def test_repo_match_is_on_a_path_boundary(agents_dir, monkeypatch):
    d, _ = agents_dir
    d.mkdir(parents=True, exist_ok=True)
    p = d / "com.donna.daemon.plist"
    p.write_text(f"<string>{settings.REPO}-task-1/x</string>")
    assert la.foreign(str(p), la.render("daemon"))
    p.write_text(f"<string>{settings.REPO}/x</string>")
    assert not la.foreign(str(p), la.render("daemon"))



def test_ears_set_up_by_an_older_install_is_not_rebuilt(agents_dir, monkeypatch):
    """No owner marker (the other install predates it) and a different label
    prefix here: the already-built app and the other install's plist for the
    shared binary still mean hands off."""
    from donna import ears
    d, calls = agents_dir
    built = []
    monkeypatch.setattr(ears, "build", lambda force=False: built.append(1))
    monkeypatch.setenv("DONNA_AGENT_PREFIX", "com.x")
    os.makedirs(ears.APP)
    with pytest.raises(RuntimeError, match="already set up"):
        la.install(["ears"])
    os.rmdir(ears.APP)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "com.donna.ears.plist", "wb") as fh:
        plistlib.dump({"Label": "com.donna.ears",
                       "ProgramArguments": [ears.BINARY]}, fh)
    with pytest.raises(RuntimeError, match="already set up"):
        ears.install()
    assert built == [] and calls == [] and not os.path.exists(ears.OWNER)
    monkeypatch.delenv("DONNA_AGENT_PREFIX")
    assert la.uninstall(["ears"]) == []             # and never removed
    assert (d / "com.donna.ears.plist").exists()



def test_with_ears_refuses_before_writing_anything(agents_dir, monkeypatch):
    from donna import ears
    d, calls = agents_dir
    monkeypatch.setattr(ears, "build", lambda force=False: False)
    os.makedirs(ears.APP)                       # someone else's helper
    with pytest.raises(RuntimeError):
        la.install(list(la.CORE) + ["ears"])
    with pytest.raises(RuntimeError):
        la.install(["ears"], dry_run=True)
    assert not d.exists() or os.listdir(d) == []


def test_a_clean_mac_installs_ears_and_owns_it(agents_dir, monkeypatch):
    from donna import ears
    d, calls = agents_dir
    monkeypatch.setattr(ears, "build", lambda force=False: False)
    assert not os.path.exists(ears.APP) and ears.owner() == ""
    paths = la.install(["ears"])
    assert os.path.exists(paths[0]) and ears.owner() == settings.REPO
    la.install(["ears"])                            # and again: still ours
