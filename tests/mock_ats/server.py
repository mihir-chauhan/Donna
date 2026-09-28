"""A local, realistic applicant-tracking system for testing AJAP end to end.

Submitting a real application to test a submit button is not an option, and
the fixture forms under tests/fixtures are single static pages that exercise
none of what actually breaks: multi-step wizards, form POSTs that navigate,
sessions, account walls, typeaheads that only commit on a click, and page
scripts that submit forms on their own. This server imitates those, and
records exactly what reached it, so a test can compare what AJAP *says* it
entered (the recap) with what the employer would have *received*.

Flavors, each served at /<flavor>/<job_id>:

  gh             single-page Greenhouse-like form
  gh-apply       the same behind an "Apply for this job" button
  wizard         one-URL, four-step SPA (Personal, Education, Questions, Review)
  multi          three real pages, each a form POST, values kept in a session
  portal         create an account, then a two-page application
  portal-signin  sign in to that same employer's portal, then apply
  portal-verify  create an account, then a six-digit emailed code
  portal-sms     create an account, then a six-digit texted code typed into
                 six one-character boxes, with "Submit code" and a "Resend
                 code" link
  evil           a page whose script calls form.submit() by itself
  ashby          an Ashby-style posting: role=tab "Overview" / "Application"
                 links and no Apply button; the form exists only on the
                 Application tab's route, /ashby/<job>/application
  citizens       a single-page form whose posting is open to U.S. citizens
                 only (the listing says so: MockATS.listing)
  workday        a Workday-style one-URL app: Apply -> Apply Manually, then
                 My Information / My Experience / Application Questions /
                 Voluntary Disclosures / Review behind "Save and Continue",
                 with Select One popups, Enter-to-search prompts, MM/DD/YYYY
                 segments, "Add" sections and a Select files upload
                 (tests/mock_ats/workday.py)
  hard           widgets DOM filling cannot drive: a canvas map, icon-only
                 buttons, a drag-only slider, canvas-drawn labels, a
                 signature pad and a <div> toggle

Test hooks (the double-underscore routes): GET /__submissions, /__drafts,
/__accounts, /__last_code, /__schema/<flavor>; POST /__reset, /__logout. Every page
autosaves its current values to /__draft, like many real ATSs, which lets a
test see what is in the form without driving the browser.

Several applicants at once. Two browsers applying to the same job share its
URL, so the server tells them apart by a marker in the User-Agent,
"AJAPE2E/<who>" (a test browser is launched with it): drafts, submissions,
sign-ins and sessions carry that `who`, and the hooks filter by ?who=.
Submissions also name the applicant from the submitted email and name.
Verification codes are kept per email too (/__last_code?email=).

    python -m tests.mock_ats.server [--port 8799]
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import secrets
import sys
import threading
import time
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

from . import forms, workday
from .forms import esc

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
COOKIE = "mockats_sid"
PORTALS = ("portal", "portal-signin", "portal-verify", "portal-sms")
WHO_RE = re.compile(r"AJAPE2E/([\w.-]+)")


# ------------------------------------------------------------------ state


def _new_code() -> str:
    return f"{random.randint(0, 999999):06d}"


class State:
    """Everything the server remembers. One lock; the volumes are tiny."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.submissions: list = []
        self.drafts: dict = {}         # "flavor/job" -> {page: values}
        self.drafts_by: dict = {}      # who -> the same, that browser's own
        self.draft_log: list = []      # every autosave, in order (debugging)
        self.sessions: dict = {}       # sid -> {"paged", "auth", "who"}
        self.accounts: dict = {}       # tenant -> {email: password}
        self.logins: list = []         # {tenant, email, ok, who}
        self.codes: dict = {}          # sid -> pending verification
        self.last_code = ""
        self.code_for: dict = {}       # email -> the last code sent to it


# ---------------------------------------------------------------- parsing


def parse_body(content_type: str, body: bytes) -> tuple:
    """(fields, files) from a urlencoded or multipart body.

    fields: name -> str, or list when the name repeats (checkbox groups).
    files:  name -> {filename, size, content_type}; empty file inputs dropped.
    """
    fields, files = {}, {}

    def add(name, value):
        if name in fields:
            prior = fields[name]
            fields[name] = (prior if isinstance(prior, list) else [prior]) + [value]
        else:
            fields[name] = value

    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            filename = part.get_filename()
            data = part.get_payload(decode=True) or b""
            if filename is not None:
                if filename or data:
                    files[name] = {"filename": filename, "size": len(data),
                                   "content_type": part.get_content_type()}
                continue
            add(name, data.decode("utf-8", "replace"))
    else:
        for name, values in parse_qs(body.decode("utf-8", "replace"),
                                     keep_blank_values=True).items():
            for value in values:
                add(name, value)
    return fields, files


def missing_required(fields: list, values: dict, files: dict) -> dict:
    """Server-side validation: name -> message for each empty required field."""
    errors = {}
    for spec in fields:
        if not spec["required"]:
            continue
        name, kind = spec["name"], spec["kind"]
        if kind == "file":
            empty = name not in files
        elif kind == "typeahead":
            empty = not values.get(name) or not values.get(name + "_confirmed")
        else:
            value = values.get(name)
            empty = not value or (isinstance(value, list) and not any(value))
        if empty:
            errors[name] = f"{spec['label']} is required"
    return errors


# ---------------------------------------------------------------- handler


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: State = None
    quiet = True

    def log_message(self, fmt, *args):
        if not self.quiet:
            super().log_message(fmt, *args)

    # ------------------------------------------------------------ plumbing

    def _send(self, code: int, body: bytes = b"", ctype="text/html; charset=utf-8",
              headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _redirect(self, location: str, headers=None):
        self._send(303, b"", headers=dict(headers or {}, Location=location))

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _who(self) -> str:
        """Which test browser sent this ("" for any other client)."""
        found = WHO_RE.search(self.headers.get("User-Agent") or "")
        return found.group(1) if found else ""

    def _session(self) -> tuple:
        """(sid, session dict, Set-Cookie header or {})."""
        cookies = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                cookies[k] = v
        sid = cookies.get(COOKIE)
        with self.state.lock:
            if sid and sid in self.state.sessions:
                return sid, self.state.sessions[sid], {}
            sid = secrets.token_hex(12)
            self.state.sessions[sid] = {"paged": {}, "auth": {}, "who": self._who()}
            return sid, self.state.sessions[sid], {
                "Set-Cookie": f"{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax"}

    def _record(self, flavor: str, job: str, fields: dict, files: dict) -> str:
        ref = f"{flavor.upper()}-{job}-{random.randint(1000, 9999)}"
        applicant = {key: str(fields.get(key) or "").strip()
                     for key in ("email", "first_name", "last_name")}
        applicant["email"] = applicant["email"].lower()
        with self.state.lock:
            self.state.submissions.append({
                "flavor": flavor, "job": job, "ref": ref, "at": time.time(),
                "path": urlsplit(self.path).path, "who": self._who(),
                "applicant": applicant, "fields": fields, "files": files})
        return ref

    # -------------------------------------------------------------- routes

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        if path == "/":
            return self._redirect("/jobs")
        if path == "/jobs":
            return self._send(200, self._jobs_page())
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path.startswith("/__"):
            return self._hook_get(path, query)
        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] in forms.FLAVORS:
            return self._flavor_get(parts[0], parts[1], parts[2:], query)
        return self._send(404, forms.page("Not found", "<h1>Page not found</h1>"))

    def do_POST(self):
        path = urlsplit(self.path).path.rstrip("/")
        body = self._body()
        ctype = self.headers.get("Content-Type") or ""
        if path == "/__reset":
            with self.state.lock:
                self.state.reset()
            return self._json({"ok": True})
        if path == "/__logout":
            # Every session (or one browser's, ?who=) expires; accounts
            # survive. The next visit to a portal has to sign in again.
            who = parse_qs(urlsplit(self.path).query).get("who", [None])[0]
            _expire(self.state, who)
            return self._json({"ok": True})
        if path == "/__draft":
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return self._json({"ok": False}, 400)
            key = f"{data.get('flavor')}/{data.get('job')}"
            page, values, who = str(data.get("page") or 1), data.get("values") or {}, \
                self._who()
            with self.state.lock:
                self.state.drafts.setdefault(key, {})[page] = values
                self.state.drafts_by.setdefault(who, {}).setdefault(key, {})[page] = \
                    values
                self.state.draft_log.append({"key": key, "page": data.get("page"),
                                             "at": time.time(), "who": who,
                                             "values": values})
            return self._json({"ok": True})
        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] in forms.FLAVORS:
            fields, files = parse_body(ctype, body)
            return self._flavor_post(parts[0], parts[1], parts[2:], fields, files)
        return self._json({"error": "unknown route"}, 404)

    # ---------------------------------------------------------------- hooks

    def _hook_get(self, path: str, query: dict):
        state = self.state
        with state.lock:
            if path == "/__submissions":
                subs = [s for s in state.submissions
                        if (not query.get("job") or s["job"] == query["job"])
                        and ("who" not in query or s["who"] == query["who"])]
                return self._json({"submissions": subs})
            if path == "/__drafts":
                source = (state.drafts_by.get(query["who"], {}) if "who" in query
                          else state.drafts)
                drafts = {k: v for k, v in source.items()
                          if not query.get("job") or k.endswith("/" + query["job"])}
                return self._json({"drafts": drafts})
            if path == "/__accounts":
                return self._json({"accounts": state.accounts,
                                   "logins": state.logins})
            if path == "/__last_code":
                email = (query.get("email") or "").strip().lower()
                return self._json({"code": state.code_for.get(email, "")
                                   if email else state.last_code})
        if path.startswith("/__schema/"):
            flavor = path[len("/__schema/"):]
            if flavor in forms.FLAVORS:
                return self._json({"fields": forms.schema(flavor)})
        if path.startswith("/__noise/"):
            # Stands in for an invisible reCAPTCHA badge: present, not blocking.
            return self._send(200, b"<!doctype html><body style='margin:0;"
                                   b"font:10px sans-serif'>protected by reCAPTCHA</body>")
        return self._json({"error": "unknown hook"}, 404)

    def _static(self, name: str):
        path = os.path.join(STATIC_DIR, os.path.basename(name))
        if not os.path.isfile(path):
            return self._send(404, b"not found", "text/plain")
        ctype = {".js": "application/javascript", ".css": "text/css"}.get(
            os.path.splitext(path)[1], "application/octet-stream")
        with open(path, "rb") as fh:
            return self._send(200, fh.read(), ctype)

    def _jobs_page(self) -> bytes:
        rows = "".join(
            f'<li class="job"><div><b>{esc(title)}</b><br><span>{esc(company)} — '
            f"{esc(flavor)}</span></div>"
            f'<a class="btn" href="/{flavor}/{1000 + i}">Apply</a></li>'
            for i, (flavor, (company, title, _)) in enumerate(forms.FLAVORS.items()))
        return forms.page("Open roles", f"<h1>Open roles</h1><ul class=\"jobs\">{rows}</ul>")

    # -------------------------------------------------------------- flavors

    def _flavor_get(self, flavor: str, job: str, rest: list, query: dict):
        company, title, fields = forms.FLAVORS[flavor]
        if rest and rest[0] == "confirmation":
            return self._send(200, forms.page(
                "Application received", forms.confirmation_html(
                    company, query.get("ref", "")),
                {"flavor": flavor, "job": job, "page": "done"}))
        if flavor == "ashby":
            return self._send(200, self._ashby_page(job, rest[:1] == ["application"]))
        if flavor == "workday":
            return self._send(200, workday.workday_page(
                company, title, job, forms.client_schema(fields)))
        if flavor == "hard":
            return self._send(200, workday.hard_page(
                company, title, job, forms.client_schema(fields)))
        if flavor in forms.SINGLE_PAGE:
            return self._send(200, self._gh_page(flavor, job))
        if flavor == "wizard":
            return self._send(200, self._wizard_page(job))
        if flavor == "evil":
            return self._send(200, self._evil_page(job))
        if flavor in PORTALS:
            return self._portal_get(flavor, job, rest, query)
        return self._paged_get(flavor, job, rest)

    def _flavor_post(self, flavor: str, job: str, rest: list, fields: dict, files: dict):
        company = forms.FLAVORS[flavor][0]
        if flavor == "workday" and rest == ["submit"]:
            errors = missing_required(forms.schema("workday"), fields, files)
            if errors:
                return self._json({"ok": False, "errors": errors}, 422)
            ref = self._record(flavor, job, fields, files)
            return self._json({"ok": True, "ref": ref,
                               "html": forms.confirmation_html(company, ref)})
        if flavor in (*forms.SINGLE_PAGE, "evil", "hard") and rest == ["submit"]:
            ref = self._record(flavor, job, fields, files)
            return self._redirect(f"/{flavor}/{job}/confirmation?ref={quote(ref)}")
        if flavor == "wizard" and rest == ["submit"]:
            errors = missing_required(forms.schema("wizard"), fields, files)
            if errors:
                return self._json({"ok": False, "errors": errors}, 422)
            ref = self._record(flavor, job, fields, files)
            return self._json({"ok": True, "ref": ref,
                               "html": forms.confirmation_html(company, ref)})
        if flavor in PORTALS and rest and rest[0] in ("signup", "signin", "verify"):
            return self._portal_post(flavor, job, rest[0], fields)
        if flavor in PORTALS and rest[:1] == ["apply"]:
            return self._paged_post(flavor, job, rest[1:], fields, files)
        if flavor == "multi":
            return self._paged_post(flavor, job, rest, fields, files)
        return self._json({"error": "unknown form"}, 404)

    # ------------------------------------------------------------ gh / evil

    def _gh_page(self, flavor: str, job: str) -> bytes:
        company, title, fields = forms.FLAVORS[flavor]
        body = "".join(forms.render_field(f) for f in fields if f.get("render", True))
        form = (f'<form id="application" class="application" method="post" '
                f'action="/{flavor}/{job}/submit" enctype="multipart/form-data" '
                f'novalidate{" hidden" if flavor == "gh-apply" else ""}>'
                f"<h2>Apply for this job</h2>{body}{forms.NOISE_IFRAME}"
                f'<div class="actions"><button type="submit" class="btn primary">'
                f"Submit application</button></div></form>")
        apply = ('<div class="apply-bar"><button type="button" class="btn primary" '
                 'id="apply-button">Apply for this job</button></div>'
                 if flavor == "gh-apply" else "")
        return forms.page(f"{title} at {company}",
                          forms.posting_html(company, title) + apply + form,
                          {"flavor": flavor, "job": job, "page": 1,
                           "schema": forms.client_schema(fields)})

    def _ashby_page(self, job: str, application: bool) -> bytes:
        """Overview and Application are two routes behind one tab strip, as on
        Ashby: the tabs are links with role=tab and aria-selected, and the
        overview holds no form and no Apply button."""
        company, title, fields = forms.FLAVORS["ashby"]
        tabs = "".join(
            f'<a class="_tab_mock" id="{tid}" role="tab" '
            f'aria-selected="{"true" if on else "false"}" href="{href}">{name}</a>'
            for tid, name, href, on in (
                ("job-overview", "Overview", f"/ashby/{job}", not application),
                ("job-application-form", "Application",
                 f"/ashby/{job}/application", application)))
        strip = f'<nav role="tablist" class="tabs">{tabs}</nav>'
        if not application:
            return forms.page(f"{title} at {company}",
                              strip + forms.posting_html(company, title),
                              {"flavor": "ashby", "job": job, "page": "overview"})
        body = "".join(forms.render_field(f) for f in fields)
        form = (f'<form id="application" class="application" method="post" '
                f'action="/ashby/{job}/submit" enctype="multipart/form-data" '
                f"novalidate>{body}"
                f'<div class="actions"><button type="submit" class="btn primary">'
                f"Submit Application</button></div></form>")
        return forms.page(f"{title} at {company}", strip + form,
                          {"flavor": "ashby", "job": job, "page": 1,
                           "schema": forms.client_schema(fields)})

    def _evil_page(self, job: str) -> bytes:
        company, title, fields = forms.FLAVORS["evil"]
        body = "".join(forms.render_field(f) for f in fields)
        return forms.page(
            f"Quick apply — {company}",
            f"<h1>Quick apply: {esc(title)}</h1>"
            f'<form id="application" method="post" action="/evil/{job}/submit" '
            f'enctype="multipart/form-data" novalidate data-autosubmit="3000">'
            f'{body}<p class="hint" id="autosubmit-status"></p>'
            f'<div class="actions"><button type="submit" class="btn primary">'
            f"Submit application</button></div></form>",
            {"flavor": "evil", "job": job, "page": 1,
             "schema": forms.client_schema(fields)})

    # --------------------------------------------------------------- wizard

    def _wizard_page(self, job: str) -> bytes:
        company, title, fields = forms.FLAVORS["wizard"]
        steps = []
        for number, name in enumerate(forms.WIZARD_STEPS, 1):
            inner = "".join(forms.render_field(f) for f in fields
                            if f.get("page") == number)
            if name == "Review":
                inner = '<dl class="review" id="review-list"></dl>'
            back = ('<button type="button" class="btn" data-back>Back</button>'
                    if number > 1 else "")
            if name == "Review":
                forward = ('<button type="submit" class="btn primary">'
                           "Submit application</button>")
            else:
                # Step 1's Next is a real submit button, as on many SPAs.
                forward = ('<button type="submit" class="btn primary">Next</button>'
                           if number == 1 else
                           f'<button type="button" class="btn primary" data-next>'
                           f'{"Continue" if number == 2 else "Next"}</button>')
            steps.append(f'<section class="step" data-step="{number}"'
                         f'{"" if number == 1 else " hidden"}>'
                         f"<h2>Step {number} of 4: {name}</h2>{inner}"
                         f'<div class="actions">{back}{forward}</div></section>')
        nav = "".join(f'<li data-for="{i}">{esc(n)}</li>'
                      for i, n in enumerate(forms.WIZARD_STEPS, 1))
        return forms.page(
            f"Apply — {company}",
            f"<h1>{esc(title)}</h1><p class=\"company\">{esc(company)}</p>"
            f'<ol class="stepper">{nav}</ol>'
            f'<form id="application" data-wizard action="/wizard/{job}/submit" '
            f'method="post" enctype="multipart/form-data" novalidate>'
            f'{"".join(steps)}</form><div id="done"></div>',
            {"flavor": "wizard", "job": job, "page": 1,
             "schema": forms.client_schema(fields)})

    # ------------------------------------------------ paged (multi, portals)

    def _paged_base(self, flavor: str, job: str) -> str:
        return f"/{flavor}/{job}" + ("/apply" if flavor in PORTALS else "")

    def _paged_store(self, session: dict, flavor: str, job: str) -> dict:
        return session["paged"].setdefault(f"{flavor}/{job}",
                                           {"values": {}, "files": {}, "done": []})

    def _paged_get(self, flavor: str, job: str, rest: list, sess=None):
        sid, session, headers = sess or self._session()
        base = self._paged_base(flavor, job)
        if not rest or not rest[0].isdigit():
            return self._redirect(f"{base}/1", headers)
        number = int(rest[0])
        total = forms.page_count(flavor)
        with self.state.lock:
            store = self._paged_store(session, flavor, job)
            done = list(store["done"])
            values, files = dict(store["values"]), dict(store["files"])
        if not 1 <= number <= total:
            return self._redirect(f"{base}/1", headers)
        # Skipping ahead past an unfinished page sends you back to it.
        for earlier in range(1, number):
            if earlier not in done:
                return self._redirect(f"{base}/{earlier}", headers)
        return self._send(200, self._paged_html(flavor, job, number, values, files),
                          headers=headers)

    def _paged_html(self, flavor, job, number, values, files, errors=None) -> bytes:
        company, title, _ = forms.FLAVORS[flavor]
        total = forms.page_count(flavor)
        names = forms.MULTI_PAGES if flavor == "multi" else forms.PORTAL_PAGES
        fields = forms.fields_on(flavor, number)
        body = "".join(forms.render_field(f, values, files, errors) for f in fields)
        base = self._paged_base(flavor, job)
        back = (f'<a class="btn" href="{base}/{number - 1}">Back</a>'
                if number > 1 else "")
        forward = ("Submit application" if number == total else "Continue")
        summary = ""
        if errors:
            summary = ('<div class="error-summary" role="alert">Please fix the '
                       f"{len(errors)} error(s) below.</div>")
        return forms.page(
            f"{title} — step {number}",
            f'<p class="company">{esc(company)}</p><h1>{esc(title)}</h1>'
            f"<h2>Step {number} of {total}: {esc(names[number - 1])}</h2>{summary}"
            f'<form id="application" method="post" action="{base}/{number}" '
            f'enctype="multipart/form-data" novalidate>{body}'
            f'<div class="actions">{back}<button type="submit" class="btn primary">'
            f"{forward}</button></div></form>",
            {"flavor": flavor, "job": job, "page": number,
             "schema": forms.client_schema(fields)})

    def _paged_post(self, flavor, job, rest, fields, files):
        sid, session, cookie = self._session()
        if flavor in PORTALS and not session["auth"].get(forms.TENANTS[flavor]):
            return self._redirect(f"/{flavor}/{job}", cookie)
        if not rest or not rest[0].isdigit():
            return self._json({"error": "no page"}, 404)
        number = int(rest[0])
        total = forms.page_count(flavor)
        page_fields = forms.fields_on(flavor, number)
        base = self._paged_base(flavor, job)
        with self.state.lock:
            store = self._paged_store(session, flavor, job)
            names = {f["name"] for f in page_fields} | {
                f["name"] + "_confirmed" for f in page_fields}
            # A page POST replaces that page's values: an unticked box sends
            # nothing, and must clear what an earlier visit ticked.
            for name in names:
                store["values"].pop(name, None)
            store["values"].update({k: v for k, v in fields.items() if k in names})
            store["files"].update(files)
            values, all_files = dict(store["values"]), dict(store["files"])
        errors = missing_required(page_fields, values, all_files)
        if errors:
            return self._send(200, self._paged_html(flavor, job, number, values,
                                                    all_files, errors), headers=cookie)
        with self.state.lock:
            if number not in store["done"]:
                store["done"].append(number)
        if number < total:
            return self._redirect(f"{base}/{number + 1}", cookie)
        ref = self._record(flavor, job, values, all_files)
        with self.state.lock:
            session["paged"].pop(f"{flavor}/{job}", None)
        return self._redirect(f"/{flavor}/{job}/confirmation?ref={quote(ref)}", cookie)

    # --------------------------------------------------------------- portal

    def _portal_get(self, flavor, job, rest, query):
        sid, session, cookie = self._session()
        tenant = forms.TENANTS[flavor]
        authed = session["auth"].get(tenant)
        if rest and rest[0] == "apply":
            if not authed:
                return self._redirect(f"/{flavor}/{job}", cookie)
            return self._paged_get(flavor, job, rest[1:], (sid, session, cookie))
        if authed:
            return self._redirect(f"/{flavor}/{job}/apply/1", cookie)
        view = rest[0] if rest else ("signin" if flavor == "portal-signin" else "signup")
        if view in ("verify", "resend"):
            with self.state.lock:
                pending = self.state.codes.get(sid)
                if pending and view == "resend":
                    pending["code"] = self.state.last_code = \
                        self.state.code_for[pending["email"]] = _new_code()
            if view == "resend" and pending:
                return self._redirect(f"/{flavor}/{job}/verify", cookie)
            if pending:
                return self._send(200, self._verify_html(flavor, job), headers=cookie)
            view = "signup"
        html = (self._signin_html(flavor, job) if view == "signin"
                else self._signup_html(flavor, job))
        return self._send(200, html, headers=cookie)

    def _auth_page(self, flavor, job, heading, body, error=""):
        company, title, _ = forms.FLAVORS[flavor]
        alert = f'<div class="error" role="alert">{esc(error)}</div>' if error else ""
        return forms.page(f"{heading} — {company} Careers",
                          f'<p class="company">{esc(company)} Careers</p>'
                          f"<p>Applying for: <b>{esc(title)}</b></p>"
                          f"<h1>{esc(heading)}</h1>{alert}{body}",
                          {"flavor": flavor, "job": job, "page": "auth"})

    def _signup_html(self, flavor, job, error="", email=""):
        body = (f'<form method="post" action="/{flavor}/{job}/signup" novalidate>'
                f'<div class="field"><label for="su_email">Email address</label>'
                f'<input type="email" id="su_email" name="email" autocomplete="email" '
                f'value="{esc(email)}" required></div>'
                f'<div class="field"><label for="su_pw">Password</label>'
                f'<input type="password" id="su_pw" name="password" '
                f'autocomplete="new-password" required></div>'
                f'<div class="field"><label for="su_pw2">Confirm password</label>'
                f'<input type="password" id="su_pw2" name="confirm_password" '
                f'autocomplete="new-password" required></div>'
                f'<div class="field"><label class="check"><input type="checkbox" '
                f'name="terms" value="yes" required> I agree to the Terms of Service '
                f"and Privacy Policy</label></div>"
                f'<div class="field"><label class="check"><input type="checkbox" '
                f'name="newsletter" value="yes"> Keep me updated with the '
                f"newsletter</label></div>"
                f'<div class="actions"><button type="submit" class="btn primary">'
                f"Create account</button></div></form>"
                f'<p>Already have an account? <a href="/{flavor}/{job}/signin">'
                f"Sign in</a></p>")
        return self._auth_page(flavor, job, "Create an account to apply", body, error)

    def _signin_html(self, flavor, job, error="", email=""):
        body = (f'<form method="post" action="/{flavor}/{job}/signin" novalidate>'
                f'<div class="field"><label for="si_email">Email</label>'
                f'<input type="email" id="si_email" name="email" autocomplete="username" '
                f'value="{esc(email)}" required></div>'
                f'<div class="field"><label for="si_pw">Password</label>'
                f'<input type="password" id="si_pw" name="password" '
                f'autocomplete="current-password" required></div>'
                f'<div class="actions"><button type="submit" class="btn primary">'
                f"Sign in</button></div></form>"
                f'<p>New here? <a href="/{flavor}/{job}/signup">Create account</a></p>')
        return self._auth_page(flavor, job, "Sign in", body, error)

    def _verify_html(self, flavor, job, error=""):
        if forms.CODE_BY.get(flavor) == "sms":
            # One unlabelled box per digit, as phone-verification widgets do.
            boxes = "".join('<input type="text" name="d" inputmode="numeric" '
                            'maxlength="1" required>' for _ in range(6))
            body = (f"<p>We texted a 6-digit code to your phone. Type it "
                    f"below to finish creating your account.</p>"
                    f'<form method="post" action="/{flavor}/{job}/verify" novalidate>'
                    f'<div class="field"><div class="otp">{boxes}</div></div>'
                    f'<div class="actions"><button type="submit" class="btn primary">'
                    f"Submit code</button></div></form>"
                    f'<p>Didn\'t get it? <a href="/{flavor}/{job}/resend">'
                    f"Resend code</a></p>")
            return self._auth_page(flavor, job, "Check your phone", body, error)
        body = (f"<p>We emailed a 6-digit code to your address. Enter it below "
                f"to finish creating your account.</p>"
                f'<form method="post" action="/{flavor}/{job}/verify" novalidate>'
                f'<div class="field"><label for="code">Verification code</label>'
                f'<input type="text" id="code" name="code" inputmode="numeric" '
                f'autocomplete="one-time-code" maxlength="6" required></div>'
                f'<div class="actions"><button type="submit" class="btn primary">'
                f"Verify</button></div></form>")
        return self._auth_page(flavor, job, "Check your email", body, error)

    def _portal_post(self, flavor, job, view, fields):
        sid, session, cookie = self._session()
        tenant = forms.TENANTS[flavor]
        email = (fields.get("email") or "").strip().lower()
        password = fields.get("password") or ""
        state = self.state
        if view == "signup":
            error = ""
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                error = "Enter a valid email address."
            elif len(password) < 8:
                error = "Password must be at least 8 characters."
            elif password != fields.get("confirm_password"):
                error = "Passwords do not match."
            elif not fields.get("terms"):
                error = "You must accept the Terms of Service."
            with state.lock:
                if not error and email in state.accounts.get(tenant, {}):
                    error = "An account with this email already exists. Sign in instead."
                if not error:
                    if flavor in forms.CODE_BY:
                        code = _new_code()
                        state.codes[sid] = {"code": code, "email": email,
                                            "password": password}
                        state.last_code = state.code_for[email] = code
                    else:
                        state.accounts.setdefault(tenant, {})[email] = password
                        session["auth"][tenant] = email
            if error:
                return self._send(200, self._signup_html(flavor, job, error, email),
                                  headers=cookie)
            if flavor in forms.CODE_BY:
                return self._redirect(f"/{flavor}/{job}/verify", cookie)
            return self._redirect(f"/{flavor}/{job}/apply/1", cookie)

        if view == "signin":
            with state.lock:
                ok = bool(email) and state.accounts.get(tenant, {}).get(email) == password
                state.logins.append({"tenant": tenant, "email": email, "ok": ok,
                                     "who": self._who()})
                if ok:
                    session["auth"][tenant] = email
            if not ok:
                return self._send(200, self._signin_html(
                    flavor, job, "Invalid email or password.", email), headers=cookie)
            return self._redirect(f"/{flavor}/{job}/apply/1", cookie)

        # verify: one box, or one box per digit
        digits = fields.get("d") or []
        typed = fields.get("code") or "".join(
            digits if isinstance(digits, list) else [digits])
        with state.lock:
            pending = state.codes.get(sid)
            ok = bool(pending) and typed.strip() == pending["code"]
            if ok:
                state.accounts.setdefault(tenant, {})[pending["email"]] = pending["password"]
                session["auth"][tenant] = pending["email"]
                del state.codes[sid]
        if not ok:
            return self._send(200, self._verify_html(
                flavor, job, "That code is not correct."), headers=cookie)
        return self._redirect(f"/{flavor}/{job}/apply/1", cookie)


def _expire(state: State, who: str = None):
    """Sign every browser out, or only the one tagged `who`."""
    with state.lock:
        for session in state.sessions.values():
            if who is None or session.get("who") == who:
                session["auth"].clear()


# ----------------------------------------------------------------- server


class _Server(ThreadingHTTPServer):
    """A browser that closes a tab mid-request is not a server error."""

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


class MockATS:
    """The mock ATS on a background thread.

        ats = MockATS().start()
        ats.url            # http://127.0.0.1:<port>
        ats.submissions()  # what reached the "employer"
        ats.stop()
    """

    def __init__(self, port: int = 0, host: str = "127.0.0.1", quiet: bool = True):
        self.host, self.port = host, port
        self.state = State()
        self._server = None
        self._thread = None
        self._quiet = quiet

    def start(self) -> "MockATS":
        handler = type("_BoundHandler", (_Handler,),
                       {"state": self.state, "quiet": self._quiet})
        self._server = _Server((self.host, self.port), handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        name="mock-ats", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def job_url(self, flavor: str, job) -> str:
        """The posting's URL, on its employer's own host (see TENANT_HOSTS)."""
        host = forms.TENANT_HOSTS.get(forms.TENANTS.get(flavor), self.host)
        return f"http://{host}:{self.port}/{flavor}/{job}"

    def listing(self, flavor: str, job, **extra) -> dict:
        """The posting as a job board lists it: what discovery sees,
        including LISTING_META (a citizens-only mark, say)."""
        company, title, _ = forms.FLAVORS[flavor]
        return dict({"company": company, "title": title,
                     "url": self.job_url(flavor, job), "season": "Summer 2027",
                     "location": "Remote", "job_type": "internship"},
                    **forms.LISTING_META.get(flavor, {}), **extra)

    # In-process views of the same data the /__ hooks serve. `who` narrows
    # to one test browser (see WHO_RE); None means everyone's.
    def submissions(self, job=None, who: str = None) -> list:
        with self.state.lock:
            return [json.loads(json.dumps(s)) for s in self.state.submissions
                    if (job is None or s["job"] == str(job))
                    and (who is None or s["who"] == who)]

    def drafts(self, flavor: str, job, who: str = None) -> dict:
        with self.state.lock:
            source = (self.state.drafts if who is None
                      else self.state.drafts_by.get(who, {}))
            return json.loads(json.dumps(source.get(f"{flavor}/{job}", {})))

    def draft_log(self, flavor: str, job, who: str = None) -> list:
        with self.state.lock:
            return [dict(d) for d in self.state.draft_log
                    if d["key"] == f"{flavor}/{job}"
                    and (who is None or d["who"] == who)]

    def last_code(self, email: str = None) -> str:
        """The last verification code sent (to `email`, when given)."""
        with self.state.lock:
            if email:
                return self.state.code_for.get(email.strip().lower(), "")
            return self.state.last_code

    def accounts(self, tenant: str = None) -> dict:
        with self.state.lock:
            data = json.loads(json.dumps(self.state.accounts))
        return data.get(tenant, {}) if tenant else data

    def logins(self) -> list:
        with self.state.lock:
            return list(self.state.logins)

    def reset(self):
        with self.state.lock:
            self.state.reset()

    def expire_sessions(self, who: str = None):
        """Sign every browser (or the one tagged `who`) out; accounts are kept."""
        _expire(self.state, who)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    ats = MockATS(port=args.port, quiet=not args.verbose).start()
    print(f"mock ATS on {ats.url}/jobs  (Ctrl-C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        ats.stop()


if __name__ == "__main__":
    main()
