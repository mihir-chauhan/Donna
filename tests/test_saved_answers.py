"""Edits stick: every answer you edit is a saved answer, and saved answers
win over the profile autofill and over AI.

Sam edited two Globex answers (right to work: a custom sentence;
preferred first name: Sam), then a refill
ran and both were gone — the walk filled "Preferred First Name" from the
profile and had Claude write the right-to-work answer again. Now:
  * an edit (review page, Donna by text, a reply) is saved to Q&A memory
    under its question;
  * a new walk of the same job starts from your edits (known_answers), and a
    redo keeps them;
  * on any form, a saved answer to the question beats the profile fill and
    is used before AI is asked.
"""
from ajap import controller as controller_mod
from ajap import webreview
from ajap.config import AppConfig
from ajap.controller import Controller
from ajap.deterministic import AutofillAgent
from donna import ajap_host

F1 = ("I'm authorized to work in the US for any employer and will not need "
      "visa sponsorship now or in the future.")


class PageBridge:
    """The extension with a page behind it: one canned /report, and the
    page's fields, which fill_field changes and read_form reads back."""

    def __init__(self, report, fields):
        self._report = report
        self.fields = {f["idx"]: dict(f) for f in fields}
        self.fills = []
        self.hits = {"job": 1}

    def wait_for_report(self, timeout):
        return self._report

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def run_command(self, name, payload=None, timeout=30.0):
        if name == "fill_field":
            self.fills.append((payload["index"], payload["value"]))
            self.fields[payload["index"]]["value"] = payload["value"]
            return {"applied": True}
        if name == "read_form":
            return {"fields": list(self.fields.values())}
        return None


def _listing():
    return {"id": "L1", "url": "https://boards.greenhouse.io/globex/jobs/1",
            "company": "Globex", "title": "Simulation Engineering Intern"}


def _cfg(**kw):
    return AppConfig(enable_autofill_bridge=False, walk_pages=False,
                     use_local_ai=True, **kw)


def _no_ai(agent):
    def boom(*a, **k):
        raise AssertionError("AI must not be asked: there is a saved answer")
    agent._answerer = boom
    return agent


def _globex_page():
    report = {"filled": [{"label": "Preferred First Name", "index": 2,
                          "value": "Tran Mai Linh", "source": "profile"},
                         {"label": "Email*", "index": 3,
                          "value": "sam@example.com", "source": "profile"}],
              "unfilled": [{"label": "Please provide your right to work "
                                     "status*", "index": 5,
                            "type": "textarea", "required": True}]}
    fields = [{"idx": 2, "label": "Preferred First Name",
               "value": "Tran Mai Linh"},
              {"idx": 3, "label": "Email*", "value": "sam@example.com"},
              {"idx": 5, "label": "Please provide your right to work status*",
               "value": ""}]
    return report, fields


def _by_label(answers):
    return {a["label"]: a for a in answers}


# ------------------------------------------------------------ priority

def test_saved_answers_beat_the_profile_and_ai(store):
    store.upsert_listing(_listing(), "queued")
    store.qa_save("Preferred first name", "Sam")
    store.qa_save("Please provide your right to work status", F1)
    report, fields = _globex_page()
    bridge = PageBridge(report, fields)
    agent = _no_ai(AutofillAgent(store, _cfg(), bridge))
    result = agent.apply(_listing())
    got = _by_label(result.answers)
    assert got["Preferred First Name"]["value"] == "Sam"
    assert got["Preferred First Name"]["source"] == "qa"
    assert got["Please provide your right to work status*"]["value"] == F1
    assert got["Please provide your right to work status*"]["source"] == "qa"
    # Nothing saved for the email: the profile's stands, untouched.
    assert got["Email*"]["value"] == "sam@example.com"
    assert bridge.fields[2]["value"] == "Sam"
    assert (3, "sam@example.com") not in bridge.fills


def test_a_new_walk_starts_from_your_edits(store, monkeypatch):
    """Refill / re-apply of a job you edited: the controller hands the walk
    your edits, and they go back over whatever the page gets filled with."""
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url",
                        lambda *a, **k: True)
    store.upsert_listing(_listing(), "queued")
    store.save_application("L1", answers=[
        {"label": "Preferred First Name", "value": "Sam",
         "source": "user", "flagged": False, "field": {"page": 1}},
        {"label": "Please provide your right to work status*", "value": F1,
         "source": "user", "flagged": False, "field": {"page": 1}},
        {"label": "Email*", "value": "old@example.com", "source": "profile",
         "flagged": False, "field": {"page": 1}}])
    report, fields = _globex_page()
    bridge = PageBridge(report, fields)
    seen = []
    real = controller_mod.make_agent

    def spy(*a, **kw):
        seen.append(kw.get("known_answers"))
        return _no_ai(real(*a, **kw))
    monkeypatch.setattr(controller_mod, "make_agent", spy)
    ctl = Controller(client_factory=None, executor_factory=None,
                     cfg=AppConfig(engine="autofill",
                                   enable_autofill_bridge=False,
                                   window_per_job=False, walk_pages=False,
                                   use_local_ai=True),
                     bridge=bridge)
    ctl._apply_one(store, _listing())
    assert [a["label"] for a in seen[0]] == [
        "Preferred First Name", "Please provide your right to work status*"]
    got = _by_label(store.application("L1")["answers"])
    assert got["Preferred First Name"]["value"] == "Sam"
    assert got["Please provide your right to work status*"]["value"] == F1
    assert bridge.fields[2]["value"] == "Sam"
    assert bridge.fields[5]["value"] == F1


# ------------------------------------------------------------ edits are saved

def test_an_edit_is_saved_under_its_question(store):
    store.upsert_listing(_listing(), "awaiting_approval")
    app = store.save_application("L1", review_state="pending", answers=[
        {"label": "Preferred First Name", "value": "Tran Mai Linh",
         "source": "profile", "flagged": False},
        {"label": "Please provide your right to work status*",
         "value": "Yes, I am authorized.", "source": "model", "flagged": True,
         "remember": True},
        {"label": "Cover Letter", "value": "Dear team", "source":
         "cover_letter", "flagged": False}])
    app = store.application("L1")
    fields = webreview.untouched_form(app)
    fields.update(action=["save"], a0=["Sam"], a1=[F1],
                  a2=["Dear Globex team"])
    assert webreview.apply_action(AppConfig(), store, app, fields) == "saved"
    assert store.qa_lookup("Preferred first name") == "Sam"
    assert store.qa_lookup("Please provide your right to work status") == F1
    # The letter is this job's own, never a saved answer.
    assert store.qa_lookup("Cover Letter") is None
    got = store.application("L1")["answers"]
    assert got[0]["source"] == "user" and got[0]["remember"] is True


def test_a_redo_keeps_your_edits(store):
    store.upsert_listing(_listing(), "awaiting_approval")
    store.save_application("L1", review_state="pending", answers=[
        {"label": "Preferred First Name", "value": "Sam",
         "source": "user", "flagged": False},
        {"label": "Why Globex?", "value": "AI chips", "source": "model",
         "flagged": True}])
    assert ajap_host._requeue_one(store, "L1") == 1
    app = store.application("L1")
    assert [a["label"] for a in app["answers"]] == ["Preferred First Name"]
    assert store.get_listing("L1")["status"] == "queued"
    assert store.qa_lookup("Preferred First Name") == "Sam"
    assert store.qa_lookup("Why Globex?") is None
