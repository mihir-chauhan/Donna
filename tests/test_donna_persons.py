"""People are configuration: data/donna/people.json (donna/persons.py)."""
import json
import os

import pytest

from donna import persons


@pytest.fixture
def data(tmp_path, monkeypatch):
    """An empty Donna data dir that persons reads (no fixture file)."""
    d = tmp_path / "donna"
    d.mkdir()
    monkeypatch.setenv("DONNA_DATA_DIR", str(d))
    monkeypatch.delenv("DONNA_PEOPLE_FILE", raising=False)
    ajap = tmp_path / "ajap"
    ajap.mkdir()
    from ajap import config as ajap_config
    monkeypatch.setattr(ajap_config, "DATA_DIR", str(ajap))
    persons.reset()
    yield d
    persons.reset()


def write(d, cfg):
    (d / "people.json").write_text(json.dumps(cfg))
    persons.reset()


TWO = {"version": 1, "owner": "alex", "people": [
    {"id": "alex", "name": "Alex", "contact": "Alex Rivera", "calendar": "outlook",
     "handles": ["+15555550100"], "findmy_name": "Alex R."},
    {"id": "me", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}


def test_fixture_people_are_the_test_default():
    persons.reset()
    assert persons.IDS == ("alex", "me")
    assert persons.owner() == "alex" and persons.OWNER == "alex"
    assert persons.get("alex").contact == "Alex Rivera"
    assert persons.get("me").name == "Sam"
    assert persons.calendar_route("alex") == "outlook"
    assert persons.calendar_route("me") == "google"


def test_reads_people_json(data):
    write(data, TWO)
    a = persons.get("alex")
    assert (a.name, a.contact, a.calendar, a.handles, a.findmy_name) == (
        "Alex", "Alex Rivera", "outlook", ("+15555550100",), "Alex R.")
    assert a.workspace == os.path.join(persons.workspace_root(), "Alex")
    assert persons.get("me").findmy_name == "Sam Lee"      # default: contact
    assert persons.other("alex").id == "me" and persons.other("me").id == "alex"
    assert [p.id for p in persons.others("alex")] == ["me"]
    assert set(persons.PEOPLE) == {"alex", "me"}
    assert persons.by_name("sam") == "me" and persons.by_name("Alex Rivera") == "alex"


def test_one_person_degrades_gracefully(data):
    write(data, {"version": 1, "owner": "solo", "people": [
        {"id": "solo", "name": "Jo", "contact": "Jo Example", "calendar": "none"}]})
    assert persons.IDS == ("solo",)
    assert persons.other("solo") is None and persons.others("solo") == []
    assert persons.calendar_route("solo") == "none"
    from donna import brain
    assert brain._others_line("solo") == ""


def test_owner_defaults_to_the_first_person(data):
    write(data, {"people": [{"id": "x", "name": "X"}, {"id": "y", "name": "Y"}]})
    assert persons.owner() == "x"
    assert persons.get("y").contact == "Y" and persons.get("y").calendar == "none"


def test_file_is_reread_when_it_changes(data):
    write(data, TWO)
    assert persons.IDS == ("alex", "me")
    cfg = dict(TWO, people=TWO["people"][:1])
    p = data / "people.json"
    p.write_text(json.dumps(cfg))
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert persons.IDS == ("alex",)


@pytest.mark.parametrize("bad, why", [
    ({"people": []}, "non-empty"),
    ({"people": [{"id": "a"}]}, "name"),
    ({"people": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]}, "duplicate"),
    ({"people": [{"id": "a", "name": "A", "calendar": "icloud"}]}, "calendar"),
    ({"owner": "zz", "people": [{"id": "a", "name": "A"}]}, "owner"),
    ({"people": [{"id": "../x", "name": "A"}]}, "bad person id"),
])
def test_invalid_config_is_rejected(data, bad, why):
    with pytest.raises(ValueError, match=why):
        persons.validate(bad)
    write(data, bad)
    with pytest.raises(persons.NotConfigured, match="onboard"):
        persons.ids()


def test_missing_config_says_run_onboard(data):
    with pytest.raises(persons.NotConfigured, match="python -m donna onboard"):
        persons.ids()
    assert not persons.configured()


def test_falls_back_to_ajap_people_registry(data, tmp_path):
    (tmp_path / "ajap" / "people.json").write_text(json.dumps({"people": [
        {"id": "me", "name": "Sam Lee", "imessage_contact": "Sam Lee"},
        {"id": "alex", "name": "Alex"}]}))
    persons.reset()
    assert persons.IDS == ("me", "alex")
    assert persons.owner() == "me"
    assert persons.get("me").name == "Sam" and persons.get("me").contact == "Sam Lee"
    assert persons.get("alex").contact == "Alex"


def test_dump_roundtrip_keeps_the_format(data):
    path = persons.dump(TWO, root=str(data))
    raw = json.loads(open(path).read())
    assert raw["version"] == 1 and raw["owner"] == "alex"
    assert raw["people"][0] == TWO["people"][0]
    assert raw["people"][1] == {"id": "me", "name": "Sam", "contact": "Sam Lee",
                                "calendar": "google"}       # optional keys left out
    assert persons.IDS == ("alex", "me")


def test_settings_defaults_follow_the_owner(data):
    write(data, TWO)
    from donna import settings
    assert settings.Settings().call_people == ["alex"]
    write(data, dict(TWO, owner="me"))
    assert settings.Settings().call_people == ["me"]


def test_daemon_builds_a_stand_in_ajap_person(data):
    """Someone in people.json but not in AJAP's registry still gets a
    Messages contact and handle: Donna works with no job applier set up."""
    write(data, TWO)
    from donna import daemon
    cfg = daemon.ajap_config_for("alex")
    assert cfg.person_id == "alex"
    assert cfg.imessage_contact == "Alex Rivera"
    assert cfg.imessage_handle == "+15555550100"
    cfg2 = daemon.ajap_config_for("me")         # AJAP's implicit person 1
    assert cfg2.imessage_contact == "Sam Lee"


def test_daemon_refuses_to_start_without_people(data, capsys):
    from donna import daemon
    assert daemon.run(str(data)) == 2
    assert "python -m donna onboard" in capsys.readouterr().err
