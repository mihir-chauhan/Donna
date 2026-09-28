"""The model second pass, and the guards on what it is allowed to say.

A model will produce a fluent answer to anything, so the value here is not in
what it generates but in what is refused afterwards: an ungrounded answer, an
option that is not on the page, a truncated reply. Everything is mocked — no
test calls the real `claude` CLI (see conftest).
"""
import json
import subprocess


from ajap import claudecode, localai
from ajap.localai import LocalAnswerer, _parse, describe, strip_latex


def _reply(**kw):
    base = {"answer": "Yes", "confidence": "high", "why": "profile says so"}
    base.update(kw)
    return json.dumps(base)


def _answerer(monkeypatch, raw):
    """A LocalAnswerer whose model returns `raw` (str, or a list per call)."""
    replies = list(raw) if isinstance(raw, list) else [raw]

    def fake_run(prompt, system, model="", timeout=0):
        fake_run.prompts.append(prompt)
        return replies.pop(0) if len(replies) > 1 else replies[0]

    fake_run.prompts = []
    monkeypatch.setattr(claudecode, "run_text", fake_run)
    answerer = LocalAnswerer(resume_text="State University, B.S. Computer Science",
                             profile={"email": "a@b.c", "grad_date": "May 2027"})
    answerer.prompts = fake_run.prompts
    return answerer


# ------------------------------------------------------------------- parsing

def test_a_plain_json_reply_parses():
    assert _parse(_reply(answer="May 2027"))["answer"] == "May 2027"


def test_a_fenced_reply_parses():
    assert _parse('```json\n{"answer": "Yes", "confidence": "high"}\n```'
                  )["answer"] == "Yes"


def test_a_chatty_reply_parses():
    assert _parse('Sure! Here you go:\n{"answer": "No", "confidence": "low"}\n'
                  'Hope that helps.')["answer"] == "No"


def test_a_truncated_reply_still_yields_its_answer():
    """The failure that made the first version fill nothing: the context window
    left no room for the reply, so every one was cut off mid-object."""
    cut = '```json\n{"answer": "May 2027", "confidence": "high", "why": "The re'
    parsed = _parse(cut)
    assert parsed["answer"] == "May 2027"
    assert parsed["confidence"] == "high"


def test_an_explicit_null_is_not_an_answer():
    assert _parse('{"answer": null, "confidence": "low"}')["answer"] is None


def test_junk_parses_to_nothing():
    assert _parse("I don't know.") is None
    assert _parse("") is None


# -------------------------------------------------------------- latex pruning

def test_stripping_latex_drops_the_preamble_and_comments():
    tex = ("\\documentclass{article}\n\\usepackage{geometry}\n"
           "\\begin{document}\n"
           "% \\section{Hidden role nobody should see}\n"
           "\\section{Education}\n"
           "State University  % trailing note\n"
           "\\end{document}\n")
    out = strip_latex(tex)
    assert "usepackage" not in out
    assert "Hidden role" not in out
    assert "trailing note" not in out
    assert "State University" in out
    assert "Education" in out


def test_stripping_keeps_an_escaped_percent():
    assert "97\\%" in strip_latex("\\begin{document}\n97\\% F1\n\\end{document}")


def test_stripping_plain_text_is_harmless():
    assert strip_latex("Just a plain resume") == "Just a plain resume"


def test_the_answerer_strips_latex_it_is_given():
    a = LocalAnswerer(resume_text="\\documentclass{x}\n\\begin{document}\nHi\n"
                                  "\\end{document}")
    assert "documentclass" not in a.resume_text
    assert "Hi" in a.resume_text


# ---------------------------------------------------------------- answering

def test_a_grounded_answer_comes_back(monkeypatch):
    a = _answerer(monkeypatch, _reply(answer="May 2027"))
    out = a.answer({"label": "Graduation date", "type": "text"})
    assert out["answer"] == "May 2027"
    assert out["confidence"] == "high"


def test_the_resume_and_profile_are_in_the_prompt(monkeypatch):
    a = _answerer(monkeypatch, _reply())
    a.answer({"label": "Anything", "type": "text"})
    prompt = a.prompts[0]
    assert "State University" in prompt
    assert "grad_date: May 2027" in prompt


def test_a_null_answer_is_left_for_the_human(monkeypatch):
    a = _answerer(monkeypatch, '{"answer": null, "confidence": "low"}')
    assert a.answer({"label": "Mother's maiden name", "type": "text"}) is None


def test_an_empty_answer_is_left_for_the_human(monkeypatch):
    a = _answerer(monkeypatch, _reply(answer="   "))
    assert a.answer({"label": "Anything", "type": "text"}) is None


def test_an_unparseable_reply_is_left_for_the_human(monkeypatch):
    a = _answerer(monkeypatch, "I'm not sure about that one.")
    assert a.answer({"label": "Anything", "type": "text"}) is None


def test_a_missing_claude_cli_is_not_an_error():
    # conftest: the CLI is "missing", so run_text raises; no fallback exists.
    a = LocalAnswerer()
    assert a.answer({"label": "Anything", "type": "text"}) is None
    assert a.claude_down and "not installed" in a.last_error


# ------------------------------------------------- answers checked, not trusted

def test_an_answer_off_the_option_list_is_discarded(monkeypatch):
    """The model is fluent, not authoritative. If it names an option the page
    does not have, filling it would be typing nonsense into a real form."""
    a = _answerer(monkeypatch, _reply(answer="Maybe"))
    assert a.answer({"label": "Authorized to work?", "type": "select",
                     "options": ["Yes", "No"]}) is None


def test_an_answer_on_the_list_is_kept(monkeypatch):
    a = _answerer(monkeypatch, _reply(answer="No"))
    out = a.answer({"label": "Authorized to work?", "type": "select",
                    "options": ["Yes", "No"]})
    assert out["answer"] == "No"


def test_an_over_specific_answer_resolves_to_the_option(monkeypatch):
    """Same containment rule the deterministic pass uses: the model says
    "Southeast Asian", the page offers "Asian"."""
    a = _answerer(monkeypatch, _reply(answer="Southeast Asian"))
    out = a.answer({"label": "Ethnicity", "type": "select",
                    "options": ["Asian", "White", "Hispanic or Latino"]})
    assert out["answer"] == "Asian"


def test_a_near_miss_spelling_resolves_to_the_option(monkeypatch):
    a = _answerer(monkeypatch, _reply(answer="Bachelors of Science"))
    out = a.answer({"label": "Degree", "type": "select",
                    "options": ["Bachelor of Science", "High School Diploma"]})
    assert out["answer"] == "Bachelor of Science"


def test_resolution_still_refuses_an_ambiguous_answer(monkeypatch):
    """Two plausible options means no answer — the wrong-campus guard, reached
    through the model rather than the profile."""
    a = _answerer(monkeypatch, _reply(answer="State University"))
    assert a.answer({"label": "School", "type": "select",
                     "options": ["State University - Eastfield",
                                 "State University - Westbrook"]}) is None


def test_the_options_are_shown_to_the_model(monkeypatch):
    a = _answerer(monkeypatch, _reply(answer="Yes"))
    a.answer({"label": "Q", "type": "select", "options": ["Yes", "No"]})
    assert "copy one exactly" in a.prompts[0]
    assert "- Yes" in a.prompts[0]


def test_a_huge_option_list_is_truncated_not_dumped():
    text = describe({"label": "State", "type": "select",
                     "options": [f"Option {i}" for i in range(200)]})
    assert "and 160 more" in text


# ------------------------------------------------------------------ the prompt

def test_the_system_prompt_forbids_inventing_facts():
    assert "Never invent a fact" in localai.SYSTEM
    assert "return null" in localai.SYSTEM


def test_the_system_prompt_refuses_text_message_consent():
    assert "text messages" in localai.SYSTEM


# ------------------------------------------------------------- claude failing

def test_a_claude_timeout_is_left_for_the_human(monkeypatch):
    """A slow reply is not a broken CLI: that field goes to you, and the next
    question is still asked."""
    calls = []

    def slow(prompt, system, model="", timeout=0):
        calls.append(prompt)
        raise subprocess.TimeoutExpired(["claude"], timeout)

    monkeypatch.setattr(claudecode, "run_text", slow)
    a = LocalAnswerer()
    assert a.answer({"label": "Anything", "type": "text"}) is None
    assert a.answer({"label": "Anything else", "type": "text"}) is None
    assert len(calls) == 2 and not a.claude_down


def test_a_failing_cli_stops_asking_for_the_rest_of_the_form(monkeypatch):
    calls = []

    def broken(prompt, system, model="", timeout=0):
        calls.append(prompt)
        raise RuntimeError("Not logged in")

    monkeypatch.setattr(claudecode, "run_text", broken)
    a = LocalAnswerer()
    assert a.answer({"label": "Anything", "type": "text"}) is None
    assert a.answer({"label": "Anything else", "type": "text"}) is None
    assert len(calls) == 1 and a.claude_down
