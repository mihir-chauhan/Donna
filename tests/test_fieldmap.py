"""Deterministic field mapping.

The strictness here is deliberate: every field this module declines to fill is
handed to the model, which is slower but correct. Every field it fills *wrongly*
is submitted to a real employer under the applicant's name.
"""
from ajap.fieldmap import (derived_profile, expand_value, match_option, plan,
                           profile_key_for, summarize, wants_resume)

PROFILE = {
    "full_name": "Alex Rivera",
    "email": "alex.rivera@example.com",
    "phone": "5551234567",
    "city": "Springfield",
    "state": "Indiana",
    "zip": "62701",
    "country": "USA",
    "linkedin": "https://www.linkedin.com/in/alexrivera",
    "github": "https://github.com/alexrivera/",
    "school": "State University",
    "major": "Computer Science",
    "gpa": "3.8",
    "work_authorization": "Yes",
    "needs_sponsorship": "No",
}

UNIVERSITY_PRIORITY = ["State University - Springfield", "State University"]


def _field(idx=0, **kw):
    base = {"idx": idx, "tag": "input", "type": "text", "label": "",
            "name": "", "id": "", "placeholder": "", "autocomplete": ""}
    base.update(kw)
    return base


# ------------------------------------------------------------- name splitting

def test_full_name_splits_into_first_and_last():
    d = derived_profile({"full_name": "Alex Rivera"})
    assert d["first_name"] == "Alex"
    assert d["last_name"] == "Rivera"


def test_multi_word_surnames_stay_intact():
    d = derived_profile({"full_name": "Ana Maria Diaz Ruiz"})
    assert d["first_name"] == "Ana"
    assert d["last_name"] == "Maria Diaz Ruiz"


# ------------------------------------------------------------- field matching

def test_autocomplete_beats_a_misleading_label():
    """'Name' next to autocomplete=given-name means first name, not full name."""
    assert profile_key_for(
        _field(label="Name", autocomplete="given-name")) == "first_name"


def test_labels_map_when_there_is_no_autocomplete():
    cases = {
        "First Name": "first_name", "Last Name": "last_name",
        "Email Address": "email", "Phone Number": "phone",
        "LinkedIn Profile": "linkedin", "GitHub Link": "github",
        "School": "school", "Major / Field of Study": "major",
        "Cumulative GPA": "gpa", "Expected Graduation": "grad_date",
    }
    for label, expected in cases.items():
        assert profile_key_for(_field(label=label)) == expected, label


def test_name_and_id_are_used_when_the_label_is_missing():
    assert profile_key_for(_field(name="candidate_first_name")) == "first_name"
    assert profile_key_for(_field(id="applicant-email")) == "email"


def test_judgment_questions_are_never_autofilled():
    for label in ("Why do you want to work here?",
                  "Desired salary", "Cover letter",
                  "Tell us about a project you're proud of"):
        assert profile_key_for(_field(label=label)) is None, label


def test_unknown_fields_return_nothing_rather_than_guessing():
    assert profile_key_for(_field(label="Favourite colour")) is None


# --------------------------------------------------------- option matching

def test_exact_option_wins():
    options = [{"value": "1", "text": "Indiana"}, {"value": "2", "text": "Illinois"}]
    assert match_option("Indiana", options)["value"] == "1"


def test_option_matching_ignores_case_and_punctuation():
    options = [{"value": "us", "text": "U.S.A."}]
    assert match_option("usa", options)["value"] == "us"


def test_priority_list_beats_a_plain_exact_match():
    """The University case: plain 'State University' exists, but Springfield wins."""
    options = [
        {"value": "a", "text": "Metro University-State University - Eastfield"},
        {"value": "b", "text": "State University"},
        {"value": "c", "text": "State University - Lakeshore"},
        {"value": "d", "text": "State University - Springfield"},
    ]
    assert match_option("State University", options, UNIVERSITY_PRIORITY)["value"] == "d"


def test_priority_falls_through_to_the_next_entry_when_absent():
    options = [{"value": "a", "text": "State University"},
               {"value": "b", "text": "State University Online"}]
    assert match_option("State University", options, UNIVERSITY_PRIORITY)["value"] == "a"


def test_a_near_miss_is_refused_rather_than_guessed():
    """Substring matching here is exactly how you apply to the wrong campus."""
    options = [{"value": "a", "text": "State University - Eastfield"},
               {"value": "b", "text": "State University Westbrook"}]
    assert match_option("State University", options) is None


def test_yes_no_synonyms_resolve():
    options = [{"value": "1", "text": "Yes, I am authorized"},
               {"value": "2", "text": "No"}]
    assert match_option("Yes", options)["value"] == "1"
    assert match_option("No", options)["value"] == "2"


# ------------------------------------------------------------------ planning

def test_plan_fills_the_obvious_text_fields():
    fields = [_field(0, label="First Name"), _field(1, label="Last Name"),
              _field(2, label="Email", type="email"),
              _field(3, label="Phone", type="tel")]
    result = plan(fields, PROFILE)
    filled = {a["key"]: a["value"] for a in result["actions"]}
    assert filled["first_name"] == "Alex"
    assert filled["last_name"] == "Rivera"
    assert filled["email"] == PROFILE["email"]
    assert not result["unfilled"]


def test_plan_selects_the_right_campus():
    fields = [_field(0, label="School", tag="select", type="select", options=[
        {"value": "x", "text": "State University"},
        {"value": "y", "text": "State University - Springfield"}])]
    result = plan(fields, PROFILE, school_priority=UNIVERSITY_PRIORITY)
    assert result["actions"][0]["option_value"] == "y"


def test_plan_defers_an_ambiguous_dropdown_to_the_agent():
    fields = [_field(0, label="School", tag="select", type="select", required=True,
                     options=[{"value": "x", "text": "State University Online"},
                              {"value": "y", "text": "University Eastfield"}])]
    result = plan(fields, PROFILE, school_priority=UNIVERSITY_PRIORITY)
    assert not result["actions"]
    left = result["unfilled"][0]
    assert left["required"] is True
    assert "State University Online" in left["options"]


def test_plan_attaches_the_resume_to_a_file_input():
    fields = [_field(0, label="Resume/CV", tag="input", type="file")]
    result = plan(fields, PROFILE, resume_path="/tmp/resume.pdf")
    assert result["actions"][0] == {"idx": 0, "kind": "file", "key": "resume",
                                    "value": "/tmp/resume.pdf"}


def test_plan_reports_fields_the_profile_cannot_answer():
    fields = [_field(0, label="Desired salary", required=True)]
    result = plan(fields, PROFILE)
    assert not result["actions"]
    assert result["unfilled"][0]["required"] is True


def test_summary_names_required_leftovers_and_their_options():
    report = {"filled": [{"key": "email"}, {"key": "first_name"}],
              "unfilled": [{"label": "Desired salary", "type": "text",
                            "required": True, "why": "no confident profile match"},
                           {"label": "Start date", "type": "select",
                            "required": False, "why": "no exact option",
                            "options": ["May 2027", "June 2027"]}]}
    text = summarize(report)
    assert "email" in text and "first_name" in text
    assert "Desired salary" in text and "REQUIRED" in text
    assert "May 2027" in text
    assert "can be wrong" in text, "agent must be told to verify, not trust"


# ------------------------------------------------- typeahead / combobox

from ajap.fieldmap import is_typeahead


def test_typeahead_is_detected_from_several_signals():
    assert is_typeahead({"is_typeahead": True})
    assert is_typeahead({"type": "combobox"})
    assert is_typeahead({"role": "combobox"})
    assert not is_typeahead({"tag": "select", "type": "select",
                             "options": [{"value": "1", "text": "a"}]})


def test_a_select_with_real_options_is_not_a_typeahead():
    """It has <option> elements, so it can be resolved without the browser."""
    assert not is_typeahead({"role": "combobox",
                             "options": [{"value": "1", "text": "a"}]})


def test_typeahead_school_becomes_a_combobox_action_with_priorities():
    """Typing into a typeahead selects nothing — it must be chosen from a popup."""
    fields = [_field(0, label="School", is_typeahead=True, required=True)]
    result = plan(fields, PROFILE, school_priority=UNIVERSITY_PRIORITY)
    action = result["actions"][0]
    assert action["kind"] == "combobox"
    assert action["value"] == "State University"
    assert action["priority"] == UNIVERSITY_PRIORITY


def test_typeahead_is_never_filled_as_plain_text():
    """The old bug: text went in, nothing was selected, the form submitted empty."""
    fields = [_field(0, label="School", is_typeahead=True)]
    kinds = {a["kind"] for a in plan(fields, PROFILE)["actions"]}
    assert kinds == {"combobox"}


def test_non_school_typeaheads_do_not_inherit_the_campus_list():
    """They carry their own value's spellings instead — never the school list."""
    fields = [_field(0, label="Discipline", is_typeahead=True)]
    action = plan(fields, PROFILE, school_priority=UNIVERSITY_PRIORITY)["actions"][0]
    assert action["key"] == "major"
    assert action["priority"] == ["Computer Science"]
    assert UNIVERSITY_PRIORITY[0] not in action["priority"]


def test_typeahead_country_carries_its_alternate_spellings():
    fields = [_field(0, label="Country", is_typeahead=True)]
    action = plan(fields, {"country": "USA"})["actions"][0]
    assert action["priority"][0] == "USA"
    assert "United States" in action["priority"]


# ------------------------------------------------- grouped choice fields

def test_multiselect_group_goes_to_the_agent_with_all_its_options():
    """Eight checkboxes arrived as eight mystery fields; now it's one question."""
    field = _field(0, type="checkbox", label="Fields of study", required=True,
                   multi=True, options=[{"value": "cs", "text": "Computer Science"},
                                        {"value": "st", "text": "Statistics"},
                                        {"value": "ml", "text": "Machine Learning"}])
    result = plan([field], PROFILE)
    assert not result["actions"], "picking several is a judgment call"
    left = result["unfilled"][0]
    assert left["label"] == "Fields of study"
    assert "Computer Science" in left["options"] and "Statistics" in left["options"]
    assert "honestly true" in left["why"]


def test_single_choice_radio_group_is_still_answered_from_the_profile():
    field = _field(0, type="radio", label="Are you authorized to work in the US?",
                   options=[{"value": "y", "text": "Yes"}, {"value": "n", "text": "No"}])
    action = plan([field], PROFILE)["actions"][0]
    assert action["kind"] == "option"
    assert action["option_text"] == "Yes"


# --------------------------------------------- value shape normalization

from ajap.fieldmap import match_numeric_range


def test_country_spellings_are_tried():
    """Profile says USA; the dropdown says United States."""
    options = [{"value": "1", "text": "United States"}, {"value": "2", "text": "Canada"}]
    result = plan([_field(0, label="Country", tag="select", type="select",
                          options=options)], {"country": "USA"})
    assert result["actions"][0]["option_value"] == "1"


def test_degree_abbreviations_are_tried():
    options = [{"value": "b", "text": "Bachelor's Degree"},
               {"value": "m", "text": "Master's Degree"}]
    result = plan([_field(0, label="Degree", tag="select", type="select",
                          options=options)], {"degree": "B.S."})
    assert result["actions"][0]["option_value"] == "b"


def test_graduation_year_matches_a_bare_year_option():
    options = [{"value": "27", "text": "2027"}, {"value": "28", "text": "2028"}]
    result = plan([_field(0, label="What year are you expected to graduate?",
                          tag="select", type="select", options=options)],
                  {"grad_date": "May 2028"})
    assert result["actions"][0]["option_value"] == "28"


def test_gpa_falls_into_the_right_band():
    options = [{"value": "1", "text": "Below 3.0"}, {"value": "2", "text": "3.0-3.29"},
               {"value": "3", "text": "3.3-3.59"}, {"value": "4", "text": "3.6-4.0"}]
    result = plan([_field(0, label="GPA", tag="select", type="select",
                          options=options)], {"gpa": "3.8"})
    assert result["actions"][0]["option_value"] == "4"


def test_gpa_picks_the_tightest_band_that_contains_it():
    options = [{"value": "wide", "text": "3.0 - 4.0"}, {"value": "tight", "text": "3.7-4.0"}]
    assert match_numeric_range("3.8", options)["value"] == "tight"


def test_a_gpa_outside_every_band_is_refused():
    options = [{"value": "1", "text": "3.6-4.0"}]
    assert match_numeric_range("2.1", options) is None


def test_aliases_never_loosen_exact_matching():
    """Expansion adds spellings; it must not make a wrong campus acceptable."""
    options = [{"value": "a", "text": "State University Westbrook"}]
    assert match_option("State University", options) is None
    assert expand_value("school", "State University") == ["State University"]


# ------------------------------------------- agent-driven partial matching

def test_agent_search_term_selects_a_single_unambiguous_option():
    """fill_field('Springfield') should land, without loosening autofill."""
    options = [{"text": "State University"},
               {"text": "State University - Springfield"}]
    hit = match_option("Springfield", options, allow_unique_substring=True)
    assert hit["text"] == "State University - Springfield"


def test_agent_search_term_still_refuses_when_several_options_match():
    options = [{"text": "State University - Eastfield"},
               {"text": "State University - Springfield"}]
    assert match_option("University", options, allow_unique_substring=True) is None


def test_unattended_autofill_never_accepts_a_partial_match():
    """The strictness that keeps the wrong campus out must stay the default."""
    options = [{"text": "State University - Springfield"}]
    assert match_option("University", options) is None
    assert match_option("University", options, allow_unique_substring=True) is not None


# ------------------------------------------- which file input gets the resume

def _file_field(label):
    return {"idx": 0, "type": "file", "label": label}


def test_the_resume_goes_in_the_resume_field():
    from ajap.fieldmap import wants_resume
    for label in ("Resume/CV *", "Resume", "Upload your CV",
                  "Curriculum Vitae", "Résumé"):
        assert wants_resume(_file_field(label), "/tmp/r.pdf"), label


def test_the_resume_never_goes_in_the_cover_letter_field():
    """It did, on every Greenhouse form: their upload chrome says "Attach",
    and "attach" was being read as "this is the resume slot"."""
    from ajap.fieldmap import wants_resume
    for label in ("Cover Letter",
                  "Cover Letter Attach, Dropbox, Google Drive, or enter manually",
                  "Transcript", "Portfolio", "Writing Sample",
                  "Other Documents", "Reference Letter"):
        assert not wants_resume(_file_field(label), "/tmp/r.pdf"), label


def test_greenhouse_upload_chrome_alone_still_reads_as_the_resume():
    """A lone unlabelled file input is the resume on almost every form."""
    from ajap.fieldmap import wants_resume
    for label in ("", "Attach, Dropbox, Google Drive, or enter manually",
                  "Upload", "Choose File"):
        assert wants_resume(_file_field(label), "/tmp/r.pdf"), repr(label)


def test_nothing_is_attached_without_a_resume_on_file():
    from ajap.fieldmap import wants_resume
    assert not wants_resume(_file_field("Resume"), "")


def test_plan_leaves_the_cover_letter_slot_for_the_agent():
    from ajap.fieldmap import plan
    result = plan([{"idx": 0, "type": "file", "label": "Resume/CV"},
                   {"idx": 1, "type": "file", "label": "Cover Letter"}],
                  {}, resume_path="/tmp/r.pdf")
    files = [a for a in result["actions"] if a["kind"] == "file"]
    assert [f["idx"] for f in files] == [0]
    assert any(u.get("label") == "Cover Letter" for u in result["unfilled"])


# ------------------------------------------------------------------ location

def test_location_is_derived_from_city_and_state():
    """Forms ask for "Location" as one string far more often than as two boxes,
    and nothing in the profile answered it."""
    from ajap.fieldmap import derived_profile
    out = derived_profile({"city": "Springfield", "state": "IL"})
    assert out["location"] == "Springfield, IL"


def test_an_explicit_location_is_not_overwritten():
    from ajap.fieldmap import derived_profile
    out = derived_profile({"city": "Springfield", "state": "IN",
                           "location": "Remote"})
    assert out["location"] == "Remote"


def test_a_partial_address_still_gives_a_location():
    from ajap.fieldmap import derived_profile
    assert derived_profile({"city": "Boston"})["location"] == "Boston"
    assert "location" not in derived_profile({})


# ---------------------------------------------- Greenhouse's newer widgets

def test_a_phone_country_option_matches_the_bare_country():
    """Greenhouse's required Country picker lists "United States +1"; exact
    matching on the whole text left it unanswered on every application."""
    options = [{"text": "United Kingdom +44"}, {"text": "United States +1"},
               {"text": "Canada (+1)"}]
    assert match_option("United States", options)["text"] == \
        "United States +1"
    assert match_option("Canada", options)["text"] == "Canada (+1)"


def test_an_option_spelled_exactly_beats_one_with_a_dial_code():
    options = [{"text": "United States +1"}, {"text": "United States"}]
    assert match_option("United States", options)["text"] == \
        "United States"


def test_a_dial_code_is_not_a_licence_to_match_loosely():
    options = [{"text": "United States Minor Outlying Islands +1"}]
    assert match_option("United States", options) is None


def test_a_city_and_state_code_matches_the_spelled_out_location():
    """Greenhouse's location picker offers "Springfield, Illinois, United
    States" for a profile saying "Springfield, IL"."""
    field = {"idx": 6, "label": "Location (City)*", "type": "text",
             "role": "combobox", "is_typeahead": True}
    action = plan([field], {"location": "Springfield, IL"})["actions"][0]
    assert action["kind"] == "combobox"
    assert action["value"] == "Springfield, IL", "typed as written"
    options = [{"text": "Springfield, Illinois, United States"}] * 2
    chosen = match_option(action["value"], options, action["priority"])
    assert chosen["text"] == "Springfield, Illinois, United States"


def test_only_real_state_codes_are_spelled_out():
    assert expand_value("location", "Paris, XX") == ["Paris, XX"]
    assert expand_value("location", "Remote") == ["Remote"]
    assert "Austin, Texas" in expand_value("location", "Austin, tx")


# ------------------------------------------------------------------- Ashby

def test_a_bare_name_label_is_the_full_name_whatever_the_id_says():
    field = {"label": "Name", "name": "_systemfield_name", "id": "_systemfield_name"}
    assert profile_key_for(field) == "full_name"


def test_ashbys_autofill_drop_zone_is_not_the_resume_slot():
    """Dropping a file there makes Ashby parse it and rewrite the form."""
    autofill = {"type": "file", "label": "Autofill from resume Upload your "
                "resume here to autofill key application fields."}
    resume = {"type": "file", "label": "Resume", "id": "_systemfield_resume"}
    assert not wants_resume(autofill, "/r.pdf")
    assert wants_resume(resume, "/r.pdf")
