"""asset/profile.json -> the flat profile the autofill pass reads.

The mapping is the whole point, so it is tested key by key: a value that lands
under the wrong name is silently never used, and the symptom is an empty form
rather than an error. The two conversions carry the most risk, because both look
fine in the file and wrong on a dropdown.
"""
import json

import pytest

from ajap import profile_file
from ajap.fieldmap import derived_profile
from ajap.profile_file import apply_to_store, pretty_month, to_profile


def _data(**overrides):
    base = {
        "personal": {
            "first_name": "Tran Mai Linh", "last_name": "Lee",
            "full_name": "Mai Linh (Sam) Tran Lee",
            "email": "sam.lee@example.com", "phone": "2175550143",
            "phone_country_code": "+1", "city": "Springfield",
            "state": "IL", "country": "United States",
            "linkedin": "https://linkedin.com/in/x",
            "github": "https://github.com/x", "website": "",
        },
        "eeo": {"gender": "Female", "race": "Asian",
                "hispanic_or_latino": "No", "veteran_status": "No",
                "disability_status": "No"},
        "work_authorization": {"work_authorization": "Yes",
                               "needs_sponsorship": "Yes"},
        "documents": {"resume": "asset/Resume.pdf"},
        "education": [{"school": "State University", "degree": "B.S.",
                       "major": "Computer Science", "gpa": "3.62",
                       "grad_date": "2027-05"}],
        "skills": {"languages": ["Python", "Java"]},
    }
    base.update(overrides)
    return base


# ------------------------------------------------------------------- mapping

def test_identity_and_contact_fields_land_on_the_right_keys():
    out = to_profile(_data())
    assert out["first_name"] == "Tran Mai Linh"
    assert out["last_name"] == "Lee"
    assert out["email"] == "sam.lee@example.com"
    assert out["phone"] == "2175550143"
    assert out["city"] == "Springfield"


def test_the_name_split_in_the_file_wins_over_the_derived_one():
    """derived_profile guesses first/last by splitting on spaces, which gets a
    family-name-first name wrong. An explicit split in the file must survive."""
    out = derived_profile(to_profile(_data()))
    assert out["first_name"] == "Tran Mai Linh"
    assert out["last_name"] == "Lee"


def test_education_is_taken_from_the_current_school():
    out = to_profile(_data())
    assert out["school"] == "State University"
    assert out["degree"] == "B.S."
    assert out["major"] == "Computer Science"
    assert out["gpa"] == "3.62"


def test_eeo_and_work_authorization_are_carried_across():
    out = to_profile(_data())
    for key in ("gender", "race", "veteran_status", "disability_status",
                "work_authorization", "needs_sponsorship"):
        assert out[key], key


def test_empty_values_are_left_unset_rather_than_blanked():
    """An absent key must not overwrite something typed into the GUI."""
    out = to_profile(_data())
    assert "website" not in out


# --------------------------------------------------------------- conversions

def test_graduation_date_becomes_a_month_name():
    """Dropdowns offer 'May 2027'; expand_value can still recover the bare year
    from it, so the human form matches strictly more options than ISO."""
    assert to_profile(_data())["grad_date"] == "May 2027"


@pytest.mark.parametrize("raw,expected", [
    ("2027-05", "May 2027"), ("2026-01", "January 2026"),
    ("2027-12", "December 2027"), ("May 2027", "May 2027"),
    ("2027", "2027"), ("", ""), ("2027-13", "2027-13"),
])
def test_pretty_month_handles_what_it_is_given(raw, expected):
    assert pretty_month(raw) == expected


def test_school_priority_defaults_to_the_exact_school_name():
    """This is what stops a campus dropdown drifting from 'State University'
    to 'State University - Eastfield'."""
    assert to_profile(_data())["school_options_priority"] == "State University"


def test_an_explicit_school_priority_is_respected():
    data = _data()
    data["education"][0]["school_options_priority"] = "State University, University"
    assert to_profile(data)["school_options_priority"] == "State University, University"


def test_missing_education_does_not_crash():
    data = _data()
    data["education"] = []
    out = to_profile(data)
    assert "school" not in out
    assert out["email"]          # the rest still loads


# ------------------------------------------------------------------ the store

def test_loading_writes_the_profile_and_registers_the_resume(store, tmp_path):
    resume = tmp_path / "Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    data = _data()
    data["documents"]["resume"] = str(resume)

    result = apply_to_store(store, data)
    saved = store.profile_all()
    assert saved["email"] == "sam.lee@example.com"
    assert saved["grad_date"] == "May 2027"
    assert result["count"] == len(result["fields"])
    assert [d["path"] for d in store.docs()] == [str(resume)]
    assert result["warnings"] == []


def test_loading_twice_does_not_duplicate_the_resume(store, tmp_path):
    resume = tmp_path / "Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    data = _data()
    data["documents"]["resume"] = str(resume)
    apply_to_store(store, data)
    apply_to_store(store, data)
    assert len(store.docs()) == 1


def test_a_missing_resume_is_a_warning_not_a_failure(store):
    data = _data()
    data["documents"]["resume"] = "asset/does-not-exist.pdf"
    result = apply_to_store(store, data)
    assert store.profile_all()["email"]              # everything else loaded
    assert any("not found" in w for w in result["warnings"])


def test_blank_eeo_answers_are_called_out(store):
    """Silent otherwise: the form just parks, which looks like a broken fill."""
    data = _data()
    data["eeo"] = {}
    result = apply_to_store(store, data)
    assert "gender" in result["warnings"]
    assert "veteran_status" in result["warnings"]


def test_a_field_typed_into_the_gui_survives_a_load(store):
    store.profile_set("compensation_expectations", "flexible")
    apply_to_store(store, _data())
    assert store.profile_all()["compensation_expectations"] == "flexible"


# --------------------------------------------------------------- file errors

def test_a_missing_file_says_where_it_looked(tmp_path):
    with pytest.raises(FileNotFoundError, match="no profile file"):
        profile_file.load(str(tmp_path / "nope.json"))


def test_bad_json_says_so(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("{ not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        profile_file.load(str(path))


def test_the_real_file_loads():
    """The one actually shipped in asset/ must parse and map.

    Deliberately bypasses default_path(), which conftest redirects to a temp
    directory — that isolation is what stops tests writing to the real ledger,
    but it would also make this test silently check nothing.
    """
    import os
    path = os.path.join(profile_file.REPO_ROOT, "asset", "profile.json")
    if not os.path.exists(path):
        pytest.skip("no asset/profile.json in this checkout")
    out = to_profile(json.load(open(path)))
    assert out.get("email"), "the shipped profile has no email"
    assert out.get("school"), "the shipped profile has no school"
    assert out.get("first_name") and out.get("last_name")
    assert " " not in out["grad_date"].split()[-1]   # "May 2027", not "2027-05"


# ------------------------------------------------- launching with the extension

def test_only_chromium_can_self_load_the_extension():
    """Branded Chrome ignores --load-extension, which is why it needs the manual
    chrome://extensions step and Chromium does not."""
    from ajap import browser
    assert browser.supports_extension_flag("Chromium") is True
    assert browser.supports_extension_flag("Google Chrome") is False
    assert browser.supports_extension_flag("") is False


def test_the_launch_passes_the_extension_and_a_persistent_profile(monkeypatch,
                                                                  tmp_path):
    from ajap import browser
    calls = []
    monkeypatch.setattr(browser.os.path, "exists", lambda p: True)
    monkeypatch.setattr(browser.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(browser.os, "makedirs", lambda p, exist_ok=False: None)
    monkeypatch.setattr(browser.subprocess, "Popen",
                        lambda cmd, **kw: calls.append(cmd))
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)

    assert browser.launch_with_extension("https://x.com/1", app="Chromium",
                                         extension_dir="/ext",
                                         profile_dir=str(tmp_path)) is True
    cmd = calls[0]
    assert "--load-extension=/ext" in cmd
    assert f"--user-data-dir={tmp_path}" in cmd
    assert cmd[-1] == "https://x.com/1"


def test_a_missing_extension_directory_refuses_to_launch(monkeypatch):
    from ajap import browser
    monkeypatch.setattr(browser.os.path, "exists", lambda p: True)
    monkeypatch.setattr(browser.os.path, "isdir", lambda p: False)
    assert browser.launch_with_extension("https://x.com/1", app="Chromium",
                                         extension_dir="/nope") is False
