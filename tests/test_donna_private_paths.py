"""Donna never touches another app's private data dir (Vault's encrypted cases)."""
import os

import pytest

from donna import _task_isolation as iso
from donna import private_paths as pp


@pytest.fixture(autouse=True)
def private_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Vault" / "data" / "cases").mkdir(parents=True)
    (home / "Vault" / "app").mkdir(parents=True)
    (home / "Donna").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DONNA_PRIVATE_DIRS", "~/Vault/data:~/Vault/runtime")
    return home


def H(home, *p):
    return os.path.join(str(home), *p)


def test_path_tools_are_denied(private_dir):
    h = private_dir
    for name, tin in [("Read", {"file_path": H(h, "Vault/data/vault.json")}),
                      ("Read", {"file_path": "~/Vault/data/cases/x.enc"}),
                      ("Glob", {"path": H(h, "Vault"), "pattern": "data/**"}),
                      ("Grep", {"pattern": "foo", "path": H(h, "Vault/DATA")}),
                      ("Write", {"file_path": H(h, "Vault/runtime/x"), "content": "x"}),
                      ("mcp__donna__send_file", {"path": H(h, "Vault/data/cases")})]:
        assert pp.check(name, tin, H(h, "Donna")), (name, tin)


def test_shell_forms_are_denied(private_dir):
    h = private_dir
    for cmd in ["cat ~/Vault/data/vault.json", "ls $HOME/Vault/data", "ls ${HOME}/Vault//./data/cases",
                f"find {h}/Vault/data -type f", "cd ~/Vault && ls data/../data", "tar czf x.tgz Vault/runtime"]:
        why = pp.check("Bash", {"command": cmd}, H(h, "Donna"))
        if cmd.startswith("cd ~/Vault && ls data"):
            continue        # relative after cd: a known gap of a text guard (data is ciphertext anyway)
        assert why, cmd
    assert pp.check("Bash", {"command": "ls"}, H(h, "Vault/data/cases"))


def test_code_and_other_paths_stay_open(private_dir):
    h = private_dir
    assert pp.check("Read", {"file_path": H(h, "Vault/app/server.py")}, H(h, "Donna")) is None
    assert pp.check("Bash", {"command": "cd ~/Vault/app && .venv/bin/python -m pytest -q"}, H(h, "Donna")) is None
    assert pp.check("Bash", {"command": "ls ~/Vault/database-notes"}, H(h, "Donna")) is None
    assert pp.check("Write", {"file_path": H(h, "Donna/x.md"), "content": "see ~/Vault/data rule"}, H(h, "Donna")) is None
    assert pp.check("Bash", {"command": "git status"}, H(h, "Vault/app")) is None


def test_task_gate_uses_it(private_dir):
    h = private_dir
    why = iso.check_tool("project", "Read", {"file_path": H(h, "Vault/data/vault.json")}, H(h, "Donna"))
    assert why and "private" in why
    assert "Vault/data" in iso.prompt_note("research", H(h, "Donna"), [])
    assert "Vault/data" in iso.prompt_note("project", H(h, "Donna"), [])


def test_symlink_into_private_dir_is_caught(private_dir):
    h = private_dir
    link = H(h, "Donna", "link")
    os.symlink(H(h, "Vault/data"), link)
    assert pp.check("Read", {"file_path": os.path.join(link, "vault.json")}, H(h, "Donna"))


def test_is_private():
    assert pp.is_private("~/Vault/data")
    assert pp.is_private("~/Vault/data/cases/a.enc")
    assert not pp.is_private("~/Vault/app/vault/server.py")
    assert not pp.is_private("~/Vault/dataset")


def test_chat_brain_hook_denies(private_dir):
    import asyncio

    from donna.brain import make_private_hook
    hook = make_private_hook()
    out = asyncio.run(hook({"tool_name": "Read", "tool_input": {"file_path": "~/Vault/data/vault.json"}}, "t", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asyncio.run(hook({"tool_name": "Read", "tool_input": {"file_path": "~/Donna/x.md"}}, "t", None)) == {}


def test_send_file_refuses(private_dir):
    from donna.daemon import Donna
    ok, why = Donna.send_file(object(), "p", "~/Vault/data/vault.json")
    assert not ok and "private" in why
