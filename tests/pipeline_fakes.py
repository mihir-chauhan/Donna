"""A scripted extension, and a controller wired to it, for the pipeline tests.

`ScriptBridge` plays the extension's side of the command channel from a list of
pages. Each page is {"state": <page_state>, "fill": <autofill_now result>}; a
click (or a successful sign-in) moves to the next page, and an authorized
`submit` moves to a confirmation page — or not, when the script says the site
swallows it. Everything sent is recorded in `calls`, in order.

`FormBridge` is a stateful multi-page form instead: fields that keep their
values, Back and Next, indices that change on every render (so only a lookup
by label finds a field again), an optional Review step listing every value,
and a record of what an authorized submit actually sent.
"""
from ajap import controller as controller_mod, notify
from ajap.config import AppConfig
from ajap.controller import Controller
from ajap.db import Store
from ajap.ledger import Ledger

URL = "https://boards.greenhouse.io/acme/jobs/1"


def listing(lid="L1", url=URL, **kw):
    base = {"id": lid, "url": url, "company": "Acme", "title": "SWE Intern"}
    base.update(kw)
    return base


def posting(url=URL):
    return {"state": {"url": url, "controls": [{"label": "Apply"}],
                      "field_count": 0, "errors": []}}


def form(url=URL + "/apply", filled=None, unfilled=None, file_slots=None,
         submit="Submit Application", unfilled_required=0, captcha=False,
         errors=None, controls=None):
    filled = [{"label": "Email", "value": "me@example.com", "source": "profile",
               "flagged": False, "required": True, "index": 0}] \
        if filled is None else filled
    labels = controls or ([submit] if submit else ["Next"])
    return {"state": {"url": url, "controls": [{"label": l} for l in labels],
                      "field_count": len(filled) + len(unfilled or []) or 1,
                      "unfilled_required": unfilled_required,
                      "submit_label": submit, "captcha": captcha,
                      "errors": errors or []},
            "fill": {"filled": filled, "unfilled": unfilled or [],
                     "file_slots": file_slots or []}}


def auth(mode, url="https://acme.wd5.myworkdayjobs.com/en-US/External/login"):
    return {"state": {"url": url, "auth": mode, "controls": [],
                      "field_count": 2, "errors": []}}


class FormBridge:
    """A multi-page application behind a posting, as the extension sees it.

    pages: [[(label, value), ...], ...] — the value each field holds after the
    fill. `review` adds a last step with no fields that lists every value;
    `multi_url` gives each page its own URL (history works there).
    `refill_on_visit` resets a page's values when it is shown again, as a
    site's own autofill (or AJAP's page-load pass) does on a multi-URL form.
    `sticky` names labels whose fill reports success but changes nothing.
    """

    def __init__(self, pages, review=False, multi_url=False, back_label="Back",
                 refill_on_visit=False, sticky=(), confirm=True):
        self.initial = [list(p) for p in pages]
        self.review = review
        self.multi_url = multi_url
        self.back_label = back_label
        self.refill_on_visit = refill_on_visit
        self.sticky = set(sticky)
        self.confirm = confirm
        self.calls, self.jobs, self.authorized, self.submissions = [], [], [], []
        self.hits = {"job": 1}
        self.alive = True
        self.reopened = 0
        self._authorized = False
        self._fresh()

    def _fresh(self):
        self.values = [dict(p) for p in self.initial]
        self.page = -1                 # the posting
        self.renders = 0
        self.submitted = False

    # -- the Python side of the bridge
    def set_job(self, url, profile, **kw):
        self.jobs.append(dict(kw, url=url))
        self._authorized = False

    def clear_job(self):
        self._authorized = False

    def authorize_submit(self, url=""):
        self.authorized.append(url)
        self._authorized = True
        return True

    def wait_for_report(self, timeout):
        return None

    def reopen(self):
        """What opening the posting again does: a fresh tab, a fresh form."""
        self.alive = True
        self.reopened += 1
        self._fresh()

    # -- the page
    @property
    def steps(self) -> int:
        return len(self.initial) + (1 if self.review else 0)

    def _url(self):
        if self.page < 0:
            return URL
        return URL + (f"/apply/{self.page + 1}" if self.multi_url else "/apply")

    def _fields(self):
        """This render's fields: indices offset by the render count."""
        if self.page < 0 or self.page >= len(self.initial):
            return []
        base = self.renders * 100
        return [{"idx": base + i, "label": label, "type": "text", "value": value}
                for i, (label, value) in enumerate(self.values[self.page].items())]

    def _controls(self):
        if self.page < 0:
            return [{"label": "Apply"}]
        labels = [self.back_label] if self.page > 0 and self.back_label else []
        labels.append("Submit Application" if self.page == self.steps - 1
                      else "Next")
        return [{"label": l} for l in labels]

    def _show(self, page):
        if self.refill_on_visit and 0 <= page < len(self.initial):
            self.values[page] = dict(self.initial[page])
        self.page = page
        self.renders += 1

    def run_command(self, name, payload=None, timeout=30.0):
        payload = dict(payload or {})
        self.calls.append((name, payload))
        if not self.alive:
            return None
        if self.submitted:
            if name == "page_state":
                return {"url": URL + "/thanks", "controls": [], "field_count": 0,
                        "confirmation": self.confirm, "errors": []}
            return {"error": "the form is gone"}
        fields = self._fields()
        if name == "page_state":
            final = self.page == self.steps - 1
            return {"url": self._url(), "controls": self._controls(),
                    "field_count": len(fields), "unfilled_required": 0,
                    "submit_label": "Submit Application" if final else None,
                    "errors": []}
        if name == "read_form":
            return {"url": self._url(), "fields": fields}
        if name == "autofill_now":
            return {"filled": [{"label": f["label"], "value": f["value"],
                                "source": "profile", "flagged": False,
                                "required": True, "index": f["idx"]}
                               for f in fields],
                    "unfilled": [], "file_slots": []}
        if name == "fill_field":
            field = next((f for f in fields if f["idx"] == payload.get("index")), None)
            if field is None:
                return {"applied": False, "detail": "no such field index"}
            if field["label"] not in self.sticky:
                self.values[self.page][field["label"]] = payload.get("value")
            return {"applied": True}
        if name == "click_control":
            label = payload.get("label")
            if label == "Apply" and self.page < 0 or label == "Next":
                self._show(self.page + 1)
                return {"clicked": True}
            return {"clicked": False, "why": "no such control"}
        if name == "go_back":
            if payload.get("history") and self.multi_url and self.page > 0:
                self._show(self.page - 1)
                return {"clicked": "history.back()", "how": "history"}
            if payload.get("label") and payload["label"] == self.back_label \
                    and self.page > 0:
                self._show(self.page - 1)
                return {"clicked": payload["label"], "how": "control"}
            return {"clicked": None, "error": "no back control on this page"}
        if name == "page_text":
            if self.review and self.page == self.steps - 1:
                lines = ["Review your application"]
                for page in self.values:
                    for label, value in page.items():
                        lines += [label, value or "—"]
                return {"text": "\n".join(lines)}
            return {"text": "We build robots."}
        if name == "attach_file":
            return {"attached": True, "name": "cover.pdf"}
        if name == "submit":
            if not self._authorized:
                return {"clicked": None, "error": "not authorized"}
            self._authorized = False
            if self.page != self.steps - 1:
                return {"clicked": None, "error": "no submit control is visible"}
            self.submissions.append({k: v for page in self.values
                                     for k, v in page.items()})
            self.submitted = True
            return {"clicked": "Submit Application"}
        return {"error": "unknown command"}

    def sent(self, name):
        return [p for n, p in self.calls if n == name]


class ScriptBridge:
    def __init__(self, pages, confirm=True, errors_after_submit=None,
                 login_ok=True, replay_on_arm=True, hits=None, on_command=None):
        self.script = list(pages)
        self.confirm = confirm
        self.errors_after_submit = errors_after_submit or []
        self.login_ok = login_ok
        self.replay_on_arm = replay_on_arm
        self.hits = {"job": 1} if hits is None else hits
        self.on_command = on_command
        self.calls = []
        self.jobs = []
        self.authorized = []
        self.values = {}              # index -> what a fill put there
        self._page = 0
        self._authorized = False
        self._submitted = False
        self._refused = False

    # -- the Python side of the bridge
    def set_job(self, url, profile, **kw):
        self.jobs.append(dict(kw, url=url))
        self._authorized = False
        if self.replay_on_arm:
            self._page, self._submitted = 0, False

    def clear_job(self):
        self._authorized = False

    def authorize_submit(self, url=""):
        self.authorized.append(url)
        self._authorized = True
        return True

    def wait_for_report(self, timeout):
        return None

    # -- the page
    def current(self):
        return self.script[self._page] if self._page < len(self.script) else None

    def run_command(self, name, payload=None, timeout=30.0):
        self.calls.append((name, dict(payload or {})))
        if self.on_command:
            self.on_command(name, payload)
        page = self.current()
        if name == "page_state":
            if self._submitted:
                return {"url": URL + "/thanks", "controls": [], "field_count": 0,
                        "confirmation": self.confirm,
                        "errors": list(self.errors_after_submit)}
            state = dict(page["state"]) if page else None
            if state is not None and self._refused:
                # A site that refuses a sign-in says so on the page.
                state["errors"] = ["The email or password is incorrect"]
            return state
        if name == "autofill_now":
            return (page or {}).get("fill") or {}
        if name == "click_control":
            self._page += 1
            return {"clicked": True}
        if name == "fill_login":
            if self.login_ok:
                self._page += 1
            else:
                self._refused = True
            return {"filled": ["email", "password"], "clicked": "Sign in"}
        if name == "fill_field":
            self.values[payload["index"]] = payload["value"]
            return {"applied": True}
        if name == "attach_file":
            self.values[payload["index"]] = "cover.pdf"
            return {"attached": True, "name": "cover.pdf"}
        if name == "page_text":
            return {"text": "We build robots."}
        if name == "read_form":
            return {"url": (page or {}).get("state", {}).get("url", ""),
                    "fields": self._fields(page)}
        if name == "submit":
            if not self._authorized:
                return {"clicked": None, "error": "not authorized"}
            self._authorized = False
            self._submitted = True
            return {"clicked": "Submit Application"}
        return {"error": "unknown command"}

    def _fields(self, page):
        """read_form for a scripted page: its fields, holding what was filled."""
        fill = (page or {}).get("fill") or {}
        fields = []
        for f in (fill.get("filled") or []) + (fill.get("unfilled") or []):
            fields.append({"idx": f.get("index"), "label": f.get("label"),
                           "value": self.values.get(f.get("index"),
                                                    f.get("value") or "")})
        for slot in fill.get("file_slots") or []:
            attached = slot.get("name", "") if slot.get("filled") else ""
            fields.append({"idx": slot.get("index"), "label": slot.get("label"),
                           "type": "file",
                           "value": self.values.get(slot.get("index"), attached)})
        return fields

    def sent(self, name):
        return [p for n, p in self.calls if n == name]


def make_controller(monkeypatch, tmp_path, store, bridge, events=None, **cfgkw):
    """A controller on the autofill engine with no real browser, sound, or
    network, and short waits."""
    closed, focused = [], []

    def opened(*a, **k):
        # A tab opened on the posting: a FormBridge starts its form afresh.
        reopen = getattr(bridge, "reopen", None)
        if reopen is not None:
            reopen()
        return True

    def close(needle, app=None):
        closed.append(needle)
        if getattr(bridge, "alive", None) is not None:
            bridge.alive = False
        return 1

    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url", opened)
    monkeypatch.setattr(controller_mod.browser, "open_window", opened)
    monkeypatch.setattr(controller_mod.browser, "close_windows_for", close)
    monkeypatch.setattr(controller_mod.browser, "focus_tab",
                        lambda needle, app=None: focused.append(needle)
                        or bool(getattr(bridge, "alive", True)))
    monkeypatch.setattr(controller_mod.reedit, "CHANGE_WAIT_SECS", 1.0)
    monkeypatch.setattr(notify, "ping", lambda *a, **k: True)
    monkeypatch.setattr(controller_mod, "SUBMIT_CONFIRM_SECS", 1.5)
    monkeypatch.setattr(controller_mod, "TAB_PROBE_SECS", 1.0)
    base = dict(engine="autofill", enable_autofill_bridge=False,
                page_load_secs=0, autofill_wait_secs=1, auth_result_secs=1, use_local_ai=False,
                cover_letter_engine="off", email_enabled=False,
                notify_channel="email", max_per_hour=0, max_per_day=0, keep_awake=False,
                # The first-N approval warm-up has its own tests (test_packet);
                # here "auto" means auto from the first application.
                approval_warmup_count=0)
    base.update(cfgkw)
    events = events if events is not None else []
    ctl = Controller(client_factory=lambda: None, executor_factory=lambda: None,
                     cfg=AppConfig(**base), on_event=events.append,
                     bridge=bridge,
                     # A connection per thread, on the fixture's database.
                     store_factory=lambda: Store(db_path=store.db_path))
    ctl.ledger = Ledger(path=str(tmp_path / "asset" / "applied.json"))
    ctl.closed, ctl.focused = closed, focused
    return ctl


def kinds(events):
    return [e["type"] for e in events]


class FakeCoverLetter:
    """Stands in for ajap.coverletter (owned elsewhere, maybe absent)."""

    def __init__(self, text="Dear Acme, I build robots."):
        self.text = text
        self.generated = []
        self.written = []

    def generate(self, cfg, store, listing, posting_text="", note=""):
        self.generated.append({"listing": listing["id"], "note": note,
                               "posting_text": posting_text})
        return self.text + (f" ({note})" if note else "")

    def attempt(self, cfg, store, listing, posting_text="", note=""):
        text = self.generate(cfg, store, listing, posting_text=posting_text,
                             note=note)
        return text, ("" if text else "fake letter failed")

    def write_file(self, text, profile, listing, out_dir=None, data_dir=None):
        self.written.append(text)
        return "/tmp/cover.pdf"

    def file_path(self, listing_id, data_dir=None):
        return "/tmp/cover.pdf" if self.written else None


class FakeMailer:
    def __init__(self):
        self.sent = []
        self.digests = 0

    def send_recap(self, cfg, store, listing_id):
        self.sent.append(listing_id)
        return True

    def send_digest(self, cfg, store):
        self.digests += 1
        return True


class FakeProcess:
    """Stands in for a subprocess.Popen handle."""

    def __init__(self, argv):
        self.argv = argv
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def install(monkeypatch, name, module):
    """Make `from . import <name>` inside ajap resolve to `module` — or, for
    None, raise ImportError as it would with the module absent."""
    import sys
    import ajap
    monkeypatch.setitem(sys.modules, f"ajap.{name}", module)
    if module is None:
        monkeypatch.delattr(ajap, name, raising=False)
    else:
        monkeypatch.setattr(ajap, name, module, raising=False)
