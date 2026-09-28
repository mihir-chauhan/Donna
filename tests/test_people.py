"""Two people on one Mac: the registry, per-person config and per-person files.

The promise under test: without data/people.json nothing changes, and with a
second person every file one person owns — database, ledger, documents, cover
letters, browser profile, extension copy, port file — is theirs alone.
"""
import json
import os
import socket
import time
from contextlib import closing

import pytest

from ajap import bridge as bridge_mod
from ajap import browser, config, coverletter, ledger, people, profile_file
from ajap.config import AppConfig
from ajap.db import Store


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fresh data folder, asset folder and repo extension for one test."""
    data, asset, ext = tmp_path / "data", tmp_path / "asset", tmp_path / "ext"
    for d in (data, asset, ext):
        d.mkdir()
    (ext / "manifest.json").write_text(json.dumps({"version": "1.0.0"}))
    (ext / "content.js").write_text("// v1")
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "DB_PATH", str(data / "ajap.db"))
    monkeypatch.setattr(config, "DOCS_DIR", str(data / "docs"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(data / "config.json"))
    monkeypatch.setattr(config, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(browser, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(bridge_mod, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(bridge_mod, "PORT_FILE", str(ext / "bridge_port.json"))
    monkeypatch.setenv("AJAP_ASSET_DIR", str(asset))
    return tmp_path


def _two(home, **shared):
    AppConfig(smtp_user="me@gmail.com", smtp_password="pw", email_enabled=True,
              notify_email="me@x.com", review_password_hash="h1",
              **shared).save()
    household = people.Household.load()
    alex = household.add("Alex Kim")
    return household, household.primary, alex


# ---------------------------------------------------------------- registry


def test_without_people_json_there_is_one_implicit_person(home):
    AppConfig(browser_app="Chromium", smtp_user="me@gmail.com").save()
    household = people.Household.load()
    assert not household.explicit and household.ids == ["me"]
    me = household.primary
    assert me.implicit and me.name == "Me"
    assert me.data_dir == config.DATA_DIR
    assert me.asset_dir == str(home / "asset")
    assert me.db_path == config.DB_PATH
    assert me.extension_dir == config.EXTENSION_DIR
    assert me.smtp_user == "me@gmail.com"
    assert not os.path.exists(people.registry_path())


def test_the_implicit_person_runs_with_config_json_unchanged(home):
    shared = AppConfig(browser_app="Google Chrome", autofill_port=40000,
                       smtp_user="me@gmail.com")
    cfg = people.Household.load(shared=shared).primary.config(shared)
    for f in config.dataclasses.fields(AppConfig):
        if f.name not in config.RUNTIME_FIELDS:
            assert getattr(cfg, f.name) == getattr(shared, f.name), f.name
    assert cfg.person_id == "me"
    assert config.db_path_for(cfg) == config.DB_PATH
    assert config.ledger_path_for(cfg) == ledger.default_path()
    assert config.profile_json_path_for(cfg) == profile_file.default_path()
    assert cfg is not shared and shared.person_id == ""


def test_the_implicit_name_comes_from_the_profile(home):
    with closing(Store()) as store:
        store.profile_set("first_name", "Sam")
    assert people.Household.load().primary.name == "Sam"


def test_add_allocates_id_folder_port_and_browser(home):
    household, me, alex = _two(home)
    assert alex.id == "alex-kim" and alex.name == "Alex Kim"
    assert alex.data_dir == os.path.join(config.DATA_DIR, "people", "alex-kim")
    assert alex.asset_dir == os.path.join(alex.data_dir, "asset")
    assert os.path.isdir(alex.docs_dir) and os.path.isdir(alex.asset_dir)
    assert alex.bridge_port == 38767          # 38765 is person 1, 38766 review
    assert alex.browser_app == "AJAP Chromium 2"
    third = household.add("Alex Kim")
    assert third.id == "alex-kim-2" and third.bridge_port == 38768
    assert third.browser_app == "AJAP Chromium 3"
    assert people.Household.load().ids == ["me", "alex-kim", "alex-kim-2"]


def test_ports_skip_a_moved_review_page(home):
    AppConfig(review_port=38767).save()
    alex = people.Household.load().add("Alex")
    assert alex.bridge_port == 38768


def test_a_name_that_slugs_to_me_gets_another_id(home):
    assert people.Household.load().add("Me!").id == "person"
    with pytest.raises(ValueError):
        people.Household.load().add("   ")


def test_people_json_round_trips_with_relative_paths(home):
    _two(home)
    raw = json.load(open(people.registry_path()))["people"]
    assert raw[0]["id"] == "me" and raw[0]["data_dir"] == ""
    assert raw[0]["asset_dir"] == ""
    assert raw[1]["data_dir"] == os.path.join("people", "alex-kim")
    assert raw[1]["asset_dir"] == os.path.join("people", "alex-kim", "asset")
    again = people.Household.load()
    assert again.explicit
    assert again.get("alex-kim") == people.Household.load().get("alex-kim")
    assert again.get("alex-kim").data_dir == os.path.join(
        config.DATA_DIR, "people", "alex-kim")
    assert not os.path.exists(people.registry_path() + ".tmp")


def test_first_save_moves_person_one_email_out_of_config_json(home):
    household, me, alex = _two(home)
    entry = json.load(open(people.registry_path()))["people"][0]
    assert entry["smtp_user"] == "me@gmail.com"
    assert entry["smtp_password"] == "pw" and entry["email_enabled"] is True
    assert entry["review_password_hash"] == "h1"
    shared = AppConfig.load()
    alex_cfg = people.Household.load().get("alex-kim").config(shared)
    assert alex_cfg.smtp_user == "" and not alex_cfg.email_enabled
    assert alex_cfg.review_password_hash == ""
    assert alex_cfg.autofill_port == 38767
    assert alex_cfg.browser_app == "AJAP Chromium 2"
    # From now on the entry, not config.json, decides person 1's email.
    people.Household.load().update("me", smtp_user="new@gmail.com")
    assert people.effective_config("me").smtp_user == "new@gmail.com"


def test_remove_keeps_data_unless_asked_and_never_removes_person_one(home):
    household, me, alex = _two(home)
    with pytest.raises(ValueError):
        household.remove("me")
    household.remove("alex-kim")
    assert os.path.isdir(alex.data_dir)
    assert people.Household.load().ids == ["me"]
    bo = household.add("Bo")
    household.remove("bo", delete_data=True)
    assert not os.path.exists(bo.data_dir)
    with pytest.raises(KeyError):
        household.remove("nobody")


def test_update_refuses_unknown_settings(home):
    household, _, _ = _two(home)
    with pytest.raises(ValueError):
        household.update("alex-kim", engine="api")


# ---------------------------------------------------------------- config


def test_runtime_fields_are_never_saved_and_ignored_on_load(home):
    path = str(home / "c.json")
    AppConfig(person_id="x", data_dir="/elsewhere", engine="api").write(path)
    raw = json.load(open(path))
    assert not set(config.RUNTIME_FIELDS) & set(raw)
    raw.update(person_id="evil", data_dir="/evil", extension_dir="/evil")
    json.dump(raw, open(path, "w"))
    cfg = AppConfig.load(path)
    assert cfg.engine == "api" and cfg.data_dir == "" and cfg.person_id == ""


def test_saving_a_person_config_splits_it(home):
    _two(home, submit_mode="manual")
    cfg = people.effective_config("alex-kim")
    cfg.smtp_user, cfg.submit_mode = "alex@gmail.com", "auto"
    cfg.save()
    on_disk = AppConfig.load()
    assert on_disk.submit_mode == "auto"               # shared: everyone
    assert on_disk.smtp_user == "me@gmail.com"         # untouched
    assert on_disk.autofill_port == 38765
    assert people.effective_config("alex-kim").smtp_user == "alex@gmail.com"
    assert people.effective_config("me").smtp_user == "me@gmail.com"


def test_a_person_config_without_people_json_saves_normally(home):
    cfg = people.effective_config()
    cfg.smtp_user = "me@gmail.com"
    cfg.save()
    assert AppConfig.load().smtp_user == "me@gmail.com"
    assert not os.path.exists(people.registry_path())


# ---------------------------------------------------------------- files


def test_two_people_share_no_files(home):
    _, me, alex = _two(home)
    shared = AppConfig.load()
    a, b = me.config(shared), alex.config(shared)
    derived = [config.db_path_for, config.docs_dir_for,
               config.cover_letters_dir_for, config.browser_profile_dir_for,
               config.extension_dir_for, config.ledger_path_for,
               config.profile_json_path_for, config.data_dir_for,
               config.asset_dir_for]
    for fn in derived:
        assert fn(a) != fn(b), fn.__name__
        assert fn(b).startswith(alex.data_dir), fn.__name__
    assert config.db_path_for(a) == config.DB_PATH
    assert a.browser_profile_dir == os.path.join(config.DATA_DIR, "browser-profile")
    assert people.Person("me").port_file != alex.port_file

    with closing(Store.for_config(b)) as sb, closing(me.store()) as sa:
        assert sb.db_path == alex.db_path and sb.data_dir == alex.data_dir
        sa.profile_set("first_name", "Sam")
        assert sb.profile_all() == {}
        listing = {"id": "L1", "company": "Acme"}
        path = coverletter.write_file("Dear Acme,\n\nHello.", {}, listing,
                                      data_dir=sb.data_dir)
        assert path.startswith(alex.cover_letters_dir)
        assert coverletter.file_path("L1", data_dir=sb.data_dir) == path
        assert coverletter.file_path("L1") is None

    ledger.Ledger(config.ledger_path_for(b)).record(
        {"url": "https://x.com/jobs/1234", "company": "Acme"}, submitted=True)
    assert ledger.Ledger(config.ledger_path_for(b)).has("https://x.com/jobs/1234")
    assert not ledger.Ledger(config.ledger_path_for(a)).has(
        "https://x.com/jobs/1234")


def test_a_person_store_purges_its_own_letters(home):
    _, _, alex = _two(home)
    with closing(alex.store()) as store:
        folder = coverletter.default_dir("old", data_dir=store.data_dir)
        os.makedirs(folder)
        store.upsert_listing({"id": "old", "url": "https://x.com/jobs/1", "company": "A",
                              "title": "T", "source": "t"}, "queued")
        store.save_application("old", cover_letter="x",
                               submitted_at=time.time() - 30 * 86400)
        assert store.purge_old_recaps(7) == 1
    assert not os.path.exists(folder)


def test_profile_import_reads_the_persons_asset_folder(home):
    _, me, alex = _two(home)
    (home / "asset" / "Resume.pdf").write_bytes(b"%PDF me")
    with open(alex.profile_json_path, "w") as fh:
        json.dump({"personal": {"first_name": "Alex"},
                   "documents": {"resume": "asset/Resume.pdf"}}, fh)
    with open(os.path.join(alex.asset_dir, "Resume.pdf"), "wb") as fh:
        fh.write(b"%PDF alex")
    with closing(alex.store()) as store:
        result = profile_file.apply_to_store(store, asset_dir=alex.asset_dir)
        assert result["path"] == alex.profile_json_path
        assert store.profile_all()["first_name"] == "Alex"
        assert [d["path"] for d in store.docs()] == [
            os.path.join(alex.asset_dir, "Resume.pdf")]


# ---------------------------------------------------------------- extension


def test_extension_copy_is_synced_and_keeps_its_port_file(home):
    _, _, alex = _two(home)
    assert people.sync_extension(alex) is True
    assert open(os.path.join(alex.extension_dir, "content.js")).read() == "// v1"
    with open(alex.port_file, "w") as fh:
        json.dump({"port": 38767}, fh)
    assert people.sync_extension(alex) is False               # same version
    (home / "ext" / "manifest.json").write_text(json.dumps({"version": "1.0.1"}))
    (home / "ext" / "content.js").write_text("// v2")
    assert people.sync_extension(alex) is True
    assert open(os.path.join(alex.extension_dir, "content.js")).read() == "// v2"
    assert json.load(open(alex.port_file)) == {"port": 38767}
    assert not os.path.exists(os.path.join(str(home / "ext"), people.COPY_MARKER))


def test_sync_never_replaces_a_folder_it_did_not_make(home, tmp_path):
    other = tmp_path / "data" / "someone-elses"
    other.mkdir()
    (other / "manifest.json").write_text(json.dumps({"version": "0.1"}))
    assert people.sync_extension_dir(str(other)) is False
    assert json.load(open(other / "manifest.json")) == {"version": "0.1"}
    # Person 1's extension is the repo's own folder: never copied onto itself.
    assert people.sync_managed_extension(config.EXTENSION_DIR) is False
    assert not people.is_managed_extension("/somewhere/else")


def _free_port() -> int:
    with closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_bridge_writes_the_port_into_the_persons_extension(home):
    _, me, alex = _two(home)
    cfg = alex.config(AppConfig.load())
    cfg.autofill_port = _free_port()
    bridge = bridge_mod.Bridge.for_config(cfg)
    assert bridge.state.db_path == alex.db_path
    assert bridge.port_file == alex.port_file
    assert bridge.start()
    try:
        assert json.load(open(alex.port_file)) == {"port": cfg.autofill_port}
        assert not os.path.exists(bridge_mod.PORT_FILE)      # person 1's
        assert os.path.exists(os.path.join(alex.extension_dir, "manifest.json"))
        assert bridge_mod.manifest_version(alex.extension_dir) == "1.0.0"
    finally:
        bridge.stop()


def test_bridge_serves_the_persons_cover_letter(home):
    _, _, alex = _two(home)
    listing = {"id": "L9", "company": "Acme"}
    path = coverletter.write_file("Dear Acme,\n\nHi.", {}, listing,
                                  data_dir=alex.data_dir)
    bridge = bridge_mod.Bridge(port=0, db_path=alex.db_path,
                               data_dir=alex.data_dir)
    bridge.state.url = "https://x.com/jobs/9"
    assert bridge.state.file_for("cover_letter", "L9") == path
    person_one = bridge_mod.Bridge(port=0)
    person_one.state.url = "https://x.com/jobs/9"
    assert person_one.state.file_for("cover_letter", "L9") is None


# ---------------------------------------------------------------- browser


def test_each_person_opens_their_own_browser_profile_and_extension(home, monkeypatch):
    _, me, alex = _two(home)
    shared = AppConfig.load()
    calls = []
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser, "_open_mac", lambda cmd, app: calls.append(cmd) or True)
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser, "supports_extension_flag", lambda app: True)
    for person in (me, alex):
        cfg = person.config(shared)
        assert browser.open_window("https://x.com/jobs/1", cfg=cfg, settle_secs=0)
    mine, theirs = calls
    assert mine[mine.index("-na") + 1] == "Chromium"
    assert theirs[theirs.index("-na") + 1] == "AJAP Chromium 2"
    assert f"--user-data-dir={me.browser_profile_dir}" in mine
    assert f"--load-extension={config.EXTENSION_DIR}" in mine
    assert f"--user-data-dir={alex.browser_profile_dir}" in theirs
    assert f"--load-extension={alex.extension_dir}" in theirs
    # Launching synced the copy it loads.
    assert os.path.exists(os.path.join(alex.extension_dir, "manifest.json"))


def test_a_renamed_chromium_copy_is_found_and_treated_as_chromium(tmp_path, monkeypatch):
    import plistlib
    bundle = tmp_path / "AJAP Chromium 2.app" / "Contents"
    (bundle / "MacOS").mkdir(parents=True)
    (bundle / "MacOS" / "Chromium").write_text("")
    with open(bundle / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleExecutable": "Chromium",
                       "CFBundleIdentifier": "org.chromium.Chromium.ajap-x"}, fh)
    monkeypatch.setattr(browser, "APP_DIRS", (str(tmp_path),))
    assert browser.app_bundle("AJAP Chromium 2") == str(tmp_path / "AJAP Chromium 2.app")
    assert browser.app_binary("AJAP Chromium 2") == str(bundle / "MacOS" / "Chromium")
    assert browser.supports_extension_flag("AJAP Chromium 2")
    assert browser.supports_extension_flag("Chromium")
    assert not browser.supports_extension_flag("Google Chrome")
    assert not browser.supports_extension_flag("Missing App")
    assert people.app_bundle_id(str(tmp_path / "AJAP Chromium 2.app")) \
        == "org.chromium.Chromium.ajap-x"


class _Done:
    def __init__(self, code=0):
        self.returncode, self.stdout, self.stderr = code, "", ""


def test_make_browser_app_copies_renames_signs_and_registers(tmp_path):
    source = tmp_path / "Chromium.app"
    source.mkdir()
    ran = []

    def run(cmd, **kw):
        ran.append(cmd)
        if cmd[0] == "ditto":
            os.makedirs(cmd[2])
        # CFBundleDisplayName is not in Chromium's plist: Set fails, Add runs.
        missing = cmd[0] == people.PLISTBUDDY and "Set :CFBundleDisplayName" in cmd[2]
        return _Done(1 if missing else 0)

    path = people.make_browser_app("AJAP Chromium 2", slug="alex", source=str(source),
                                   dest_dir=str(tmp_path / "Apps"), run=run)
    assert path == str(tmp_path / "Apps" / "AJAP Chromium 2.app")
    plist = os.path.join(path, "Contents", "Info.plist")
    assert ran[0] == ["ditto", str(source), path]
    assert [people.PLISTBUDDY, "-c",
            "Set :CFBundleIdentifier org.chromium.Chromium.ajap-alex", plist] in ran
    assert [people.PLISTBUDDY, "-c", "Set :CFBundleName AJAP Chromium 2", plist] in ran
    assert [people.PLISTBUDDY, "-c",
            "Add :CFBundleDisplayName string AJAP Chromium 2", plist] in ran
    assert ["codesign", "--force", "--deep", "--sign", "-", path] in ran
    assert [people.LSREGISTER, "-f", path] in ran

    # Made already: kept, not copied again.
    ran.clear()
    people.make_browser_app("AJAP Chromium 2", slug="alex", source=str(source),
                            dest_dir=str(tmp_path / "Apps"), run=run)
    assert not any(cmd[0] == "ditto" for cmd in ran)


def test_make_browser_app_reports_failures(tmp_path):
    with pytest.raises(RuntimeError, match="install Chromium"):
        people.make_browser_app("X", source=str(tmp_path / "none.app"))
    source = tmp_path / "Chromium.app"
    source.mkdir()

    def run(cmd, **kw):
        if cmd[0] == "ditto":
            os.makedirs(cmd[2])
        return _Done(1 if cmd[0] == "codesign" else 0)
    with pytest.raises(RuntimeError, match="re-signing"):
        people.make_browser_app("X", source=str(source), dest_dir=str(tmp_path),
                                run=run)


# ---------------------------------------------------------------- CLI


def test_cli_people_add_and_list(home, monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ajap_main", os.path.join(config.PROJECT_ROOT, "main.py"))
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    monkeypatch.setattr(main.sys, "argv", ["main.py", "people", "add", "Alex"])
    main.main()
    assert "added 'alex'" in capsys.readouterr().out
    monkeypatch.setattr(main.sys, "argv", ["main.py", "people", "list"])
    main.main()
    out = capsys.readouterr().out
    assert "alex" in out and "AJAP Chromium 2" in out and "38767" in out
    monkeypatch.setattr(main.sys, "argv", ["main.py", "status", "--person", "alex"])
    main.main()
    assert "{}" in capsys.readouterr().out


def test_a_controller_for_a_person_uses_their_files_and_browser(home, monkeypatch):
    from ajap import controller as controller_mod
    _, _, alex = _two(home)
    cfg = alex.config(AppConfig.load())
    cfg.enable_autofill_bridge = False
    ctl = controller_mod.Controller(lambda: None, lambda: None, cfg=cfg)
    assert ctl.ledger.path == alex.ledger_path
    assert ctl._db_path() == alex.db_path
    opened = []
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **kw: opened.append(kw) or True)
    ctl._open({"url": "https://x.com/jobs/1"})
    assert opened[0]["app"] == "AJAP Chromium 2" and opened[0]["cfg"] is cfg


def test_doctor_names_the_fix_for_a_missing_browser_copy(home, monkeypatch):
    from ajap import doctor
    _, _, alex = _two(home, enable_autofill_bridge=False, review_enabled=False,
                      enable_jobfinder=False, use_local_ai=False)
    rows = []
    monkeypatch.setattr(doctor.Report, "add",
                        lambda self, status, name, detail="", fix="":
                        rows.append((status, name, detail, fix)) or status)
    monkeypatch.setattr(doctor.Report, "render", lambda self: 0)
    monkeypatch.setattr(doctor.browser, "app_exists", lambda app: app == "Chromium")
    doctor.run_all()
    browser_rows = {name: (status, fix) for status, name, _d, fix in rows
                    if name.endswith("browser")}
    assert browser_rows["Me: browser"][0] == doctor.OK
    status, fix = browser_rows["Alex Kim: browser"]
    assert status == doctor.FAIL
    assert fix == "create it: python3 main.py people browser alex-kim"
    assert not any("Alex Kim: extension loading" == r[1] for r in rows)


def test_relative_resume_source_resolves_inside_each_persons_folder(tmp_path):
    """Person 2's "asset/resume.tex" is their own file, never person 1's."""
    from ajap import deterministic
    from ajap.config import AppConfig
    mine, theirs = tmp_path / "me", tmp_path / "people" / "p2"
    for root, text in ((mine, "person one"), (theirs, "person two")):
        (root / "asset").mkdir(parents=True)
        (root / "asset" / "resume.tex").write_text(text)

    class NoDocs:
        def docs(self):
            return []

    for root, text in ((mine, "person one"), (theirs, "person two")):
        cfg = AppConfig(asset_dir=str(root / "asset"),
                        resume_source_path="asset/resume.tex")
        assert deterministic.load_resume_text(NoDocs(), cfg) == text
