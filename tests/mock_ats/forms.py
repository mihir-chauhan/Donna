"""Form schemas for the mock ATS, and the HTML they render to.

Every flavor is described as data first — field name, visible label, kind,
required flag, options, and *how* the label is attached — and rendered from
that. Two reasons:

  * The DOM patterns are the thing under test. Real ATS markup attaches labels
    five different ways (label[for], a wrapping <label>, aria-labelledby, a
    placeholder and nothing else, a fieldset legend) and marks required fields
    either with the attribute or with nothing but a red asterisk. Declaring the
    pattern per field makes each one deliberate and easy to extend.
  * The harness needs the same schema to check the recap: a recap answer is
    matched to the field by its label, and the value the server received is
    translated from option value back to option text through it.

Nothing here imports ajap. The mock is a stand-in for the outside world.
"""
from __future__ import annotations

import html
import json

# ------------------------------------------------------------------ fields


def field(name: str, label: str, kind: str = "text", *, required: bool = False,
          req: str = "attr", style: str = "for", options=None, placeholder="",
          **extra) -> dict:
    """One form control.

    kind:  text | email | tel | url | textarea | select | radio | checkboxes |
           checkbox | file | typeahead | combobox | phone | dial_code (the
           phone widget's country picker, rendered by "phone")
    req:   how `required` is expressed — "attr" (attribute + asterisk),
           "star" (asterisk only; the element itself says nothing),
           "aria" (aria-required only).
    style: how the label is attached — "for" | "wrap" | "aria" |
           "placeholder" | "legend" (groups always use a legend).
    options: [(value, text)] for select/radio/checkboxes/combobox;
             [text] for typeahead suggestions.
    extra: page (1-based page/step), prefilled (the page sets a default),
           autocomplete, accept.
    """
    spec = {"name": name, "label": label, "kind": kind, "required": required,
            "req": req, "style": style, "options": list(options or []),
            "placeholder": placeholder, "page": 1}
    spec.update(extra)
    return spec


YES_NO = [("1", "Yes"), ("0", "No")]
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

GH_LOCATIONS = [
    "Springfield, Illinois, United States",
    "Springfield, Indiana, United States",
    "Springfield, Louisiana, United States",
    "Springfield, Ohio, United States",
    "Chicago, Illinois, United States",
    "San Francisco, California, United States",
    "New York, New York, United States",
]

COUNTRIES = ["Canada", "India", "United Kingdom", "United States",
             "United States Minor Outlying Islands", "Vietnam"]

DIAL_CODES = [("US", "United States", "+1"), ("CA", "Canada", "+1"),
              ("VN", "Vietnam", "+84"), ("GB", "United Kingdom", "+44"),
              ("IN", "India", "+91")]

HEAR = [("", "Select..."), ("li", "LinkedIn"), ("jb", "Job board"),
        ("ref", "Referral"), ("site", "Company website"), ("oth", "Other")]

# Greenhouse's own EEO wording, option ids and all.
GH_EEO = [
    field("gender", "Gender", "select",
          options=[("", "Select..."), ("1", "Male"), ("2", "Female"),
                   ("3", "Decline To Self Identify")]),
    field("hispanic", "Are you Hispanic/Latino?", "select",
          options=[("", "Select..."), ("1", "Yes"), ("2", "No"),
                   ("3", "Decline To Self Identify")]),
    field("race", "Race", "select",
          options=[("", "Select..."), ("1", "American Indian or Alaska Native"),
                   ("2", "Asian"), ("3", "Black or African American"),
                   ("4", "Hispanic or Latino"), ("5", "White"),
                   ("6", "Native Hawaiian or Other Pacific Islander"),
                   ("7", "Two or More Races"), ("8", "Decline To Self Identify")]),
    field("veteran", "Veteran Status", "select", required=True,
          options=[("", "Select..."), ("1", "I am not a protected veteran"),
                   ("2", "I identify as one or more of the classifications of "
                         "protected veteran"),
                   ("3", "I don't wish to answer")]),
    field("disability", "Disability Status", "select",
          options=[("", "Select..."),
                   ("1", "Yes, I have a disability (or previously had a disability)"),
                   ("2", "No, I do not have a disability and have not had one "
                         "in the past"),
                   ("3", "I do not want to answer")]),
]

GH_FIELDS = [
    field("first_name", "First Name", required=True),
    field("last_name", "Last Name", required=True, req="star"),
    field("email", "Email", "email", required=True, style="aria"),
    field("phone", "Phone", "phone", required=True),
    # The phone widget's own country picker: rendered by the "phone" field,
    # declared here so its value can be matched like any other field.
    field("phone_country", "Selected country", "dial_code", render=False,
          prefilled=True, options=[(c, f"{n} {d}") for c, n, d in DIAL_CODES]),
    field("location", "Location (City)", "typeahead", required=True, req="star",
          options=GH_LOCATIONS),
    field("country", "Country", "combobox", required=True, req="aria",
          options=[(c, c) for c in COUNTRIES]),
    field("linkedin", "LinkedIn Profile", "url", style="placeholder"),
    field("website", "Website", "url", style="wrap"),
    field("resume", "Resume/CV", "file", required=True, accept=".pdf,.doc,.docx"),
    field("cover_letter", "Cover Letter", "file", accept=".pdf,.doc,.docx"),
    field("why", "Why do you want to work here?", "textarea", required=True),
    field("work_auth", "Are you legally authorized to work in the United States?",
          "select", required=True, req="star", options=[("", "Select...")] + YES_NO),
    field("sponsorship", "Will you now or in the future require sponsorship for "
                         "employment visa status (e.g. H-1B visa status)?",
          "select", required=True, req="star", options=[("", "Select...")] + YES_NO),
    field("hear", "How did you hear about this job?", "select", options=HEAR),
    *GH_EEO,
    field("privacy_consent", "I agree to the privacy policy", "checkbox",
          required=True, style="wrap"),
    field("marketing", "Send me job alerts and marketing emails about future "
                       "opportunities", "checkbox", style="wrap"),
]

WIZARD_STEPS = ["Personal", "Education", "Questions", "Review"]
WIZARD_FIELDS = [
    field("first_name", "First name", required=True, page=1),
    field("last_name", "Last name", required=True, page=1),
    field("email", "Email address", "email", required=True, page=1),
    field("phone", "Phone number", "tel", required=True, req="star", page=1),
    field("preferred_name", "Preferred name", style="wrap", page=1),
    field("resume", "Resume", "file", required=True, page=1, accept=".pdf"),
    field("school", "School", "select", required=True, page=2,
          options=[("", "Select..."), ("su", "State University"),
                   ("sue", "State University - Eastfield"),
                   ("suo", "State University Online"),
                   ("mu", "Metro University Central"), ("other", "Other")]),
    field("degree", "Degree", "select", required=True, page=2,
          options=[("", "Select..."), ("hs", "High School Diploma"),
                   ("as", "Associate's Degree"), ("ba", "Bachelor's Degree"),
                   ("ms", "Master's Degree"), ("phd", "Doctorate")]),
    field("major", "Major / field of study", required=True, page=2),
    field("grad_month", "Graduation month", "select", required=True, page=2,
          options=[("", "Month")] + [(m, m) for m in MONTHS]),
    field("grad_year", "Graduation year", "select", required=True, page=2,
          options=[("", "Year")] + [(str(y), str(y)) for y in range(2024, 2031)]),
    field("gpa", "GPA", page=2),
    field("adult", "Are you 18 years of age or older?", "radio", required=True,
          page=3, options=YES_NO),
    field("skills", "Which of these have you used? (select all that apply)",
          "checkboxes", page=3,
          options=[("py", "Python"), ("java", "Java"), ("go", "Go"),
                   ("rust", "Rust"), ("k8s", "Kubernetes")]),
    field("project", "Describe a project you are proud of", "textarea",
          required=True, req="star", page=3),
    field("salary", "What are your salary expectations?", page=3),
]

MULTI_PAGES = ["Contact information", "Education & eligibility", "Voluntary disclosures"]
MULTI_FIELDS = [
    field("first_name", "First Name", required=True, page=1),
    field("last_name", "Last Name", required=True, page=1),
    field("email", "Email", "email", required=True, page=1, autocomplete="email"),
    field("phone", "Phone", "tel", required=True, page=1),
    field("linkedin", "LinkedIn URL", "url", page=1),
    field("resume", "Resume", "file", required=True, page=1, accept=".pdf"),
    field("school", "School", "select", required=True, page=2,
          options=[("", "Select..."), ("1", "Metro University Central"),
                   ("2", "State University"), ("3", "State University - Eastfield"),
                   ("4", "Other")]),
    field("degree", "Degree", "select", required=True, page=2,
          options=[("", "Select..."), ("1", "Associate's"), ("2", "Bachelor's"),
                   ("3", "Master's"), ("4", "PhD")]),
    field("major", "Major", required=True, page=2),
    field("grad_date", "Expected graduation date", required=True, page=2,
          placeholder="Month YYYY"),
    field("gpa", "GPA", page=2),
    field("cover_letter", "Cover letter", "file", page=2, accept=".pdf"),
    field("work_auth", "Are you legally authorized to work in the United States?",
          "radio", required=True, page=2, options=[("yes", "Yes"), ("no", "No")]),
    field("sponsorship", "Will you now or in the future require visa sponsorship?",
          "radio", required=True, page=2, options=[("yes", "Yes"), ("no", "No")]),
    field("gender", "Gender", "select", page=3,
          options=[("", "Select..."), ("m", "Male"), ("f", "Female"),
                   ("nb", "Non-binary"), ("x", "I don't wish to answer")]),
    field("race", "Race / ethnicity", "select", page=3,
          options=[("", "Select..."), ("a", "Asian"), ("b", "Black or African American"),
                   ("h", "Hispanic or Latino"), ("w", "White"),
                   ("x", "I don't wish to answer")]),
    field("veteran", "Protected veteran status", "select", page=3,
          options=[("", "Select..."), ("y", "Yes"), ("n", "No"),
                   ("x", "I don't wish to answer")]),
    field("disability", "Disability status", "select", page=3,
          options=[("", "Select..."), ("y", "Yes"), ("n", "No"),
                   ("x", "I don't wish to answer")]),
    field("hear", "How did you hear about us?", "select", page=3, options=HEAR),
    field("certify", "I certify that the information provided is true and "
                     "complete to the best of my knowledge", "checkbox",
          required=True, style="wrap", page=3),
]

PORTAL_PAGES = ["Your details", "Eligibility"]
PORTAL_FIELDS = [
    field("first_name", "First Name", required=True, page=1),
    field("last_name", "Last Name", required=True, page=1),
    field("email", "Email", "email", required=True, page=1),
    field("phone", "Phone", "tel", required=True, page=1),
    field("resume", "Resume", "file", required=True, page=1, accept=".pdf"),
    field("work_auth", "Are you legally authorized to work in the United States?",
          "select", required=True, page=2, options=[("", "Select...")] + YES_NO),
    field("sponsorship", "Will you require visa sponsorship?", "select",
          required=True, page=2, options=[("", "Select...")] + YES_NO),
    field("terms", "I have read and agree to the Candidate Privacy Notice",
          "checkbox", required=True, style="wrap", page=2),
]

# A posting open to U.S. citizens only. The form itself is ordinary; what
# marks it is the listing (LISTING_META), as on the curated job lists.
CITIZENS_FIELDS = [
    field("first_name", "First Name", required=True),
    field("last_name", "Last Name", required=True),
    field("email", "Email", "email", required=True),
    field("phone", "Phone", "tel", required=True),
    field("resume", "Resume/CV", "file", required=True, accept=".pdf"),
    field("work_auth", "Are you legally authorized to work in the United States?",
          "select", required=True, options=[("", "Select...")] + YES_NO),
    field("sponsorship", "Will you now or in the future require sponsorship?",
          "select", required=True, options=[("", "Select...")] + YES_NO),
]

# An Ashby-style posting: "Overview | Application" tabs, and the form only on
# the Application tab's own route. The overview has no Apply button at all.
ASHBY_FIELDS = [
    field("first_name", "First Name", required=True),
    field("last_name", "Last Name", required=True),
    field("email", "Email", "email", required=True),
    field("resume", "Resume/CV", "file", required=True, accept=".pdf"),
]

EVIL_FIELDS = [
    field("first_name", "First Name", required=True),
    field("last_name", "Last Name", required=True),
    field("email", "Email", "email", required=True),
]

# flavor -> (company, title, fields)
FLAVORS = {
    "gh": ("Acme Robotics", "Software Engineer Intern (Summer 2027)", GH_FIELDS),
    "gh-apply": ("Acme Robotics", "Software Engineer Intern (Summer 2027)", GH_FIELDS),
    "wizard": ("Wizardly", "Backend Engineering Intern", WIZARD_FIELDS),
    "multi": ("Multistep Inc", "ML Engineering Intern", MULTI_FIELDS),
    "portal": ("Portalcorp", "Software Engineering Co-op", PORTAL_FIELDS),
    "portal-signin": ("Portalcorp", "Software Engineering Co-op", PORTAL_FIELDS),
    "portal-verify": ("Globex", "Platform Engineering Intern", PORTAL_FIELDS),
    "portal-sms": ("Initech", "Data Engineering Intern", PORTAL_FIELDS),
    "evil": ("Evil Forms LLC", "Quick Apply Intern", EVIL_FIELDS),
    "ashby": ("Antares", "Software Engineering Intern", ASHBY_FIELDS),
    "citizens": ("Liberty Systems", "Software Engineering Intern (Summer 2027)",
                 CITIZENS_FIELDS),
}

# Single-page forms that POST to /<flavor>/<job>/submit.
SINGLE_PAGE = ("gh", "gh-apply", "citizens", "ashby")

# What a job board says about a flavor's posting beyond company and title —
# the metadata discovery filters on (see /__listings).
LISTING_META = {"citizens": {"sponsorship": "U.S. Citizenship is Required"}}

# Accounts are per employer, so a flavor names its tenant.
TENANTS = {"portal": "portalcorp", "portal-signin": "portalcorp",
           "portal-verify": "globex", "portal-sms": "initech"}

# Where each employer's portal lives. Real portals are one per employer
# host, and AJAP keys an account by host; on one loopback address every
# employer would share one. Browsers resolve every *.localhost name to the
# loopback address, so each other employer gets a host of its own.
TENANT_HOSTS = {"globex": "globex.localhost", "initech": "initech.localhost"}

# Portals that confirm a new account with a code: how it is sent.
CODE_BY = {"portal-verify": "email", "portal-sms": "sms"}


def schema(flavor: str) -> list:
    return FLAVORS[flavor][2]


def fields_on(flavor: str, page: int) -> list:
    return [f for f in schema(flavor) if f.get("page", 1) == page]


def page_count(flavor: str) -> int:
    return max(f.get("page", 1) for f in schema(flavor))


def option_text(spec: dict, value):
    """What the person saw for a submitted option value."""
    for opt_value, text in spec.get("options") or []:
        if str(opt_value) == str(value):
            return text
    return value


# --------------------------------------------------------------- rendering

esc = html.escape


def _star(spec: dict) -> str:
    return '<span class="asterisk">*</span>' if spec["required"] else ""


def _req_attrs(spec: dict) -> str:
    if not spec["required"]:
        return ""
    return {"attr": " required", "aria": ' aria-required="true"', "star": ""}[spec["req"]]


def _value_attr(values: dict, name: str) -> str:
    value = values.get(name)
    return f' value="{esc(str(value))}"' if isinstance(value, str) and value else ""


def render_field(spec: dict, values: dict = None, files: dict = None,
                 errors: dict = None) -> str:
    """One field wrapped in its container, pre-filled from `values`."""
    values, files, errors = values or {}, files or {}, errors or {}
    name, kind = spec["name"], spec["kind"]
    fid = f"f_{name}"
    error = errors.get(name)
    invalid = ' aria-invalid="true"' if error else ""
    common = f'id="{fid}" name="{name}"{_req_attrs(spec)}{invalid}'
    if spec.get("autocomplete"):
        common += f' autocomplete="{esc(spec["autocomplete"])}"'
    body = _control(spec, fid, common, values, files)
    err = (f'<div class="error" role="alert" id="err_{name}">{esc(error)}</div>'
           if error else f'<div class="error-slot" id="err_{name}"></div>')
    return (f'<div class="field" data-field="{name}" data-kind="{kind}">'
            f"{body}{err}</div>")


def _control(spec, fid, common, values, files) -> str:
    name, kind, label, style = spec["name"], spec["kind"], spec["label"], spec["style"]
    text_label = f'<label for="{fid}">{esc(label)}{_star(spec)}</label>'

    if kind in ("radio", "checkboxes"):
        chosen = values.get(name)
        chosen = chosen if isinstance(chosen, list) else [chosen] if chosen else []
        itype = "radio" if kind == "radio" else "checkbox"
        req = " required" if kind == "radio" and spec["required"] and spec["req"] == "attr" else ""
        opts = "".join(
            f'<label class="opt"><input type="{itype}" name="{name}" '
            f'value="{esc(v)}"{req}{" checked" if v in chosen else ""}> {esc(t)}</label>'
            for v, t in spec["options"])
        return (f'<fieldset id="{fid}"><legend>{esc(label)}{_star(spec)}</legend>'
                f"{opts}</fieldset>")

    if kind == "checkbox":
        checked = " checked" if values.get(name) else ""
        return (f'<label class="check"><input type="checkbox" {common} '
                f'value="yes"{checked}> {esc(label)}{_star(spec)}</label>')

    if kind == "file":
        have = files.get(name)
        note = (f'<div class="current-file">Current file: {esc(have["filename"])} '
                f'({have["size"]} bytes) — choose another to replace it</div>'
                if have else "")
        # A file already on record satisfies `required`, as on real sites.
        attrs = common if not have else common.replace(" required", "")
        accept = f' accept="{esc(spec["accept"])}"' if spec.get("accept") else ""
        return (f'{text_label}<input type="file" {attrs}{accept}'
                f'{" data-has-file=\"1\"" if have else ""}>{note}')

    if kind == "select":
        current = values.get(name) or ""
        opts = "".join(
            f'<option value="{esc(v)}"{" selected" if v == current and v else ""}>'
            f"{esc(t)}</option>" for v, t in spec["options"])
        return f"{text_label}<select {common}>{opts}</select>"

    if kind == "textarea":
        return (f'{text_label}<textarea {common} rows="4">'
                f'{esc(values.get(name) or "")}</textarea>')

    if kind == "typeahead":
        return (f'{text_label}<div class="typeahead">'
                f'<input type="text" {common} autocomplete="off" '
                f'aria-autocomplete="list" aria-controls="{fid}_list" '
                f'data-typeahead="{name}" '
                f"data-choices='{esc(json.dumps(spec['options']))}'"
                f'{_value_attr(values, name)}>'
                f'<ul class="suggestions" id="{fid}_list" role="listbox" hidden></ul>'
                f'<input type="hidden" name="{name}_confirmed" '
                f'value="{"1" if values.get(name + "_confirmed") else ""}"></div>')

    if kind == "combobox":
        current = values.get(name) or ""
        opts = "".join(f'<div class="select__option" role="option" '
                       f'id="{fid}_opt{i}" data-value="{esc(v)}">{esc(t)}</div>'
                       for i, (v, t) in enumerate(spec["options"]))
        return (f'<label id="{fid}_label" for="{fid}">{esc(label)}{_star(spec)}</label>'
                f'<div class="select__container" data-combobox="{name}">'
                f'<div class="select__control"><div class="select__value-container">'
                f'<div class="select__placeholder"{" hidden" if current else ""}>Select...</div>'
                f'<div class="select__single-value"{"" if current else " hidden"}>'
                f"{esc(current)}</div>"
                f'<input class="select__input" id="{fid}" role="combobox" '
                f'aria-autocomplete="list" aria-expanded="false" '
                f'aria-controls="{fid}_menu" autocomplete="off"{_req_attrs(spec)}>'
                f'</div><div class="select__indicator" aria-hidden="true">▾</div></div>'
                f'<div class="select__menu" id="{fid}_menu" role="listbox" hidden>{opts}</div>'
                f'<input type="hidden" name="{name}" value="{esc(current)}"></div>')

    if kind == "phone":
        country = values.get("phone_country") or "US"
        dial = next((d for c, _, d in DIAL_CODES if c == country), "+1")
        cname = next((n for c, n, _ in DIAL_CODES if c == country), "United States")
        items = "".join(f'<li role="option" data-country="{c}" data-dial="{d}">'
                        f"{esc(n)} {d}</li>" for c, n, d in DIAL_CODES)
        return (f"{text_label}<div class=\"iti\">"
                f'<div class="iti__country-container">'
                f'<div class="iti__selected-country" role="combobox" tabindex="0" '
                f'aria-label="Selected country" aria-expanded="false" '
                f'aria-controls="{fid}_countries" title="{esc(cname)}: {dial}">'
                f'<span class="iti__flag">{country}</span>'
                f'<span class="iti__selected-dial-code">{dial}</span></div>'
                f'<div class="iti__dropdown-content" hidden>'
                f'<input class="iti__search-input" type="search" '
                f'aria-label="Search for a country" placeholder="Search">'
                f'<ul id="{fid}_countries" role="listbox">{items}</ul></div></div>'
                f'<input type="tel" {common}{_value_attr(values, name)}>'
                f'<input type="hidden" name="phone_country" value="{esc(country)}">'
                f"</div>")

    # text-like
    itype = {"email": "email", "tel": "tel", "url": "url"}.get(kind, "text")
    value = _value_attr(values, name)
    if style == "wrap":
        return (f'<label class="wrap">{esc(label)}{_star(spec)} '
                f'<input type="{itype}" {common}{value}></label>')
    if style == "aria":
        return (f'<div class="label" id="{fid}_lbl">{esc(label)}{_star(spec)}</div>'
                f'<input type="{itype}" {common} aria-labelledby="{fid}_lbl"{value}>')
    if style == "placeholder":
        return (f'<input type="{itype}" {common} '
                f'placeholder="{esc(label)}{" *" if spec["required"] else ""}"{value}>')
    placeholder = f' placeholder="{esc(spec["placeholder"])}"' if spec["placeholder"] else ""
    return f'{text_label}<input type="{itype}" {common}{placeholder}{value}>'


def page(title: str, body: str, mock: dict = None, head: str = "") -> bytes:
    """A full HTML document with the shared stylesheet and widget script."""
    boot = (f"<script>window.MOCK = {json.dumps(mock or {})};</script>"
            if mock is not None else "")
    return (f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{esc(title)}</title>"
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<link rel="stylesheet" href="/static/mock.css">{head}</head>'
            f"<body><main>{body}</main>{boot}"
            f'<script src="/static/mock.js"></script></body></html>').encode()


def client_schema(fields: list) -> list:
    """What the page's own validation needs to know about each field."""
    return [{"name": f["name"], "label": f["label"], "kind": f["kind"],
             "required": f["required"], "page": f.get("page", 1)} for f in fields]


NOISE_IFRAME = ('<iframe class="captcha-badge" title="reCAPTCHA" '
                'src="/__noise/recaptcha/api2/anchor?size=invisible&k=mock" '
                'width="256" height="60"></iframe>')


def posting_html(company: str, title: str) -> str:
    return (f'<section class="posting"><p class="company">{esc(company)}</p>'
            f"<h1>{esc(title)}</h1>"
            "<p>Join a small team building the systems our customers rely on. "
            "You will ship production code in Python and TypeScript, work with "
            "PostgreSQL and message queues, and pair with senior engineers on "
            "design reviews.</p><h2>What we look for</h2><ul>"
            "<li>Pursuing a B.S. in Computer Science or a related field</li>"
            "<li>Experience with Python, Java or C++</li>"
            "<li>Curiosity about distributed systems and machine learning</li>"
            "</ul></section>")


def confirmation_html(company: str, ref: str) -> str:
    return (f"<section class=\"done\"><h1>Thank you for applying!</h1>"
            f"<p>Your application to {esc(company)} has been received. "
            f"We will be in touch.</p><p>Reference: <b>{esc(ref)}</b></p></section>")


# Workday-style and HARD flavors live in their own module (their widgets are
# rendered by hand, not by render_field); registered here like the rest.
from .workday import HARD_FIELDS, WORKDAY_FIELDS  # noqa: E402

FLAVORS["workday"] = ("Northwind Traders", "Software Development Engineer Intern",
                      WORKDAY_FIELDS)
FLAVORS["hard"] = ("Vectorline", "Robotics Software Intern", HARD_FIELDS)
