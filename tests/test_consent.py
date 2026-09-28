"""Ticking "I agree", and the boxes that must never be ticked.

Safe to tick an acknowledgement here only because nothing is submitted without
you and every tick is listed in review by its own wording. What is not safe, at
any point, is a tick that makes a claim: agreeing to be emailed is not agreeing
to apply, and asserting veteran status or work authorisation on someone's behalf
is not AJAP's to do. So most of this file is refusals.
"""
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent
from ajap.fieldmap import is_consent_checkbox, plan, should_check

from .test_deterministic import FakeBridge, _listing


def _box(label, options=None, type_="checkbox"):
    return {"idx": 0, "tag": "input", "type": type_, "label": label,
            "name": "ack", "required": True,
            "multi": type_ == "checkbox",
            "options": options if options is not None
                       else [{"value": "yes", "text": label}]}


# --------------------------------------------------------------- what to tick

def test_the_usual_agreement_wordings_are_recognised():
    for label in [
        "I agree to the Terms of Service",
        "I accept the privacy policy",
        "I have read and agree to the terms and conditions",
        "I certify that the information provided is true and complete",
        "I acknowledge the code of conduct",
        "I consent to the processing of my personal data",
        "I confirm the above to the best of my knowledge",
        "I understand and agree",
    ]:
        assert is_consent_checkbox(_box(label)) is True, label


def test_the_wording_is_found_on_the_option_when_the_label_is_generic():
    """Common shape: group label "Acknowledgement", agreement text on the box."""
    field = _box("Acknowledgement",
                 options=[{"value": "1", "text": "I agree to the terms"}])
    assert is_consent_checkbox(field) is True


# ------------------------------------------------------------ what to refuse

def test_marketing_opt_ins_are_never_ticked():
    """Agreeing to be emailed is not agreeing to apply."""
    for label in [
        "I agree to receive marketing emails",
        "Subscribe me to the newsletter",
        "Send me job alerts",
        "I consent to join the talent community",
        "Keep me posted about future opportunities",
        "I agree to be contacted about future roles",
    ]:
        assert is_consent_checkbox(_box(label)) is False, label


def test_claims_about_the_applicant_are_never_ticked():
    """A tick here asserts a fact AJAP has no standing to assert."""
    for label in [
        "I certify that I am a protected veteran",
        "I confirm I am authorized to work in the United States",
        "I acknowledge that I will require visa sponsorship",
        "I certify that I am 18 years of age or older",
        "I confirm I have no disability",
        "I agree that I am willing to relocate",
        "I certify I have never been convicted of a felony",
    ]:
        assert is_consent_checkbox(_box(label)) is False, label


def test_declining_to_answer_is_the_applicants_choice():
    for label in ["I do not wish to disclose",
                  "I decline to self-identify",
                  "I prefer not to answer"]:
        assert is_consent_checkbox(_box(label)) is False, label


def test_a_pick_many_group_is_not_an_acknowledgement():
    """Several boxes under one name is "tick all that apply" — a judgment call
    about how to present yourself, not a yes-or-no agreement."""
    field = _box("Which apply to you?",
                 options=[{"value": "a", "text": "I agree"},
                          {"value": "b", "text": "Something else"}])
    assert is_consent_checkbox(field) is False


def test_non_checkboxes_are_ignored():
    assert is_consent_checkbox(_box("I agree to the terms", type_="radio")) is False
    assert is_consent_checkbox(_box("I agree to the terms", type_="text")) is False


def test_an_unlabelled_box_is_not_guessed_at():
    assert is_consent_checkbox(_box("", options=[{"value": "1", "text": ""}])) is False


def test_a_plain_checkbox_with_no_agreement_language_is_left_alone():
    assert is_consent_checkbox(_box("Remember me")) is False


# ------------------------------------------------------------- plan() wiring

def test_plan_emits_a_check_action_for_an_agreement():
    result = plan([_box("I agree to the Terms of Service")], {},
                  checkbox_mode="consent")
    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["kind"] == "check"
    assert action["key"] == "consent"
    assert "Terms of Service" in action["consent_label"]


def test_plan_parks_a_marketing_box_as_before():
    result = plan([_box("Subscribe me to the newsletter")], {},
                  checkbox_mode="consent")
    assert result["actions"] == []
    assert "multi-select" in result["unfilled"][0]["why"]


def test_checkboxes_can_be_left_alone_entirely():
    result = plan([_box("I agree to the Terms of Service")], {},
                  checkbox_mode="off")
    assert result["actions"] == []
    assert result["unfilled"]


# ------------------------------------------------------------- the "all" mode

def test_all_mode_ticks_anything_standalone():
    """The operator's choice: maximum automation, including boxes that make a
    claim. Recorded here so the behaviour is explicit rather than incidental."""
    for label in ["I certify that I am a protected veteran",
                  "Subscribe me to the newsletter",
                  "I agree to the Terms of Service",
                  "Remember me"]:
        assert should_check(_box(label), "all") is True, label


def test_all_mode_still_refuses_pick_many_groups():
    """Ticking every option of a "select all that apply" does not answer it
    faster, it answers it incoherently."""
    group = _box("Which apply to you?",
                 options=[{"value": "a", "text": "Asian"},
                          {"value": "b", "text": "White"}])
    assert should_check(group, "all") is False


def test_all_mode_still_ignores_non_checkboxes():
    assert should_check(_box("I agree", type_="radio"), "all") is False
    assert should_check(_box("Name", type_="text"), "all") is False


def test_unrecognised_ticks_are_flagged_louder_than_agreements(store):
    """An agreement is a note; a box we ticked without understanding is a
    blocker, so it sorts to the top and the job lands in needs_review."""
    store.upsert_listing(_listing(), "queued")
    report = {"filled": [
        {"key": "consent", "consent_label": "I agree to the terms",
         "recognised": True},
        {"key": "consent", "consent_label": "I am a protected veteran",
         "recognised": False},
    ], "unfilled": []}
    result = AutofillAgent(store, AppConfig(enable_autofill_bridge=False,
                                            walk_pages=False),
                           FakeBridge(report)).apply(_listing())

    items = {i["kind"]: i["question"] for i in store.review_items("L1")}
    assert "Agreed on your behalf" in items["note"]
    assert "CHECK THIS" in items["blocker"]
    assert "protected veteran" in items["blocker"]
    assert result.status == "needs_review"


# ------------------------------------------------------------ shown in review

def test_every_agreement_is_listed_in_review_by_its_wording(store):
    """Ticking a legal agreement for someone is only defensible if they can see
    exactly what was agreed before they submit."""
    store.upsert_listing(_listing(), "queued")
    report = {"filled": [{"key": "consent", "recognised": True,
                          "consent_label": "I agree to the Terms of Service"}],
              "unfilled": []}
    AutofillAgent(store, AppConfig(enable_autofill_bridge=False,
                                   walk_pages=False),
                  FakeBridge(report)).apply(_listing())

    notes = [i for i in store.review_items("L1") if i["kind"] == "note"]
    assert any("Agreed on your behalf" in i["question"] for i in notes)
    assert any("Terms of Service" in i["question"] for i in notes)


# ------------------------------------------------------- always answer no

def test_sms_consent_is_never_ticked_even_in_all_mode(store):
    """Not merely "don't tick": SMS consent reaches a phone and is irreversible
    in practice. It outranks the mode."""
    from ajap.fieldmap import is_always_no
    for label in ["I agree to receive text messages about my application",
                  "Consent to SMS updates",
                  "Text me about this role",
                  "I agree to receive autodialed messages",
                  "Message and data rates may apply"]:
        assert is_always_no(_box(label)) is True, label
        assert should_check(_box(label), "all") is False, label


def test_an_sms_question_offered_as_yes_no_is_answered_no():
    """Leaving a required one blank parks the whole application over a box you
    never wanted ticked, so it is answered rather than skipped."""
    field = {"idx": 0, "tag": "select", "type": "select",
             "label": "Do you consent to receive text messages?",
             "name": "sms", "required": True,
             "options": [{"value": "y", "text": "Yes"},
                         {"value": "n", "text": "No"}]}
    action = plan([field], {}, checkbox_mode="all")["actions"][0]
    assert action["option_text"] == "No"
    assert action["key"] == "sms_opt_out"


def test_ordinary_agreements_are_unaffected():
    from ajap.fieldmap import is_always_no
    assert is_always_no(_box("I agree to the Terms of Service")) is False
    assert should_check(_box("I agree to the Terms of Service"), "all") is True


def test_a_textarea_is_not_an_sms_question():
    """"text" appears in "textarea" and "text box"; neither is SMS consent."""
    from ajap.fieldmap import is_always_no
    assert is_always_no({"type": "textarea", "label": "Additional text box",
                         "options": []}) is False
