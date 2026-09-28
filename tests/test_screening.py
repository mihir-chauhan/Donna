"""Screening questions, fields left blank on purpose, and the pieces around them.

The profile's "preferences" answer the questions nearly every application
asks — start date, relocation, work arrangement, how you heard, age, former
employment, relatives, referral, non-compete, pronouns. Each rule is narrow:
"Have you ever worked with Python?" is not about former employment. Social
profiles you do not have stay blank rather than going to the model, and a
resume that names the company flags the "No" answers for review.
"""
import re

import pytest

from ajap import bridge as bridge_mod, browser, claudecode, deterministic, flow, localai
from ajap.bridge import BridgeState, enrich_plan
from ajap.fieldmap import (company_mentioned, plan, profile_key_for,
                           social_network)

from .pipeline_fakes import ScriptBridge, form, listing, make_controller, posting

PROFILE = {"start_date": "May 20, 2027", "willing_to_relocate": "Yes",
           "work_arrangement": "Onsite, hybrid or remote",
           "how_did_you_hear": "LinkedIn", "over_18": "Yes",
           "previously_employed": "No", "relatives_at_company": "No",
           "referred": "No", "non_compete": "No", "pronouns": "",
           "github": "https://github.com/me"}
YES_NO = [{"value": "1", "text": "Yes"}, {"value": "0", "text": "No"}]


def _one(field, profile=PROFILE, **kw):
    field = dict({"idx": 0, "type": "text"}, **field)
    result = plan([field], profile, **kw)
    return (result["actions"] or [None])[0], (result["unfilled"] or [None])[0]


def _choice(label, options=YES_NO, **kw):
    return _one({"type": "select", "label": label, "options": options}, **kw)


# ------------------------------------------------------------ which key

@pytest.mark.parametrize("label, key", [
    ("What is your earliest start date?", "start_date"),
    ("When can you start?", "start_date"),
    ("Are you willing to relocate?", "willing_to_relocate"),
    ("Are you able to work onsite 3 days a week at our NYC office?",
     "work_arrangement"),
    ("Are you comfortable working in a hybrid environment?", "work_arrangement"),
    ("How did you hear about this job?", "how_did_you_hear"),
    ("Are you 18 years of age or older?", "over_18"),
    ("Have you previously worked for Acme?", "previously_employed"),
    ("Are you a current or former employee?", "previously_employed"),
    ("Do you have any relatives employed by the company?",
     "relatives_at_company"),
    ("Were you referred by a current employee?", "referred"),
    ("Who referred you?", "referrer"),
    ("Are you bound by a non-compete agreement?", "non_compete"),
    ("Pronouns", "pronouns"),
])
def test_screening_questions_find_their_key(label, key):
    assert profile_key_for({"label": label}) == key


@pytest.mark.parametrize("label", [
    "Have you ever worked with Python?",              # a skill, not an employer
    "Would you require relocation assistance?",      # a benefit, not a yes
    "Start date",                                     # often a school's
    "Why do you want to relocate to New York?",      # an essay
])
def test_look_alikes_are_not_screening_questions(label):
    assert profile_key_for({"label": label}) not in (
        "previously_employed", "willing_to_relocate", "start_date")


def test_a_remote_question_about_sponsorship_stays_a_sponsorship_question():
    label = "Are you able to work remotely in the US without sponsorship?"
    assert profile_key_for({"label": label}) == "needs_sponsorship"


# ------------------------------------------------------------ what it answers

def test_yes_no_screening_answers_come_from_the_profile():
    for label, want in (("Are you willing to relocate?", "Yes"),
                        ("Are you 18 years of age or older?", "Yes"),
                        ("Have you previously worked for Acme?", "No"),
                        ("Do you have relatives working here?", "No"),
                        ("Were you referred by an employee?", "No"),
                        ("Are you subject to a non-compete?", "No")):
        action, _ = _choice(label)
        assert action["option_text"] == want, label
        assert not action.get("flagged"), label


def test_an_arrangement_question_is_a_yes_but_a_list_of_arrangements_is_not():
    action, _ = _choice("Are you able to work onsite at our office?")
    assert action["option_text"] == "Yes"
    _, left = _choice("Which work arrangement do you prefer?",
                      [{"value": "o", "text": "Onsite"},
                       {"value": "r", "text": "Remote"}])
    assert left and not left.get("leave_blank")
    action, _ = _one({"label": "Describe your preferred work arrangement"})
    assert action is None
    action, _ = _one({"label": "Preferred work arrangement"})
    assert action["value"] == "Onsite, hybrid or remote"


def test_how_you_heard_prefers_linkedin_then_a_job_board():
    options = [{"value": "r", "text": "Referral"},
               {"value": "l", "text": "LinkedIn"},
               {"value": "j", "text": "Job board"}]
    assert _choice("How did you hear about us?", options)[0]["option_text"] == "LinkedIn"
    options = [{"value": "r", "text": "Referral"},
               {"value": "s", "text": "Social media (LinkedIn, X)"}]
    assert _choice("How did you hear about us?", options)[0]["option_text"] == \
        "Social media (LinkedIn, X)"
    options = [{"value": "r", "text": "Referral"},
               {"value": "p", "text": "Job posting"},
               {"value": "o", "text": "Other"}]
    assert _choice("How did you hear about us?", options)[0]["option_text"] == \
        "Job posting"


def test_a_start_date_is_typed_or_dated():
    action, _ = _one({"label": "Earliest start date"})
    assert action["value"] == "May 20, 2027"
    action, _ = _one({"label": "Earliest start date", "type": "date"})
    assert action["value"] == "2027-05-20"


def test_empty_pronouns_are_left_blank_not_guessed():
    action, left = _one({"label": "Pronouns"})
    assert action is None and left["leave_blank"]
    action, _ = _one({"label": "Pronouns"}, dict(PROFILE, pronouns="she/her"))
    assert action["value"] == "she/her"


def test_a_referrer_is_left_blank_when_you_were_not_referred():
    _, left = _one({"label": "Who referred you?"})
    assert left["leave_blank"]
    action, left = _one({"label": "Who referred you?"},
                        dict(PROFILE, referred="Yes"))
    assert action is None and not left.get("leave_blank"), "yours to answer"


@pytest.mark.parametrize("label", ["Twitter", "X", "X (formerly Twitter)",
                                   "Instagram URL", "Facebook profile",
                                   "ClipCast"])
def test_social_profiles_you_do_not_have_stay_blank(label):
    action, left = _one({"label": label, "type": "url",
                         "autocomplete": "url"})
    assert action is None, "never the website or GitHub URL"
    assert left["leave_blank"]


def test_a_social_profile_you_have_is_filled():
    assert social_network({"label": "X handle"}) == "twitter"
    action, _ = _one({"label": "Twitter"}, dict(PROFILE, twitter="@me"))
    assert action["value"] == "@me"
    assert social_network({"label": "GitHub"}) is None


# ------------------------------------------------------------ resume mentions

def test_company_names_are_matched_on_their_distinctive_part():
    assert company_mentioned("Kestrel Research Intern", "Kestrel Capital Partners")
    assert company_mentioned("worked at Two Sigma", "Two Sigma Investments LP")
    assert not company_mentioned("two of the sigma tests", "Two Sigma")
    assert not company_mentioned("Metadata pipelines", "Meta")
    assert not company_mentioned("", "Acme")
    assert company_mentioned(r"\textbf{State University}", "State University")


def test_the_screening_note_flags_only_the_no_answers():
    note = "resume mentions Kestrel Capital Partners"
    action, _ = _choice("Have you previously worked for Kestrel?",
                        screening_note=note)
    assert action["flagged"] and action["note"] == note
    action, _ = _choice("Are you willing to relocate?", screening_note=note)
    assert not action.get("flagged")
    fields = [{"idx": 0, "type": "select", "label": "Were you referred?",
               "options": YES_NO}]
    enriched = enrich_plan(fields, plan(fields, PROFILE, screening_note=note))
    assert (enriched["actions"][0]["source"], enriched["actions"][0]["flagged"]) \
        == ("profile", True)


# ------------------------------------------------------------ the engine side

class NoModel:
    def answer(self, field):
        raise AssertionError(f"the model was asked about {field['label']!r}")


def test_blank_on_purpose_is_never_sent_to_the_model(monkeypatch, tmp_path,
                                                     store):
    unfilled = [{"label": "Twitter", "required": False, "kind": "url",
                 "index": 1, "leave_blank": True},
                {"label": "Instagram", "required": True, "kind": "url",
                 "index": 2, "leave_blank": True}]
    bridge = ScriptBridge([posting(), form(unfilled=unfilled)])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge,
                          use_local_ai=True)
    monkeypatch.setattr(deterministic.AutofillAgent, "_answerer",
                        lambda self, listing: NoModel())
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    questions = [i["question"] for i in store.review_items("L1")
                 if i["kind"] == "question"]
    assert questions == ["Instagram (required)"], "optional blanks go unmentioned"


def test_a_flagged_profile_answer_keeps_its_note(monkeypatch, tmp_path, store):
    filled = [{"label": "Have you worked here before?", "value": "No",
               "source": "profile", "flagged": True, "required": True,
               "index": 0, "note": "resume mentions Acme"}]
    bridge = ScriptBridge([posting(), form(filled=filled)])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    answer = store.application("L1")["answers"][0]
    assert answer["flagged"] and answer["note"] == "resume mentions Acme"
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert not store.application("L1")["confident"]


# ------------------------------------------------------------ back controls

def test_back_labels_step_back_and_never_submit():
    for label in ("Back", "Previous", "< Back", "Go back", "Previous step"):
        assert flow.is_back(label) and flow.is_safe_to_go_back(label), label
    for label in ("Back to job posting", "Submit", "Submit and go back",
                  "Next", "Cancel"):
        assert not flow.is_safe_to_go_back(label), label
    assert flow.classify("Back") == "other", "the forward walk never presses it"


def test_a_back_control_must_be_unambiguous():
    page = {"controls": [{"label": "Back"}, {"label": "Next"}]}
    assert flow.back_control(page) == "Back"
    page["controls"].append({"label": "Previous"})
    assert flow.back_control(page) is None
    assert flow.back_control({"controls": [{"label": "Back", "disabled": True}]}) is None


# ------------------------------------------------------------ the bridge

def _answer(state, name, result):
    import threading
    box = {}
    thread = threading.Thread(target=lambda: box.update(
        result=state.run_command(name, {}, 2.0)))
    thread.start()
    cmd = state.take_command(1.0, token="tab-a")
    state.deliver_result(result, cmd["id"])
    thread.join()
    return box["result"]


def test_a_navigating_click_hands_the_job_back():
    """The page a click loads runs a new content script with a new token; it
    must be able to claim the job, or the walk dies on page two."""
    state = BridgeState()
    state.set_job("https://x.com/jobs/1", {})
    assert state.claim("tab-a")
    _answer(state, "page_state", {"url": "x"})
    assert state.verify("tab-a"), "a question keeps the tab"
    _answer(state, "click_control", {"clicked": False})
    assert state.verify("tab-a"), "a click that did not happen keeps it too"
    for name in bridge_mod.NAVIGATING_COMMANDS:
        state.claim("tab-a")
        if name == "submit":
            assert state.authorize_submit()
        _answer(state, name, {"clicked": "Next"})
        assert not state.verify("tab-a"), name
        assert state.claim("tab-b"), "the new page takes it"
        state.owner = ""


def test_the_screening_note_reaches_the_plan():
    state = BridgeState()
    state.set_job("https://x.com/jobs/1", {}, screening_note="resume mentions X")
    assert state.screening_note == "resume mentions X"
    state.set_job("https://x.com/jobs/2", {})
    assert state.screening_note == ""


# ------------------------------------------------------------ the extension

def _content_js() -> str:
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "extension", "content.js"), encoding="utf-8") as fh:
        return fh.read()


def test_the_extension_goes_back_but_never_through_a_submit():
    src = _content_js()
    assert 'else if (cmd.name === "go_back") result = goBack(payload);' in src
    body = src[src.index("function goBack"):src.index("async function fillOne")]
    assert "!JS_STOP_RE.test(text)" in body
    assert 'el.type === "submit" && el.form' in body
    assert "grantPass" not in body, "going back never opens the submit guard"
    found = re.search(r"const JS_BACK_RE =\s*/(.+)/i;", src).group(1)
    js = re.compile(found.replace("\\\\", "\\"), re.I)
    for label in ("Back", "Previous", "< Back"):
        assert js.match(label) and flow.BACK_RE.match(label)
    assert not js.match("Back to job posting")


def test_a_section_fieldset_does_not_label_its_radio_groups():
    src = _content_js()
    group = src[src.index("function groupLabel"):src.index("function holdsOtherControls")]
    assert "if (box && isSectionBox(box, el)) box = null;" in group
    assert 'box.querySelector(":scope > legend")' in group


def test_a_box_labelled_only_by_its_placeholder_keeps_that_label():
    src = _content_js()
    body = src[src.index("function labelFor"):src.index("function isRequired")]
    assert 'const own = cleanLabel(el.getAttribute("placeholder"));' in body
    assert "if (own) return own;" in body


def test_a_bare_thank_you_page_still_answers():
    """After a submit that navigates, the confirmation page — no form, no
    buttons — is the only proof it went through; it must claim the job."""
    assert "isClosedPosting(null) || isConfirmation(null)" in _content_js()


def test_leftovers_say_when_they_are_blank_on_purpose():
    src = _content_js()
    run = src[src.index("async function run()"):src.index("function rememberUploads")]
    assert "leave_blank: !!u.leave_blank," in run
    assert 'note: a.note || "",' in run


# ------------------------------------------------------------ the model

def test_a_revision_carries_the_note_and_the_earlier_answer(monkeypatch):
    prompts = []
    monkeypatch.setattr(claudecode, "run_text",
                        lambda prompt, system, model="", timeout=0:
                        prompts.append(prompt) or
                        '{"answer": "Yes", "confidence": "high", "why": ""}')
    answerer = localai.LocalAnswerer(resume_text="University")
    reply = answerer.revise({"label": "Can you relocate?", "options": ["Yes", "No"]},
                            previous="No", note="I can relocate")
    assert reply["answer"] == "Yes"
    assert "Earlier answer: No" in prompts[-1]
    assert "The applicant's note: I can relocate" in prompts[-1]
    assert localai.SYSTEM.startswith("You fill in job application forms")


# ------------------------------------------------------------ the browser

def test_closing_a_job_closes_only_its_tabs(monkeypatch):
    scripts = []

    class Done:
        stdout = "2"

    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run",
                        lambda argv, **k: scripts.append(argv[-1]) or Done())
    assert browser.close_windows_for("1111", app="Chromium") == 2
    assert browser.focus_tab("1111", app="Chromium") is True
    close, focus = scripts
    assert 'tell application "Chromium"' in close
    assert "close tab i of w" in close and "if hits = total then" in close
    assert "set active tab index of w to i" in focus
    assert browser.close_windows_for("", app="Chromium") == 0
