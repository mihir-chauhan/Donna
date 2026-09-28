"""Closest-match dropdown filling, and the guards that keep it honest.

Relaxing the exact-match rule reintroduces the failure the rule was written to
prevent — picking the wrong University campus — so most of this file is about what
closest_option *refuses* to do. The safety argument is two-part: a near-tie
returns nothing, and anything it does pick is marked approximate so the human
who has to press Submit is told where to look.
"""
from ajap import fieldmap
from ajap.config import AppConfig
from ajap.controller import uses_closest_match


def _opts(*texts):
    return [{"value": t, "text": t} for t in texts]


# ------------------------------------------------------------- what it picks

def test_picks_an_obvious_near_miss():
    hit = fieldmap.closest_option(
        "Bachelor of Science",
        _opts("Bachelor of Science in Computer Science", "Master of Science",
              "High School Diploma"))
    assert hit is not None
    option, score = hit
    assert option["text"] == "Bachelor of Science in Computer Science"
    assert score >= fieldmap.CLOSEST_MIN_SCORE


def test_tolerates_punctuation_and_spelling_drift():
    hit = fieldmap.closest_option("United States", _opts("United State", "Canada"))
    assert hit is not None and hit[0]["text"] == "United State"


# ------------------------------------------------------------ what it refuses

def test_refuses_the_wrong_campus():
    """The case the exact-match rule exists for: two options are both close, and
    the difference between them is the entire point of the question."""
    assert fieldmap.closest_option(
        "State University",
        _opts("State University - Eastfield",
              "State University - Westbrook")) is None


def test_refuses_when_nothing_is_close():
    assert fieldmap.closest_option(
        "Computer Science", _opts("Marketing", "Finance", "Nursing")) is None


def test_refuses_on_an_empty_value_or_no_options():
    assert fieldmap.closest_option("", _opts("Yes", "No")) is None
    assert fieldmap.closest_option("Yes", []) is None


def test_a_single_close_option_still_has_to_clear_the_bar():
    """One option means no runner-up to compare against, so the score threshold
    is the only guard left — it must still apply."""
    assert fieldmap.closest_option("Computer Science", _opts("Basketweaving")) is None
    assert fieldmap.closest_option("Computer Science",
                                   _opts("Computer Sciences")) is not None


# ------------------------------------------------------------- plan() wiring

_FIELD = [{"idx": 0, "tag": "select", "type": "select", "label": "Degree",
           "name": "degree", "required": True,
           "options": [{"value": "bs", "text": "Bachelor of Science in CS"},
                       {"value": "ms", "text": "Doctorate"}]}]
_PROFILE = {"degree": "Bachelor of Science"}


# "Bachelor of Science" is a whole-word run inside "Bachelor of Science in CS",
# so containment answers this one without needing a similarity score. To test
# the fuzzy path the option has to be *close* without containing the answer.
_FUZZY = [{"idx": 0, "tag": "select", "type": "select", "label": "Degree",
           "name": "degree", "required": True,
           "options": [{"value": "bs", "text": "Bachelors of Science"},
                       {"value": "hs", "text": "High School Diploma"}]}]


def test_plan_is_strict_by_default():
    """No exact match, nothing contained, and no permission to guess."""
    result = fieldmap.plan(_FUZZY, _PROFILE)
    assert result["actions"] == []
    assert "no exact option matched" in result["unfilled"][0]["why"]


def test_containment_answers_without_needing_permission_to_guess():
    """Unlike a similarity score, containment is exact about *what* matched, so
    it applies whether or not closest_match is on."""
    field = [{"idx": 0, "tag": "select", "type": "select", "label": "Ethnicity",
              "name": "race", "options": EEO}]
    # "South Asian" rather than "Southeast Asian": the latter now carries a
    # ranked VALUE_ALIASES entry that resolves it to "Asian" exactly, so it no
    # longer reaches the containment path this test is about.
    action = fieldmap.plan(field, {"race": "South Asian"})["actions"][0]
    assert action["option_text"] == "Asian"
    assert action["via"] == "contained"


def test_plan_fills_approximately_when_asked_and_marks_it():
    result = fieldmap.plan(_FUZZY, _PROFILE, closest_match=True)
    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["option_value"] == "bs"
    assert action["approx"] is True
    assert action["via"] == "closest"
    assert 0 < action["score"] <= 1


def test_an_exact_match_is_never_marked_approximate():
    fields = [dict(_FIELD[0], options=[{"value": "bs",
                                        "text": "Bachelor of Science"}])]
    result = fieldmap.plan(fields, _PROFILE, closest_match=True)
    assert "approx" not in result["actions"][0]


def test_closest_match_is_scoped_to_the_autofill_engine():
    """The model engines see the page and can correct a bad option; for them a
    silent near-miss is strictly worse than an unfilled field."""
    assert uses_closest_match(AppConfig(engine="api")) is False
    assert uses_closest_match(AppConfig(engine="claude_code")) is False
    assert uses_closest_match(AppConfig(engine="autofill")) is True
    assert uses_closest_match(
        AppConfig(engine="autofill", autofill_closest_match=False)) is False


# ------------------------------------------------- containment matching

from ajap.fieldmap import contained_option, key_by_name  # noqa: E402

EEO = _opts("Asian", "White", "Black or African American",
            "Hispanic or Latino", "Two or More Races")


def test_a_more_specific_answer_finds_the_option_inside_it():
    """The case that started this: an EEO list offering only "Asian", answered
    from a profile saying "Southeast Asian". Character similarity scores 0.53 —
    nowhere near the closest-match bar — but the option is literally a word in
    the answer."""
    assert contained_option("Southeast Asian", EEO)["text"] == "Asian"
    assert contained_option("Southest Asian", EEO)["text"] == "Asian"


def test_an_exact_answer_still_works_through_containment():
    assert contained_option("Asian", EEO)["text"] == "Asian"


def test_containment_refuses_the_wrong_campus():
    """Two campuses, neither of which is a generalisation of the answer."""
    assert contained_option("State University", _opts(
        "State University - Eastfield", "State University - Westbrook")) is None


def test_containment_never_makes_an_answer_more_specific():
    """The regression this direction rule exists for. Only one option contains
    "State University", so a uniqueness check alone would have picked it — and
    State University Online is a different institution, not a variant."""
    assert contained_option("State University",
                            _opts("State University Online",
                                  "University Eastfield")) is None
    assert contained_option("Bachelor of Science",
                            _opts("Bachelor of Science in Computer Science")) is None


def test_containment_respects_word_boundaries():
    """Substring matching would answer "Caucasian" with "Asian"."""
    assert contained_option("Caucasian", _opts("Asian")) is None
    assert contained_option("Asian", _opts("Caucasian")) is None


def test_containment_needs_something_to_match():
    assert contained_option("", EEO) is None
    assert contained_option("Martian", EEO) is None


def test_plan_marks_a_contained_match_as_inferred():
    """Filled, but flagged: it is an inference, and review says which kind."""
    field = {"idx": 0, "tag": "select", "type": "select", "label": "Ethnicity",
             "name": "race", "options": EEO}
    action = fieldmap.plan([field], {"race": "South Asian"})["actions"][0]
    assert action["option_text"] == "Asian"
    assert action["approx"] is True
    assert action["via"] == "contained"


def test_containment_beats_a_similarity_guess():
    """Order matters: containment is stronger evidence, so it is tried first."""
    field = {"idx": 0, "tag": "select", "type": "select", "label": "Ethnicity",
             "name": "race", "options": EEO}
    action = fieldmap.plan([field], {"race": "South Asian"},
                           closest_match=True)["actions"][0]
    assert action["via"] == "contained"


# ------------------------------------------- matching a question to a key

KEYS = ["hispanic_or_latino", "preferred_name", "work_authorization",
        "phone_country_code", "race", "state", "gpa"]


def test_a_question_finds_the_profile_key_named_after_it():
    """Lets a key added to profile.json answer its own question without a rule
    being hand-written for it here."""
    assert key_by_name("are you hispanic or latino", KEYS) == "hispanic_or_latino"
    assert key_by_name("preferred name", KEYS) == "preferred_name"
    assert key_by_name("phone country code", KEYS) == "phone_country_code"


def test_single_word_keys_are_not_matched_by_name():
    """"state", "race" and "gpa" are too common as ordinary English to identify
    a field on their own; the hand-written rules cover them with context."""
    assert key_by_name("what state of mind are you in", KEYS) is None
    assert key_by_name("race", KEYS) is None


def test_an_unrelated_question_matches_nothing():
    assert key_by_name("what is your favourite colour", KEYS) is None
    assert key_by_name("", KEYS) is None
    assert key_by_name("preferred name", []) is None


def test_the_hand_written_rules_still_win():
    """Name matching is a last resort, after autocomplete and LABEL_RULES."""
    field = {"idx": 0, "type": "text", "label": "Email", "name": "email"}
    assert fieldmap.profile_key_for(field, known_keys=KEYS) == "email"


def test_preferred_name_is_not_mistaken_for_a_referral_question():
    """Regression: NEVER_AUTOFILL was matched with a bare substring test, and
    "referred" is inside "preferred" — so every "Preferred ..." field was
    silently excluded from autofill."""
    field = {"idx": 0, "type": "text", "label": "Preferred name", "name": "pn"}
    assert fieldmap.profile_key_for(
        field, known_keys=["preferred_name"]) == "preferred_name"


def test_genuine_referral_questions_are_still_excluded():
    for label in ["Referral source",
                  "Why do you want this job?", "Desired salary",
                  "Tell us about yourself", "Cover letter"]:
        field = {"idx": 0, "type": "text", "label": label, "name": "q"}
        assert fieldmap.profile_key_for(field, known_keys=KEYS) is None, label


def test_who_referred_you_is_never_typed_into():
    """Its own key now, so it can be left blank on purpose — but never filled."""
    field = {"idx": 0, "type": "text", "label": "Who referred you?", "name": "q"}
    for referred in ("No", "Yes", ""):
        result = fieldmap.plan([field], {"referred": referred,
                                         "referrer": "Someone"})
        assert result["actions"] == [], referred
