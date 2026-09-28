"""The recap is checked against the page before it is handed to you.

The extension reports what it *wrote*. A widget can still drop it — a pick that
never committed, a script that reset a field — and a recap that claims a value
the page does not hold is worse than one that admits a gap: you approve on the
strength of it. So each page is read back after it is filled; a value that is
not there is written once more, and one that still is not is recorded as the
page shows it, flagged "did not stick".
"""
from ajap import notify
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent

from .test_deterministic import _listing

SEARCHABLE = "(searchable — type to filter)"


class OnePage:
    """A one-page form that reads back what it holds.

    fields: [{label, value, type?, options?}] as autofill_now reported them.
    drops:  labels the page empties every time they are written.
    flaky:  labels it emptied after the autofill wrote them, but keeps when
            written again.
    shows:  label -> what the page displays instead of the written value.
    """

    def __init__(self, fields, drops=(), flaky=(), shows=None, read_back=True):
        self.fields = [dict(f, idx=i) for i, f in enumerate(fields)]
        self.held = {f["idx"]: f["value"] for f in self.fields}
        self.drops, self.flaky = set(drops), set(flaky)
        self.shows = dict(shows or {})
        self.read_back = read_back
        self.fills = []
        self.hits = {"job": 1}
        for f in self.fields:
            if f["label"] in self.drops | self.flaky:
                self.held[f["idx"]] = ""

    def run_command(self, name, payload=None, timeout=30.0):
        payload = payload or {}
        if name == "page_state":
            return {"url": "https://acme.com/apply", "controls": [{"label": "Submit"}],
                    "field_count": len(self.fields), "unfilled_required": 0,
                    "submit_label": "Submit", "errors": []}
        if name == "autofill_now":
            return {"filled": [{"label": f["label"], "value": f["value"],
                                "source": "profile", "flagged": False,
                                "required": f.get("required", True),
                                "index": f["idx"]} for f in self.fields],
                    "unfilled": [], "file_slots": []}
        if name == "read_form":
            if not self.read_back:
                return {"error": "unknown command read_form"}
            return {"url": "https://acme.com/apply", "fields": [
                {"idx": f["idx"], "label": f["label"], "type": f.get("type", "text"),
                 "options": f.get("options"),
                 "value": self.shows.get(f["label"], self.held[f["idx"]])
                 if self.held[f["idx"]] else ""}
                for f in self.fields]}
        if name == "fill_field":
            field = self.fields[payload["index"]]
            self.fills.append((field["label"], payload["value"]))
            keep = field["label"] not in self.drops
            self.held[field["idx"]] = payload["value"] if keep else ""
            return {"applied": True}
        if name == "page_text":
            return {"text": "We build robots."}
        return {"error": "unknown command"}

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return None


def _apply(store, monkeypatch, page):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=True,
                    page_load_secs=0, autofill_wait_secs=1)
    result = AutofillAgent(store, cfg, page).apply(_listing())
    return result, {a["label"]: a for a in result.answers}


def test_values_the_page_holds_pass_untouched(store, monkeypatch):
    page = OnePage([{"label": "First name", "value": "Tran"},
                    {"label": "Phone", "value": "2175550143"}],
                   shows={"Phone": "(217) 555-0143"})
    result, answers = _apply(store, monkeypatch, page)
    assert page.fills == [], "nothing written twice"
    assert answers["Phone"]["value"] == "2175550143" and not answers["Phone"]["flagged"]
    assert result.confident is True


def test_a_value_that_did_not_stick_is_written_once_more(store, monkeypatch):
    page = OnePage([{"label": "Email", "value": "me@example.com"}],
                   flaky=["Email"])
    result, answers = _apply(store, monkeypatch, page)
    assert page.fills == [("Email", "me@example.com")]
    assert answers["Email"]["value"] == "me@example.com"
    assert not answers["Email"]["flagged"]
    assert result.confident is True


def test_a_value_that_never_sticks_is_recorded_as_the_page_shows_it(store,
                                                                     monkeypatch):
    page = OnePage([{"label": "Location (City)", "value": "Springfield",
                     "options": [SEARCHABLE]}], drops=["Location (City)"])
    result, answers = _apply(store, monkeypatch, page)
    answer = answers["Location (City)"]
    assert page.fills == [("Location (City)", "Springfield")], "one retry only"
    assert answer["value"] == "", "the recap never claims what the page lacks"
    assert answer["flagged"] is True
    assert answer["note"].startswith("did not stick")
    assert "Springfield" in answer["note"]
    assert result.confident is False
    questions = [i["question"] for i in store.review_items("L1")]
    assert "Location (City) (required)" in questions, "a required gap is in front of you"


def test_a_picker_that_shows_its_pick_its_own_way_holds_it(store, monkeypatch):
    """A searchable dropdown renders the chosen option its own way; the fill
    already confirmed the pick, so showing *something* is the check."""
    page = OnePage([{"label": "Country", "value": "United States",
                     "type": "combobox"},
                    {"label": "I agree to the privacy policy*",
                     "value": "I agree to the privacy policy*", "type": "checkbox"}],
                   shows={"Country": "USA"})
    _, answers = _apply(store, monkeypatch, page)
    assert page.fills == []
    assert answers["Country"]["value"] == "United States"
    assert not answers["Country"]["flagged"]


def test_an_upload_the_page_swapped_for_a_chip_is_not_second_guessed(store,
                                                                      monkeypatch):
    class Chip(OnePage):
        def run_command(self, name, payload=None, timeout=30.0):
            if name == "autofill_now":
                report = super().run_command(name, payload, timeout)
                report["file_slots"] = [{"label": "Resume/CV*", "index": None,
                                         "kind": "resume", "required": True,
                                         "filled": True, "name": "Resume.pdf"}]
                return report
            return super().run_command(name, payload, timeout)

    _, answers = _apply(store, monkeypatch,
                        Chip([{"label": "First name", "value": "Tran"}]))
    assert answers["Resume/CV*"]["value"] == "Resume.pdf"
    assert not answers["Resume/CV*"]["flagged"]


def test_a_page_that_cannot_read_back_keeps_the_recap_as_written(store,
                                                                 monkeypatch):
    page = OnePage([{"label": "Email", "value": "me@example.com"}],
                   drops=["Email"], read_back=False)
    _, answers = _apply(store, monkeypatch, page)
    assert page.fills == []
    assert answers["Email"]["value"] == "me@example.com"


def test_an_upload_remembered_from_an_earlier_step_stays_on_that_step(store):
    """A one-URL wizard only hides step 1 when it shows step 2, and the
    extension reports the resume it attached there again, without an index.
    The recap listed it once per step — on pages it is not on."""
    agent = AutofillAgent(store, AppConfig(enable_autofill_bridge=False), None)
    agent._answer("Resume", "Resume.pdf", "profile", False, True,
                  {"index": 5, "kind": "file"}, 1)
    remembered = {"label": "Resume", "index": None, "kind": "resume",
                  "required": True, "filled": True, "name": "Resume.pdf"}
    assert agent._file_slot(_listing(), remembered, 2) == []
    assert [(a["label"], a["field"]["page"]) for a in agent._answers] == \
        [("Resume", 1)]
