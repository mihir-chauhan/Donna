"""donna export / import: the .donna file, round trip, path remapping."""
import io
import json
import os
import plistlib
import sqlite3
import tarfile

import pytest

from donna import migrate

FAST = {"n": 1 << 10, "r": 8, "p": 1}       # scrypt that runs in ms


def _where(root, home=None):
    home = home or os.path.join(root, "home")
    repo = os.path.join(root, "repo")
    data = os.path.join(repo, "data")
    return {"repo": repo, "home": home, "data": data,
            "donna_data": os.path.join(data, "donna"),
            "asset": os.path.join(repo, "asset"),
            "env": os.path.join(repo, ".env"),
            "workspace": os.path.join(home, "Donna"),
            "claude": os.path.join(home, ".claude"),
            "launchagents": os.path.join(home, "Library", "LaunchAgents")}


def _write(path, text="x", mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(text)
    return path


def _source(tmp_path):
    w = _where(str(tmp_path / "old"))
    for k in ("repo", "home"):
        os.makedirs(w[k], exist_ok=True)
    dd = w["donna_data"]
    # A live WAL database whose rows mention old paths.
    os.makedirs(os.path.join(dd, "alex"), exist_ok=True)
    con = sqlite3.connect(os.path.join(dd, "alex", "donna.db"))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, text TEXT, n INT)")
    con.execute("CREATE VIRTUAL TABLE turns_fts USING fts5(text)")
    con.execute("INSERT INTO turns (text, n) VALUES (?, 1)",
                (f"made {w['workspace']}/Alex/site/index.html",))
    con.execute("INSERT INTO turns (text, n) VALUES (?, 2)",
                (f"{w['home']}2/elsewhere stays",))
    con.execute("INSERT INTO turns_fts (text) VALUES ('hello')")
    con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, text TEXT)")
    con.execute("CREATE VIRTUAL TABLE notes_fts USING fts5(text, "
                "content='notes', content_rowid='id')")
    con.execute("INSERT INTO notes VALUES (1, ?)", (f"{w['home']}/Donna/Alex/x.md",))
    con.execute("INSERT INTO notes_fts(rowid, text) VALUES (1, ?)",
                (f"{w['home']}/Donna/Alex/x.md",))
    con.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(path UNINDEXED, title, body)")
    con.execute("CREATE TABLE docs_seen (path TEXT PRIMARY KEY, mtime REAL)")
    con.execute("INSERT INTO docs_fts VALUES (?, 't', 'b')", (f"{dd}/alex/notes/people.md",))
    con.execute("INSERT INTO docs_seen VALUES (?, 1)", (f"{dd}/alex/notes/people.md",))
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
    con.executemany("INSERT INTO state VALUES (?,?)", [
        ("chat_cursor", "123456"), ("strangers_cursor", "123456"),
        ("inflight", '{"cursor": 5}'), ("last_turn", '{"at": 1}')])
    con.commit()                      # left open: rows only in the WAL
    _write(os.path.join(dd, "alex", "notes", "people.md"), "- Sam: friend\n")
    _write(os.path.join(dd, "alex", "tokens", "msgraph.json"),
           json.dumps({"refresh_token": "rt-123"}))
    _write(os.path.join(dd, "config.json"), json.dumps({"quiet_hours": "23-8"}))
    _write(os.path.join(dd, "people.json"), json.dumps(
        {"version": 1, "owner": "alex", "people": [
            {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
             "calendar": "outlook"}]}))
    _write(os.path.join(dd, "logs", "donna.log"), "noise")
    _write(os.path.join(dd, "models", "kokoro.onnx"), "weights")
    _write(os.path.join(dd, "donna.lock"), "1")
    _write(os.path.join(dd, "instagram", "browser", "Cookies"), "c")
    _write(os.path.join(w["data"], "config.json"), json.dumps(
        {"smtp_password": "hunter2", "notify_email": "a@example.com",
         "resume": f"{w['repo']}/asset/resume.pdf"}))
    _write(os.path.join(w["asset"], "profile.json"), '{"first_name": "Alex"}')
    _write(w["env"], "ANTHROPIC_API_KEY=sk-test\n")
    ws = os.path.join(w["workspace"], "Alex")
    _write(os.path.join(ws, "reminders.txt"), "r1 | 2026-10-16 09:00 | call\n")
    _write(os.path.join(ws, "site", "index.html"), "<h1>hi</h1>")
    _write(os.path.join(ws, "site", "run.sh"), f"cd {ws}/site && ls\n")
    _write(os.path.join(ws, "site", ".venv", "bin", "python"), "#!")
    _write(os.path.join(ws, "site", "node_modules", "a.js"), "x")
    _write(os.path.join(ws, "big.bin"), "0" * (2 << 20))
    _write(os.path.join(ws, "stems", "a.flac"), "audio")
    _write(os.path.join(ws, "site", "build", "out.js"), "built")
    _write(os.path.join(ws, "exports", "old.donna"), "old package")
    _write(os.path.join(w["claude"], "CLAUDE.md"), "rules")
    _write(os.path.join(w["claude"], "skills", "s", "SKILL.md"), "skill")
    _write(os.path.join(w["claude"], "projects", "p", "memory", "m.md"), "mem")
    key = migrate._claude_key(os.path.join(w["workspace"], "Alex", "site"))
    _write(os.path.join(w["claude"], "projects", key, "memory", "k.md"), "mem2")
    _write(os.path.join(w["claude"], "projects", "p", "session.jsonl"), "log")
    la = w["launchagents"]
    os.makedirs(la, exist_ok=True)
    with open(os.path.join(la, "com.ajap.donna.plist"), "wb") as f:
        plistlib.dump({"Label": "com.ajap.donna",
                       "ProgramArguments": [f"{w['repo']}/.venv/bin/python",
                                            "-m", "donna", "run"],
                       "WorkingDirectory": w["repo"],
                       "StandardOutPath": f"{dd}/logs/out.log"}, f)
    with open(os.path.join(la, "com.donna.site.plist"), "wb") as f:
        plistlib.dump({"Label": "com.donna.site",
                       "ProgramArguments": [f"{ws}/site/.venv/bin/python",
                                            "serve.py"]}, f)
    with open(os.path.join(la, "com.apple.other.plist"), "wb") as f:
        plistlib.dump({"Label": "com.apple.other"}, f)
    return w, con


def test_crypto_round_trip_and_tamper(tmp_path):
    raw = io.BytesIO()
    enc = migrate.EncryptedWriter(raw, "pass phrase", FAST)
    payload = os.urandom(migrate.CHUNK * 2 + 123)
    enc.write(payload)
    enc.close()
    blob = raw.getvalue()
    got = migrate.EncryptedReader(io.BytesIO(blob), "pass phrase").read()
    assert got == payload
    with pytest.raises(migrate.MigrateError, match="wrong passphrase"):
        migrate.EncryptedReader(io.BytesIO(blob), "nope").read()
    with pytest.raises(migrate.MigrateError, match="cut off"):
        migrate.EncryptedReader(io.BytesIO(blob[:-200]), "pass phrase").read()
    # Dropping the whole last frame must not look like a clean end.
    at = 12 + int.from_bytes(blob[8:12], "big")
    for _ in range(2):                      # 3 frames: keep the first two
        at += 4 + int.from_bytes(blob[at:at + 4], "big")
    assert at < len(blob)
    with pytest.raises(migrate.MigrateError, match="cut off"):
        migrate.EncryptedReader(io.BytesIO(blob[:at]), "pass phrase").read()
    bad = bytearray(blob)
    bad[-5] ^= 1
    with pytest.raises(migrate.MigrateError, match="damaged"):
        migrate.EncryptedReader(io.BytesIO(bytes(bad)), "pass phrase").read()
    with pytest.raises(migrate.MigrateError, match="not a .donna"):
        migrate.EncryptedReader(io.BytesIO(b"PK\x03\x04junk"), "x")


def test_round_trip_to_a_new_machine(tmp_path):
    src, con = _source(tmp_path)
    out = os.path.join(src["workspace"], "Alex", "exports", "new.donna")
    m = migrate.export(out, "pw-123456", {"workspace": "light", "max_file_mb": 1},
                       where=src, log=lambda *_: None, kdf=FAST)
    con.close()
    assert os.path.getsize(out) == m["bytes"] > 0
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"
    whys = {os.path.relpath(s["path"], str(tmp_path)): s["why"] for s in m["skipped"]}
    assert any(p.endswith("logs") for p in whys)
    assert any(p.endswith("models") for p in whys)
    assert any("browser profile" in v for v in whys.values())
    assert any(p.endswith(".venv") for p in whys)
    assert whys[os.path.join("old", "home", "Donna", "Alex", "big.bin")].startswith("over 1 MB")
    assert "media" in whys[os.path.join("old", "home", "Donna", "Alex", "stems", "a.flac")]
    assert "build output" in whys[os.path.join("old", "home", "Donna", "Alex", "site", "build")]
    assert m["skipped_reasons"]["rebuildable"]["count"] == 2
    with open(out, "rb") as f:
        assert b"hunter2" not in f.read()          # encrypted, not just zipped

    new = _where(str(tmp_path / "new"), home=str(tmp_path / "newhome"))
    os.makedirs(new["repo"])
    os.makedirs(os.path.join(new["repo"], ".venv", "bin"))
    rep = migrate.import_(out, "pw-123456", where=new, load=False,
                          log=lambda *_: None)
    assert rep["ok"], rep["problems"]
    assert not rep["checksum_failures"]
    nd = new["donna_data"]
    # Conversation DB: WAL rows made it, old paths now point at the new home.
    c = sqlite3.connect(os.path.join(nd, "alex", "donna.db"))
    rows = [r[0] for r in c.execute("SELECT text FROM turns ORDER BY n")]
    c.close()
    assert rows[0] == f"made {new['workspace']}/Alex/site/index.html"
    assert rows[1] == f"{src['home']}2/elsewhere stays"     # not a prefix match
    assert rep["databases"]["donna/alex/donna.db"] == "ok"
    # chat.db positions belong to the old Mac: they start fresh here.
    c = sqlite3.connect(os.path.join(nd, "alex", "donna.db"))
    keys = {r[0] for r in c.execute("SELECT key FROM state")}
    c.close()
    assert keys == {"last_turn"}
    assert rep["chat_positions_reset"] == 3
    # Search indexes follow the rewritten text: the content index is rebuilt,
    # the path-keyed file index is cleared for refresh_docs to rebuild.
    c = sqlite3.connect(os.path.join(nd, "alex", "donna.db"))
    newp = f"{new['home']}/Donna/Alex/x.md"
    assert c.execute("SELECT text FROM notes_fts WHERE notes_fts MATCH 'newhome'"
                     ).fetchall() == [(newp,)]
    assert c.execute("SELECT count(*) FROM docs_fts").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM docs_seen").fetchone()[0] == 0
    c.close()
    assert open(os.path.join(nd, "alex", "notes", "people.md")).read() == "- Sam: friend\n"
    assert json.load(open(os.path.join(nd, "alex", "tokens", "msgraph.json")))["refresh_token"] == "rt-123"
    cfg = json.load(open(os.path.join(new["data"], "config.json")))
    assert cfg["resume"] == f"{new['repo']}/asset/resume.pdf"
    assert cfg["smtp_password"] == "hunter2"
    assert open(new["env"]).read() == "ANTHROPIC_API_KEY=sk-test\n"
    ws = os.path.join(new["workspace"], "Alex")
    assert open(os.path.join(ws, "site", "run.sh")).read() == f"cd {ws}/site && ls\n"
    assert os.path.exists(os.path.join(ws, "reminders.txt"))
    assert not os.path.exists(os.path.join(ws, "site", ".venv"))
    assert not os.path.exists(os.path.join(ws, "big.bin"))
    assert not os.path.exists(os.path.join(ws, "stems", "a.flac"))
    assert not os.path.exists(os.path.join(ws, "exports", "old.donna"))
    assert not os.path.exists(os.path.join(nd, "logs", "donna.log"))
    assert not os.path.exists(os.path.join(nd, "donna.lock"))
    assert os.path.exists(os.path.join(new["claude"], "skills", "s", "SKILL.md"))
    assert os.path.exists(os.path.join(new["claude"], "projects", "p", "memory", "m.md"))
    assert not os.path.exists(os.path.join(new["claude"], "projects", "p", "session.jsonl"))
    newkey = migrate._claude_key(os.path.join(new["workspace"], "Alex", "site"))
    assert open(os.path.join(new["claude"], "projects", newkey, "memory", "k.md")).read() == "mem2"
    # Launch agents: Donna's own come fresh from this repo's templates (the
    # old install's com.ajap.donna is not copied), others remapped, nothing loaded.
    la = new["launchagents"]
    assert sorted(os.listdir(la)) == [
        "com.donna.daemon.plist", "com.donna.proactive-brief.plist",
        "com.donna.proactive.plist", "com.donna.site.plist",
        "com.donna.status-digest.plist", "com.donna.supervisor.plist",
        "com.donna.task-watch.plist"]
    pl = plistlib.load(open(os.path.join(la, "com.donna.daemon.plist"), "rb"))
    assert pl["ProgramArguments"][1:] == ["-m", "donna", "run"]
    site = plistlib.load(open(os.path.join(la, "com.donna.site.plist"), "rb"))
    assert site["ProgramArguments"][0] == f"{ws}/site/.venv/bin/python"
    st = {a["label"]: a for a in rep["launch_agents"]}
    assert not st["com.donna.daemon"]["loaded"]
    assert not st["com.donna.site"]["ready"]          # its venv isn't rebuilt yet
    assert json.load(open(os.path.join(nd, "import-report.json")))["ok"]
    assert rep["people"] == ["alex"]


def test_existing_data_needs_force_and_is_kept(tmp_path):
    src, con = _source(tmp_path)
    out = str(tmp_path / "p.donna")
    migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                   log=lambda *_: None, kdf=FAST)
    con.close()
    new = _where(str(tmp_path / "new"))
    _write(os.path.join(new["donna_data"], "bob", "donna.db"), "")
    with pytest.raises(migrate.MigrateError, match="--force"):
        migrate.import_(out, "pw-123456", where=new, load=False, log=lambda *_: None)
    rep = migrate.import_(out, "pw-123456", where=new, force=True, load=False,
                          agents=False, log=lambda *_: None)
    assert rep["ok"]
    assert os.path.exists(os.path.join(rep["backup"], "donna", "bob", "donna.db"))
    assert os.path.exists(os.path.join(new["donna_data"], "alex", "donna.db"))


def test_wrong_passphrase_changes_nothing(tmp_path):
    src, con = _source(tmp_path)
    out = str(tmp_path / "p.donna")
    migrate.export(out, "right-pass", {"workspace": "none"}, where=src,
                   log=lambda *_: None, kdf=FAST)
    con.close()
    new = _where(str(tmp_path / "new"))
    with pytest.raises(migrate.MigrateError, match="wrong passphrase"):
        migrate.import_(out, "wrong-pass", where=new, load=False, log=lambda *_: None)
    assert not os.path.exists(new["data"])


def test_no_secrets(tmp_path):
    src, con = _source(tmp_path)
    out = str(tmp_path / "p.donna")
    m = migrate.export(out, "pw-123456", {"workspace": "none", "no_secrets": True},
                       where=src, log=lambda *_: None, kdf=FAST)
    con.close()
    assert "env" not in m["sections"]
    new = _where(str(tmp_path / "new"))
    migrate.import_(out, "pw-123456", where=new, agents=False, load=False,
                    log=lambda *_: None)
    assert not os.path.exists(os.path.join(new["donna_data"], "alex", "tokens"))
    assert not os.path.exists(new["env"])
    cfg = json.load(open(os.path.join(new["data"], "config.json")))
    assert cfg["smtp_password"] == "" and cfg["notify_email"] == "a@example.com"


def test_people_json_from_manifest_when_old_install_had_none(tmp_path, monkeypatch):
    src, con = _source(tmp_path)
    os.remove(os.path.join(src["donna_data"], "people.json"))
    out = str(tmp_path / "p.donna")
    m = migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                       log=lambda *_: None, kdf=FAST)
    con.close()
    assert m["people"]["people"]                   # built from this install
    new = _where(str(tmp_path / "new"))
    rep = migrate.import_(out, "pw-123456", where=new, agents=False, load=False,
                          log=lambda *_: None)
    assert rep.get("people_json")
    pj = json.load(open(os.path.join(new["donna_data"], "people.json")))
    assert pj["owner"] in [p["id"] for p in pj["people"]]


def test_unsafe_archive_paths_rejected(tmp_path):
    out = str(tmp_path / "evil.donna")
    with open(out, "wb") as raw:
        enc = migrate.EncryptedWriter(raw, "pw-123456", FAST)
        with tarfile.open(fileobj=enc, mode="w|gz") as tar:
            for name, body in (("manifest.json", json.dumps(
                    {"format": 1, "source": {}, "people": {}}).encode()),
                    ("workspace/../../escape.txt", b"boom")):
                ti = tarfile.TarInfo(name)
                ti.size = len(body)
                tar.addfile(ti, io.BytesIO(body))
        enc.close()
    new = _where(str(tmp_path / "new"))
    with pytest.raises(migrate.MigrateError, match="unsafe path"):
        migrate.import_(out, "pw-123456", where=new, load=False, log=lambda *_: None)
    assert not os.path.exists(str(tmp_path / "escape.txt"))


def test_newer_format_refused(tmp_path):
    raw = io.BytesIO()
    enc = migrate.EncryptedWriter(raw, "pw", FAST)
    enc.write(b"x")
    enc.close()
    blob = raw.getvalue()
    n = int.from_bytes(blob[8:12], "big")
    hdr = json.loads(blob[12:12 + n])
    hdr["format"] = 99
    hb = json.dumps(hdr).encode()
    forged = blob[:8] + len(hb).to_bytes(4, "big") + hb + blob[12 + n:]
    with pytest.raises(migrate.MigrateError, match="newer Donna"):
        migrate.EncryptedReader(io.BytesIO(forged), "pw")


def test_rewrite_prefixes():
    r = migrate._remaps({"home": "/Users/a", "repo": "/Users/a/AJAP",
                         "workspace": "/Users/a/Donna"},
                        {"home": "/Users/b", "repo": "/opt/donna",
                         "workspace": "/Users/b/Donna", "data": "",
                         "donna_data": ""})
    s = ("/Users/a/AJAP/data x /Users/a/AJAP-dev /Users/a/Donna/A /Users/ab "
         "/Users/a /Users/a.bak /Volumes/x/Users/a/f file:///Users/a/f in /Users/a.")
    assert migrate._rewrite(s, r) == (
        "/opt/donna/data x /Users/b/AJAP-dev /Users/b/Donna/A /Users/ab "
        "/Users/b /Users/a.bak /Volumes/x/Users/a/f file:///Users/b/f in /Users/b.")


def test_cli_dry_run_and_inspect(tmp_path, monkeypatch, capsys):
    src, con = _source(tmp_path)
    monkeypatch.setattr(migrate, "places", lambda *a, **k: src)
    monkeypatch.setattr(migrate, "SCRYPT", FAST)
    assert migrate.main_export(["--dry-run", "--workspace", "none"]) == 0
    assert "skipped" in capsys.readouterr().out
    monkeypatch.setenv("DONNA_PASSPHRASE", "pw-123456")
    monkeypatch.setattr(migrate, "_pidfile", lambda: str(tmp_path / "export.pid"))
    out = str(tmp_path / "c.donna")
    assert migrate.main_export(["--out", out, "--workspace", "none"]) == 0
    con.close()
    assert not os.path.exists(str(tmp_path / "export.pid"))
    assert migrate.main_import([out, "--inspect"]) == 0
    shown = capsys.readouterr().out
    assert '"donna-export"' in shown and "sk-test" not in shown
    monkeypatch.setenv("DONNA_PASSPHRASE", "wrong-pass")
    assert migrate.main_import([out, "--inspect"]) == 1


def test_package_yourself_tool(tmp_path, monkeypatch):
    from donna import capabilities as caps
    monkeypatch.setattr(caps, "_owner", lambda: "alex")
    assert "Only Donna's owner" in caps.call("sam", "package_yourself", {})
    seen = {}

    def fake(pid, **kw):
        seen.update(kw, pid=pid)
        return {"out": "/x/donna-1.donna", "passphrase": "abcd-efgh", "pid": 7}
    monkeypatch.setattr(migrate, "start_background", fake)
    txt = caps.call("alex", "package_yourself", {"workspace": "full"})
    assert "abcd-efgh" in txt and "/x/donna-1.donna" in txt
    assert seen == {"pid": "alex", "workspace": "full", "dest": ""}
    # A passphrase the model makes up (or an injected one) is never used.
    caps.call("alex", "package_yourself", {"passphrase": "mine-12345"})
    assert "passphrase" not in seen
    monkeypatch.setattr(migrate, "start_background",
                        lambda pid, **kw: {"error": "already running"})
    assert "already running" in caps.call("alex", "package_yourself", {})


def test_start_background_spawns_export(tmp_path, monkeypatch):
    calls = {}

    class P:
        pid = 4242

    def popen(cmd, **kw):
        calls["cmd"], calls["env"] = cmd, kw["env"]
        assert kw["start_new_session"]
        return P()
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(migrate.subprocess, "Popen", popen)
    r = migrate.start_background("alex", out=str(tmp_path / "o.donna"))
    assert r["pid"] == 4242 and len(r["passphrase"]) == 29
    assert calls["cmd"][-6:] == ["--out", str(tmp_path / "o.donna"),
                                 "--workspace", "light", "--notify", "alex"]
    assert calls["env"]["DONNA_PASSPHRASE"] == r["passphrase"]
    assert "error" in migrate.start_background("alex", dest=str(tmp_path / "nope"))
    # The lock is taken before the child starts: a second call right away
    # (the child hasn't even started Python) is refused, not a second export.
    assert open(migrate._pidfile()).read() == "4242"
    monkeypatch.setattr(migrate, "running", lambda: 4242)
    assert "already being made" in migrate.start_background("alex")["error"]
    # A stale lock (that export died) doesn't block forever.
    monkeypatch.setattr(migrate, "running", lambda: None)
    assert migrate.start_background("alex", out=str(tmp_path / "p.donna"))["pid"] == 4242


def test_hashing_never_comes_up_short(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc")

    class Boom(io.RawIOBase):
        def readinto(self, b):
            raise OSError("disk went away")
    h = migrate._Hashing(open(p, "rb", buffering=0), 10)   # file shrank: 3 < 10
    assert h.read() == b"abc" + bytes(7) and h.short
    h = migrate._Hashing(Boom(), 4)
    assert h.read() == bytes(4) and h.short
    # A partial read inside a block (file shrank after fstat) must not make
    # tar see a short member: read(n) always returns n until `size`.
    h = migrate._Hashing(io.BytesIO(b"a" * 20000), 40000)
    assert len(h.read(16384)) == 16384 and len(h.read(16384)) == 16384
    assert h.short
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("f")
        ti.size = 40000
        tar.addfile(ti, migrate._Hashing(io.BytesIO(b"a" * 20000), 40000))
        ti2 = tarfile.TarInfo("g")
        ti2.size = 1
        tar.addfile(ti2, io.BytesIO(b"z"))
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        assert tar.extractfile("g").read() == b"z"


def test_export_checks_the_file_and_leaves_no_part(tmp_path, monkeypatch):
    src, con = _source(tmp_path)
    out = str(tmp_path / "v.donna")
    monkeypatch.setattr(migrate, "verify", lambda *a: (_ for _ in ()).throw(
        migrate.MigrateError("1 files don't match")))
    with pytest.raises(migrate.MigrateError):
        migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                       log=lambda *_: None, kdf=FAST)
    con.close()
    assert not os.path.exists(out) and not os.path.exists(out + ".part")
    monkeypatch.undo()
    m = migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                       log=lambda *_: None, kdf=FAST)
    assert migrate.verify(out, "pw-123456") > 10
    assert m["changed_while_packing"] == [] and m["skipped_late"] == []


@pytest.mark.parametrize("hdr", [
    b"not json", b'{"format": 1}', b'{"format": 1, "kdf": {"n": 1000, "r": 8, "p": 1, '
    b'"salt": "AAAA"}, "nonce_prefix": "AAAAAAAAAAA="}',
    b'{"format": 1, "kdf": {"n": 1073741824, "r": 8, "p": 1, "salt": "AAAA"}, '
    b'"nonce_prefix": "AAAAAAAAAAA="}', b'[1, 2]', b'{"format": "x"}',
    b'{"format": 1, "kdf": {"n": 1e999, "r": 8, "p": 1, "salt": "AAAA"}, '
    b'"nonce_prefix": "AAAAAAAAAAA="}'])
def test_damaged_headers_are_clean_errors(hdr):
    blob = migrate.MAGIC + len(hdr).to_bytes(4, "big") + hdr
    with pytest.raises(migrate.MigrateError):
        migrate.EncryptedReader(io.BytesIO(blob), "pw")


def test_force_keeps_what_packages_never_carry(tmp_path):
    src, con = _source(tmp_path)
    out = str(tmp_path / "p.donna")
    migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                   log=lambda *_: None, kdf=FAST)
    con.close()
    new = _where(str(tmp_path / "new"))
    _write(os.path.join(new["donna_data"], "bob", "donna.db"), "")
    _write(os.path.join(new["donna_data"], "models", "kokoro.onnx"), "w")
    _write(os.path.join(new["data"], "browser-profile", "Default", "Cookies"), "c")
    os.makedirs(new["launchagents"])
    _write(os.path.join(new["launchagents"], "com.donna.site.plist"), "old")
    rep = migrate.import_(out, "pw-123456", where=new, force=True, load=False,
                          log=lambda *_: None)
    assert sorted(rep["kept_from_backup"]) == ["browser-profile", "donna/models"]
    assert open(os.path.join(new["donna_data"], "models", "kokoro.onnx")).read() == "w"
    assert open(os.path.join(new["donna_data"], "launchagents-before-import",
                             "com.donna.site.plist")).read() == "old"


def test_legacy_package_files_move_to_this_layout(tmp_path):
    src, con = _source(tmp_path)
    _write(os.path.join(src["donna_data"], "secrets", "alex", "school.json"),
           '{"user": "a", "password": "p"}')
    out = str(tmp_path / "p.donna")
    m = migrate.export(out, "pw-123456", {"workspace": "none"}, where=src,
                       log=lambda *_: None, kdf=FAST)
    con.close()
    assert m["layout"] == migrate.LAYOUT
    # Pretend it came from the original install (no layout marker).
    new = _where(str(tmp_path / "new"))
    real_read = migrate.json.loads

    def loads(b, *a, **k):
        o = real_read(b, *a, **k)
        if isinstance(o, dict) and o.get("kind") == "donna-export":
            o.pop("layout", None)
        return o
    migrate.json.loads = loads
    try:
        rep = migrate.import_(out, "pw-123456", where=new, agents=False,
                              load=False, log=lambda *_: None)
    finally:
        migrate.json.loads = real_read
    assert rep["legacy_fixups"] == ["secrets/alex/school.json -> sso.json"]
    assert os.path.exists(os.path.join(new["donna_data"], "secrets", "alex", "sso.json"))
