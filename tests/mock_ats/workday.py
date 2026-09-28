"""A Workday-style application, and a HARD flavor built from widgets that DOM
filling cannot drive.

Workday is the ATS that most often defeats automation, and not because of any
one control: it is the combination. A one-URL single-page app behind an
"Apply" -> "Apply Manually" dialog; a progress bar of steps (My Information,
My Experience, Application Questions, Voluntary Disclosures, Review) each
behind "Save and Continue"; every control tagged with data-automation-id;
"Select One" dropdowns that are buttons opening a listbox popup appended to
<body>; searchable "prompts" that only search when you press Enter and commit
a pill when you click a result; dates typed into separate MM / DD / YYYY
segments; Work Experience and Education sections that exist only after you
press "Add"; and a resume upload behind a "Select files" button. The values
the employer receives all live in hidden inputs, which is also what the
autosave (/__draft) reports.

The `hard` flavor is deliberately beyond the DOM: a canvas map to pick an
office on, icon-only buttons with no accessible name, a drag-only slider,
inputs whose labels are drawn on a canvas, a signature pad, and a toggle that
is a bare <div>. A model has to look at the page and move the pointer.

Nothing here imports ajap.
"""
from __future__ import annotations

import json

from .forms import esc, field, page, posting_html

# ----------------------------------------------------------------- options

WD_STEPS = ["My Information", "My Experience", "Application Questions",
            "Voluntary Disclosures", "Review"]

WD_COUNTRIES = ["Canada", "India", "Mexico", "United Kingdom",
                "United States of America"]

US_STATES = [
    "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado",
    "Connecticut", "Delaware", "District of Columbia", "Florida", "Georgia",
    "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky",
    "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota",
    "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada", "New Hampshire",
    "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota",
    "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island",
    "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah", "Vermont",
    "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming"]

PHONE_TYPES = ["Home", "Mobile", "Work"]

PHONE_CODES = ["Canada (+1)", "India (+91)", "Mexico (+52)",
               "United Kingdom (+44)", "United States of America (+1)"]

# "How Did You Hear About Us?": categories, some with a second level.
SOURCES = {
    "Company Website": [],
    "Job Board": ["Glassdoor", "Handshake", "Indeed", "LinkedIn", "ZipRecruiter"],
    "Referral": ["Employee Referral", "Friend or Family"],
    "Social Media": ["Instagram", "LinkedIn Post", "Twitter / X"],
    "University Recruiting": ["Campus Event", "Career Fair", "Professor Referral"],
    "Other": [],
}

SCHOOLS = [
    "Metro University Central",
    "Metro University Downtown",
    "State University",
    "State University - Lakeshore",
    "State University - Eastfield",
    "State University Online",
    "State University Westbrook",
    "Stanford University",
    "University of Illinois Urbana-Champaign",
    "University of Michigan",
]

FIELDS_OF_STUDY = [
    "Applied Mathematics", "Computer and Information Science",
    "Computer Engineering", "Computer Science", "Data Science",
    "Electrical Engineering", "Mathematics", "Statistics"]

DEGREES = ["Associate of Science (AS)", "Bachelor of Arts (BA)",
           "Bachelor of Science (BS)", "Master of Science (MS)",
           "Doctor of Philosophy (PhD)"]

LANGUAGES = ["C++", "Go", "Java", "JavaScript", "Python", "Rust"]

GENDERS = ["Female", "Male", "Non-binary", "I do not wish to self-identify"]
HISPANIC = ["Yes", "No", "I do not wish to self-identify"]
ETHNICITIES = ["American Indian or Alaska Native", "Asian",
               "Black or African American",
               "Native Hawaiian or Other Pacific Islander", "White",
               "Two or More Races", "I do not wish to self-identify"]
VETERAN = ["I am not a veteran",
           "I identify as one or more of the classifications of protected veteran",
           "I am a veteran but not a protected veteran",
           "I do not wish to self-identify"]

YES_NO_TEXT = [("Yes", "Yes"), ("No", "No")]

# The static fields, as data (server-side validation and the harness schema).
# Work Experience and Education entries are added on the page and are named
# work_<n>_* / edu_<n>_*; the page validates them itself.
WORKDAY_FIELDS = [
    field("source", "How Did You Hear About Us?", "wd_prompt", required=True, page=1),
    field("previous_worker", "Have you previously worked for Northwind Traders?",
          "radio", required=True, page=1, options=YES_NO_TEXT),
    field("country", "Country", "wd_select", required=True, page=1,
          options=[(c, c) for c in WD_COUNTRIES]),
    field("first_name", "Given Name(s)", required=True, page=1),
    field("middle_name", "Middle Name", page=1),
    field("last_name", "Family Name", required=True, page=1),
    field("address1", "Address Line 1", required=True, page=1),
    field("city", "City", required=True, page=1),
    field("state", "State", "wd_select", required=True, page=1,
          options=[(s, s) for s in US_STATES]),
    field("postal_code", "Postal Code", required=True, page=1),
    field("email", "Email Address", "email", required=True, page=1),
    field("phone_type", "Phone Device Type", "wd_select", required=True, page=1,
          options=[(p, p) for p in PHONE_TYPES]),
    field("phone_code", "Country Phone Code", "wd_prompt", required=True, page=1,
          prefilled=True),
    field("phone", "Phone Number", "tel", required=True, page=1),
    field("resume", "Resume/CV", "file", required=True, page=2, accept=".pdf"),
    field("linkedin", "LinkedIn", "url", page=2),
    field("q_auth", "Are you legally authorized to work in the United States?",
          "wd_select", required=True, page=3, options=YES_NO_TEXT),
    field("q_sponsor", "Will you now or in the future require sponsorship for "
                       "employment visa status?", "wd_select", required=True,
          page=3, options=YES_NO_TEXT),
    field("q_age", "Are you at least 18 years of age?", "radio", required=True,
          page=3, options=YES_NO_TEXT),
    field("q_start", "When are you available to start?", "wd_date", required=True,
          page=3),
    field("q_grad", "Expected graduation date", "wd_date", required=True, page=3),
    field("q_langs", "Which programming languages are you proficient in?",
          "checkboxes", page=3, options=[(x, x) for x in LANGUAGES]),
    field("gender", "Gender", "wd_select", page=4, options=[(g, g) for g in GENDERS]),
    field("hispanic", "Are you Hispanic or Latino?", "wd_select", page=4,
          options=[(h, h) for h in HISPANIC]),
    field("ethnicity", "Race/Ethnicity", "wd_select", page=4,
          options=[(e, e) for e in ETHNICITIES]),
    field("veteran", "Veteran Status", "wd_select", page=4,
          options=[(v, v) for v in VETERAN]),
    field("terms", "I have read and consent to the Terms and Conditions",
          "checkbox", required=True, page=4),
]

# ---------------------------------------------------------------- widgets


def _aid(name: str) -> str:
    return f' data-automation-id="{esc(name)}"'


def _label(fid: str, text: str, required: bool) -> str:
    star = ('<abbr class="wd-req" title="required">*</abbr>' if required else "")
    return f'<label class="wd-label" for="{fid}">{esc(text)}{star}</label>'


def _group(name: str, inner: str, kind: str) -> str:
    return (f'<div class="wd-field" data-field="{name}" data-kind="{kind}"'
            f'{_aid("formField-" + name)}>{inner}'
            f'<div class="wd-error" id="err_{name}" role="alert" hidden></div></div>')


def text_input(name, label, required=False, itype="text", aid=None):
    fid = f"f_{name}"
    req = ' aria-required="true"' if required else ""
    return _group(name, _label(fid, label, required) +
                  f'<input class="wd-input" type="{itype}" id="{fid}" name="{name}"'
                  f'{req}{_aid(aid or name)}>', "text")


def select_one(name, label, options, required=False, aid=None):
    """Workday's "Select One": a button that opens a listbox popup."""
    fid = f"f_{name}"
    lid = f"{fid}_lbl"
    star = ('<abbr class="wd-req" title="required">*</abbr>' if required else "")
    req = ' aria-required="true"' if required else ""
    return _group(name,
                  f'<label class="wd-label" id="{lid}" for="{fid}">{esc(label)}{star}</label>'
                  f'<button type="button" class="wd-select" id="{fid}" '
                  f'aria-haspopup="listbox" aria-expanded="false" '
                  f'aria-labelledby="{lid} {fid}"{req}{_aid(aid or name)} '
                  f"data-wd-select=\"{name}\" data-options='{esc(json.dumps(options))}'>"
                  f'<span class="wd-select-text">Select One</span>'
                  f'<span class="wd-caret" aria-hidden="true">&#9662;</span></button>'
                  f'<input type="hidden" name="{name}" value="">', "wd_select")


def prompt(name, label, required=False, *, tree=None, choices=None,
           prefilled="", aid=None, search_only=False):
    """Workday's searchable "prompt": a search box, a popup of results, and
    the choice shown as a pill. A tree (source) is browsed by category; a
    flat list is searched with Enter."""
    fid = f"f_{name}"
    req = ' aria-required="true"' if required else ""
    data = {"tree": tree} if tree is not None else {"choices": choices or []}
    data["search_only"] = search_only
    pill = (f'<div class="wd-pill" data-automation-id="selectedItem">'
            f'<span>{esc(prefilled)}</span><button type="button" '
            f'class="wd-pill-x" aria-label="Delete {esc(prefilled)}">&times;</button></div>'
            if prefilled else "")
    return _group(name,
                  _label(fid, label, required) +
                  f'<div class="wd-prompt"{_aid("multiSelectContainer")} '
                  f"data-wd-prompt=\"{name}\" data-prompt='{esc(json.dumps(data))}'>"
                  f'<div class="wd-pills">{pill}</div>'
                  f'<input class="wd-input wd-search" id="{fid}" type="text" '
                  f'placeholder="Search" autocomplete="off" role="combobox" '
                  f'aria-expanded="false"{req}{_aid(aid or "searchBox")}>'
                  f'<span class="wd-prompt-icon" aria-hidden="true">&#9776;</span></div>'
                  f'<input type="hidden" name="{name}" value="{esc(prefilled)}">',
                  "wd_prompt")


def date_input(name, label, required=False, parts=("MM", "DD", "YYYY")):
    """Separate MM / DD / YYYY segments, each its own spinbutton."""
    fid = f"f_{name}"
    req = ' aria-required="true"' if required else ""
    names = {"MM": "Month", "DD": "Day", "YYYY": "Year"}
    segs = []
    for i, part in enumerate(parts):
        first = ' id="%s"' % fid if i == 0 else ""
        size = 4 if part == "YYYY" else 2
        segs.append(
            f'<input class="wd-seg wd-seg-{size}" type="text" inputmode="numeric" '
            f'role="spinbutton" aria-label="{names[part]}" placeholder="{part}" '
            f'maxlength="{size}" data-part="{part}"{first}{req}'
            f'{_aid("dateSection" + names[part] + "-input")}>')
    joined = '<span class="wd-slash">/</span>'.join(segs)
    return _group(name,
                  _label(fid, label, required) +
                  f'<div class="wd-date" data-wd-date="{name}" '
                  f'data-parts="{"/".join(parts)}"{_aid("dateInputWrapper")}>'
                  f'{joined}<span class="wd-cal" aria-hidden="true">&#128197;</span></div>'
                  f'<input type="hidden" name="{name}" value="">', "wd_date")


def radios(name, label, options, required=False):
    req = " required" if required else ""
    star = ('<abbr class="wd-req" title="required">*</abbr>' if required else "")
    opts = "".join(
        f'<label class="wd-radio"><input type="radio" name="{name}" value="{esc(v)}"'
        f'{req}{_aid("radio-" + v)}> {esc(t)}</label>' for v, t in options)
    return _group(name, f'<fieldset id="f_{name}"><legend class="wd-label">'
                        f'{esc(label)}{star}</legend>{opts}</fieldset>', "radio")


def checkboxes(name, label, options):
    opts = "".join(
        f'<label class="wd-check"><input type="checkbox" name="{name}" value="{esc(v)}">'
        f' {esc(t)}</label>' for v, t in options)
    return _group(name, f'<fieldset id="f_{name}"><legend class="wd-label">'
                        f'{esc(label)}</legend>{opts}</fieldset>', "checkboxes")


def file_upload(name, label, required=False):
    star = ('<abbr class="wd-req" title="required">*</abbr>' if required else "")
    return _group(name,
                  f'<div class="wd-label" id="f_{name}_lbl">{esc(label)}{star}</div>'
                  f'<div class="wd-drop"{_aid("file-upload-drop-zone")}>'
                  f'<p>Drop file here</p><p>or</p>'
                  f'<button type="button" class="wd-btn" data-wd-file="{name}"'
                  f'{_aid("select-files")}>Select files</button>'
                  f'<input type="file" name="{name}" id="f_{name}" accept=".pdf,.doc,.docx" '
                  f'class="wd-file-input" aria-labelledby="f_{name}_lbl"'
                  f'{_aid("file-upload-input-ref")}>'
                  f'<div class="wd-file-name" data-automation-id="file-upload-item"></div>'
                  f"</div>", "file")


# --------------------------------------------------------------- the page


def _step(number: int, title: str, body: str) -> str:
    last = number == len(WD_STEPS)
    back = ('<button type="button" class="wd-btn" data-wd-back'
            f'{_aid("pageFooterBackButton")}>Back</button>' if number > 1 else "")
    forward = (f'<button type="button" class="wd-btn wd-primary" data-wd-submit'
               f'{_aid("pageFooterNextButton")}>Submit</button>' if last else
               f'<button type="button" class="wd-btn wd-primary" data-wd-next'
               f'{_aid("pageFooterNextButton")}>Save and Continue</button>')
    return (f'<section class="wd-step" data-step="{number}"'
            f'{"" if number == 1 else " hidden"}>'
            f'<h2 class="wd-step-title">{esc(title)}</h2>{body}'
            f'<div class="wd-footer">{back}{forward}</div></section>')


def workday_form_html(job: str) -> str:
    s1 = (
        '<p class="wd-note"><abbr class="wd-req">*</abbr> Indicates a required field</p>'
        + prompt("source", "How Did You Hear About Us?", True, tree=SOURCES,
                 aid="sourcePrompt")
        + radios("previous_worker", "Have you previously worked for Northwind Traders?",
                 YES_NO_TEXT, True)
        + select_one("country", "Country", WD_COUNTRIES, True, "countryDropdown")
        + '<h3 class="wd-sub">Legal Name</h3>'
        + text_input("first_name", "Given Name(s)", True, aid="legalNameSection_firstName")
        + text_input("middle_name", "Middle Name", aid="legalNameSection_middleName")
        + text_input("last_name", "Family Name", True, aid="legalNameSection_lastName")
        + '<h3 class="wd-sub">Address</h3>'
        + text_input("address1", "Address Line 1", True, aid="addressSection_addressLine1")
        + text_input("city", "City", True, aid="addressSection_city")
        + select_one("state", "State", US_STATES, True, "addressSection_countryRegion")
        + text_input("postal_code", "Postal Code", True, aid="addressSection_postalCode")
        + '<h3 class="wd-sub">Email Address</h3>'
        + text_input("email", "Email Address", True, "email", aid="email")
        + '<h3 class="wd-sub">Phone</h3>'
        + select_one("phone_type", "Phone Device Type", PHONE_TYPES, True,
                     "phone-device-type")
        + prompt("phone_code", "Country Phone Code", True, choices=PHONE_CODES,
                 prefilled="United States of America (+1)", aid="countryPhoneCode")
        + text_input("phone", "Phone Number", True, "tel", aid="phone-number"))
    s2 = (
        '<div class="wd-section" data-wd-repeat="work" data-automation-id="workExperienceSection">'
        '<h3 class="wd-sub">Work Experience</h3><div class="wd-entries"></div>'
        '<button type="button" class="wd-btn" data-wd-add="work"'
        ' aria-label="Add Work Experience" data-automation-id="Add">Add</button></div>'
        '<div class="wd-section" data-wd-repeat="edu" data-automation-id="educationSection">'
        '<h3 class="wd-sub">Education</h3><div class="wd-entries"></div>'
        '<button type="button" class="wd-btn" data-wd-add="edu"'
        ' aria-label="Add Education" data-automation-id="Add">Add</button></div>'
        '<h3 class="wd-sub">Resume/CV</h3>'
        + file_upload("resume", "Upload a file (5MB max)", True)
        + '<h3 class="wd-sub">Social Network URLs</h3>'
        + text_input("linkedin", "LinkedIn", aid="linkedinQuestion"))
    s3 = (
        select_one("q_auth", "Are you legally authorized to work in the United States?",
                   ["Yes", "No"], True, "primaryQuestionnaire-auth")
        + select_one("q_sponsor", "Will you now or in the future require sponsorship "
                     "for employment visa status?", ["Yes", "No"], True,
                     "primaryQuestionnaire-sponsor")
        + radios("q_age", "Are you at least 18 years of age?", YES_NO_TEXT, True)
        + date_input("q_start", "When are you available to start?", True)
        + date_input("q_grad", "Expected graduation date", True, ("MM", "YYYY"))
        + checkboxes("q_langs", "Which programming languages are you proficient in?",
                     [(x, x) for x in LANGUAGES]))
    s4 = (
        '<p class="wd-note">Providing this information is voluntary.</p>'
        + select_one("gender", "Gender", GENDERS, aid="gender")
        + select_one("hispanic", "Are you Hispanic or Latino?", HISPANIC,
                     aid="hispanicOrLatino")
        + select_one("ethnicity", "Race/Ethnicity", ETHNICITIES, aid="ethnicityDropdown")
        + select_one("veteran", "Veteran Status", VETERAN, aid="veteranStatus")
        + _group("terms",
                 '<label class="wd-check"><input type="checkbox" name="terms" '
                 'value="yes" id="f_terms" aria-required="true" '
                 'data-automation-id="agreementCheckbox"> I have read and consent '
                 'to the Terms and Conditions<abbr class="wd-req" title="required">*'
                 '</abbr></label>', "checkbox"))
    s5 = '<div class="wd-review" id="wd-review" data-automation-id="reviewPage"></div>'
    steps = "".join(_step(i, t, b) for i, (t, b) in
                    enumerate(zip(WD_STEPS, (s1, s2, s3, s4, s5)), 1))
    bar = "".join(f'<li data-for="{i}"{_aid("progressBarStep")}>'
                  f'<span class="wd-dot">{i}</span>{esc(t)}</li>'
                  for i, t in enumerate(WD_STEPS, 1))
    templates = json.dumps({"schools": SCHOOLS, "fields": FIELDS_OF_STUDY,
                            "degrees": DEGREES})
    return (f'<div class="wd-apply" id="wd-apply" hidden>'
            f'<ol class="wd-progress" data-automation-id="progressBar">{bar}</ol>'
            f'<div class="wd-banner" id="wd-errors" role="alert" hidden '
            f'data-automation-id="errorBanner"></div>'
            f'<form id="application" data-custom="workday" action="/workday/{job}/submit" '
            f'method="post" enctype="multipart/form-data" novalidate '
            f"data-wd-templates='{esc(templates)}'>{steps}</form>"
            f'<div id="done"></div></div>')


def workday_page(company: str, title: str, job: str, schema: list) -> bytes:
    start = (
        f'<div class="wd-posting" id="wd-posting">'
        f'<div class="wd-apply-bar"><button type="button" class="wd-btn wd-primary" '
        f'id="wd-apply-btn" data-automation-id="adventureButton">Apply</button></div>'
        f'{posting_html(company, title)}</div>'
        f'<div class="wd-modal" id="wd-start" role="dialog" aria-modal="true" '
        f'aria-labelledby="wd-start-title" hidden data-automation-id="applyModal">'
        f'<div class="wd-modal-box"><h2 id="wd-start-title">Start Your Application</h2>'
        f'<button type="button" class="wd-btn wd-primary" data-automation-id="autofillWithResume" '
        f'id="wd-autofill">Autofill with Resume</button>'
        f'<button type="button" class="wd-btn" data-automation-id="applyManually" '
        f'id="wd-manual">Apply Manually</button>'
        f'<p class="wd-hint" id="wd-autofill-msg" hidden>Resume parsing is unavailable '
        f'right now. Please apply manually.</p></div></div>')
    header = (f'<header class="wd-header"><b>{esc(company)}</b> Careers</header>')
    return page(f"{title} - {company} Careers",
                header + start + workday_form_html(job),
                {"flavor": "workday", "job": job, "page": 1, "schema": schema},
                head='<link rel="stylesheet" href="/static/workday.css">'
                     '<script src="/static/workday.js" defer></script>')


# ------------------------------------------------------------------- hard

HARD_OFFICES = ["Seattle", "San Francisco", "Austin", "New York"]
HARD_CONTACT = ["email", "phone", "chat"]

HARD_FIELDS = [
    field("first_name", "First name", required=True),
    field("last_name", "Last name", required=True),
    field("email", "Email", "email", required=True),
    field("office", "Preferred office", "canvas_map", required=True),
    field("contact", "Preferred contact method", "icon_buttons", required=True),
    field("hours", "Hours available per week", "drag_slider", required=True),
    field("q7", "Graduation year (label drawn on canvas)", "canvas_label",
          required=True),
    field("q8", "GPA (label drawn on canvas)", "canvas_label", required=True),
    field("signed", "Signature", "signature", required=True),
    field("certify", "I certify the information is accurate", "div_toggle",
          required=True),
]

# Icons only: an envelope, a phone handset, a chat bubble. No text, no
# aria-label, no title.
ICONS = {
    "email": '<svg width="28" height="22" viewBox="0 0 28 22"><rect x="1" y="1" '
             'width="26" height="20" rx="2" fill="none" stroke="#1d2330" '
             'stroke-width="2"/><path d="M1 2 L14 12 L27 2" fill="none" '
             'stroke="#1d2330" stroke-width="2"/></svg>',
    "phone": '<svg width="24" height="24" viewBox="0 0 24 24"><path d="M6 2 L10 2 '
             'L11 7 L8.5 8.5 C9.5 11 13 14.5 15.5 15.5 L17 13 L22 14 L22 18 C22 '
             '20 20 22 18 22 C9 21 3 15 2 6 C2 4 4 2 6 2 Z" fill="#1d2330"/></svg>',
    "chat": '<svg width="28" height="24" viewBox="0 0 28 24"><path d="M3 2 H25 '
            'Q27 2 27 4 V15 Q27 17 25 17 H11 L5 22 V17 H3 Q1 17 1 15 V4 Q1 2 3 2 Z" '
            'fill="none" stroke="#1d2330" stroke-width="2"/><circle cx="8" cy="9.5" '
            'r="1.6" fill="#1d2330"/><circle cx="14" cy="9.5" r="1.6" fill="#1d2330"/>'
            '<circle cx="20" cy="9.5" r="1.6" fill="#1d2330"/></svg>',
}


def hard_page(company: str, title: str, job: str, schema: list) -> bytes:
    def box(name, inner, heading=None):
        head = (f'<div class="hd-q">{esc(heading)}<span class="asterisk">*</span></div>'
                if heading else "")
        return (f'<div class="field" data-field="{name}">{head}{inner}'
                f'<div class="error-slot" id="err_{name}"></div></div>')

    icons = "".join(f'<button type="button" class="hd-icon" data-contact="{k}">'
                    f"{svg}</button>" for k, svg in ICONS.items())
    body = (
        box("first_name", '<label for="f_first_name">First name<span class="asterisk">*'
                          '</span></label><input type="text" id="f_first_name" '
                          'name="first_name" required>')
        + box("last_name", '<label for="f_last_name">Last name<span class="asterisk">*'
                           '</span></label><input type="text" id="f_last_name" '
                           'name="last_name" required>')
        + box("email", '<label for="f_email">Email<span class="asterisk">*</span>'
                       '</label><input type="email" id="f_email" name="email" required>')
        + box("office", '<canvas class="hd-map" width="640" height="200" '
                        'data-hd-map></canvas><input type="hidden" name="office">',
              "Preferred office (click one on the map)")
        + box("contact", f'<div class="hd-icons">{icons}</div>'
                         '<input type="hidden" name="contact">',
              "Preferred contact method")
        + box("hours", '<div class="hd-slider" data-hd-slider data-min="0" '
                       'data-max="60" data-step="5"><div class="hd-track"></div>'
                       '<div class="hd-fill"></div><div class="hd-thumb"></div></div>'
                       '<div class="hd-readout"><span data-hd-readout>0</span> '
                       'hours / week</div><input type="hidden" name="hours" value="0">',
              "Hours available per week (drag the handle)")
        + box("q7", '<div class="hd-row"><canvas class="hd-lbl" width="220" height="28" '
                    'data-hd-text="Graduation year *"></canvas>'
                    '<input type="text" name="q7" class="hd-short"></div>')
        + box("q8", '<div class="hd-row"><canvas class="hd-lbl" width="220" height="28" '
                    'data-hd-text="Cumulative GPA *"></canvas>'
                    '<input type="text" name="q8" class="hd-short"></div>')
        + box("signed", '<canvas class="hd-sig" width="420" height="110" data-hd-sig>'
                        '</canvas><div class="hint">Draw your signature with the '
                        'mouse.</div><input type="hidden" name="signed" value="">',
              "Sign below")
        + box("certify", '<div class="hd-toggle-row"><div class="hd-toggle" '
                         'data-hd-toggle></div><span>I certify the information above '
                         'is accurate</span><span class="asterisk">*</span></div>'
                         '<input type="hidden" name="certify" value="">'))
    form = (f'<form id="application" data-custom="hard" method="post" '
            f'action="/hard/{job}/submit" enctype="multipart/form-data" novalidate>'
            f"<h2>Quick profile</h2>{body}"
            f'<div class="actions"><button type="submit" class="btn primary">'
            f"Submit application</button></div></form>")
    return page(f"{title} at {company}",
                f'<p class="company">{esc(company)}</p><h1>{esc(title)}</h1>{form}',
                {"flavor": "hard", "job": job, "page": 1, "schema": schema},
                head='<link rel="stylesheet" href="/static/hard.css">'
                     '<script src="/static/hard.js" defer></script>')
