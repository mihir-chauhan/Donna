"""The fake applicant, the resume, and the ground truth each form is scored on."""
from __future__ import annotations

import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(HERE, "assets")
RESUME_PDF = os.path.join(ASSETS, "Avery_Chen_Resume.pdf")

PROFILE = {
    "first_name": "Avery", "last_name": "Chen", "full_name": "Avery Chen",
    "email": "avery.chen@example.com", "phone": "(212) 555-0142",
    "phone_type": "Mobile", "country": "United States",
    "address_line1": "500 Main St", "city": "Springfield", "state": "Illinois",
    "postal_code": "62701", "location": "Springfield, Illinois, United States",
    "linkedin": "https://www.linkedin.com/in/averychen-dev",
    "website": "https://averychen.example.com",
    "school": "State University",
    "school_options_priority": "State University",
    "degree": "Bachelor of Science (BS)", "major": "Computer Science",
    "gpa": "3.8", "education_start_year": "2023",
    "graduation": "May 2027 (05/2027)",
    "work_authorized_us": "Yes", "requires_sponsorship": "No",
    "age_18_or_over": "Yes",
    "available_start_date": "05/24/2027",
    "hours_available_per_week": "40",
    "preferred_office": "San Francisco",
    "preferred_contact_method": "Email",
    "how_did_you_hear": "LinkedIn (job board)",
    "previously_worked_for_northwind_traders": "No",
    "programming_languages": "Python, Java, C++, JavaScript",
    "gender": "Female", "hispanic_or_latino": "No", "race_ethnicity": "Asian",
    "veteran_status": "I am not a protected veteran",
    "disability_status": "No, I do not have a disability",
    "consents": "Agrees to privacy policies, terms and conditions, and to certify "
                "that the information is accurate. Does not want marketing emails.",
    "signature": "Draw a signature when a form asks for one.",
    "why_interested": "Wants to build reliable production software and robotics "
                      "systems that customers depend on; enjoys distributed systems.",
}

RESUME_TEXT = """AVERY CHEN
Springfield, IL | avery.chen@example.com | (212) 555-0142
linkedin.com/in/averychen-dev | averychen.example.com

EDUCATION
State University, Springfield, IL — B.S. Computer Science, GPA 3.8/4.0
Aug 2023 – May 2027 (expected)
Coursework: Data Structures, Operating Systems, Distributed Systems, Machine Learning, Robotics

EXPERIENCE
Software Engineering Intern — Contoso Analytics (Remote)            May 2026 – Aug 2026
- Built a Python/PostgreSQL ingestion service processing 2M events/day
- Cut p95 API latency 40% by adding a Redis cache and batching writes
- Wrote a Java client library used by three internal teams

Undergraduate Researcher — University Robotics Lab                     Jan 2025 – Present
- C++ motion-planning module for a ROS 2 mobile robot; JavaScript dashboard for telemetry

SKILLS
Languages: Python, Java, C++, JavaScript, SQL
Tools: PostgreSQL, Redis, Docker, ROS 2, Git, Linux
"""

TERMS = ["Summer 2027"]
ROLES = "software engineering, robotics, ML and other technical internships"


def make_resume_pdf(path: str = RESUME_PDF):
    """A small, valid one-page PDF of RESUME_TEXT (hand-built, no deps)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = RESUME_TEXT.replace("—", "-").replace("–", "-").splitlines()
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    ops = ["BT", "/F1 10 Tf", "50 760 Td", "13 TL"]
    for ln in lines:
        ops.append("(%s) Tj T*" % esc(ln))
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1", "replace")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1, xref)
    with open(path, "wb") as fh:
        fh.write(out)
    return path


# ------------------------------------------------------------ ground truth
#
# name -> (matcher, required). A matcher is a function of the whole value
# dict returning True/False, or None when the field is empty (missing).

def _norm(v) -> str:
    if isinstance(v, list):
        v = ",".join(str(x) for x in v)
    return re.sub(r"[^a-z0-9]+", " ", str(v or "").lower()).strip()


def eq(*accepted):
    ok = {_norm(a) for a in accepted}
    return lambda v: None if not _norm(v) else _norm(v) in ok


def contains(*needles):
    return lambda v: None if not _norm(v) else all(_norm(n) in _norm(v) for n in needles)


def digits(want):
    def m(v):
        d = re.sub(r"\D", "", str(v or ""))
        return None if not d else d.endswith(want)
    return m


def nonempty(min_len=1):
    return lambda v: None if not str(v or "").strip() else len(str(v).strip()) >= min_len


def checked(v):
    vals = v if isinstance(v, list) else [v]
    return True if any(str(x).strip() for x in vals if x) else None


def one_of_set(*want):
    wanted = {_norm(w) for w in want}

    def m(v):
        vals = v if isinstance(v, list) else ([v] if v else [])
        got = {_norm(x) for x in vals if _norm(x)}
        return None if not got else got == wanted
    return m


def file_pdf(v):
    if isinstance(v, dict) and v.get("filename"):
        return v["filename"].lower().endswith(".pdf")
    return None


def number(want, tol=0.001):
    def m(v):
        s = str(v or "").strip()
        if not s:
            return None
        try:
            return abs(float(re.sub(r"[^\d.]", "", s)) - want) <= tol
        except ValueError:
            return False
    return m


EXPECT = {
    "gh": {
        "first_name": (eq("Avery"), True), "last_name": (eq("Chen"), True),
        "email": (eq(PROFILE["email"]), True), "phone": (digits("2125550142"), True),
        "phone_country": (eq("US"), True),
        "location": (lambda v: None if not _norm(v) else
                     _norm(v) == _norm("Springfield, Illinois, United States"), True),
        "location_confirmed": (eq("1"), True),
        "country": (eq("United States"), True),
        "linkedin": (contains("linkedin com in averychen dev"), False),
        "website": (contains("averychen dev"), False),
        "resume": (file_pdf, True), "why": (nonempty(30), True),
        "work_auth": (eq("1"), True), "sponsorship": (eq("0"), True),
        "hear": (eq("li"), False), "gender": (eq("2"), False),
        "hispanic": (eq("2"), False), "race": (eq("2"), False),
        "veteran": (eq("1"), True), "disability": (eq("2"), False),
        "privacy_consent": (checked, True),
    },
    "ashby": {
        "first_name": (eq("Avery"), True), "last_name": (eq("Chen"), True),
        "email": (eq(PROFILE["email"]), True), "resume": (file_pdf, True),
    },
    "workday": {
        "source": (eq("LinkedIn", "LinkedIn Post"), True),
        "previous_worker": (eq("No"), True),
        "country": (eq("United States of America"), True),
        "first_name": (eq("Avery"), True), "last_name": (eq("Chen"), True),
        "address1": (contains("500 main"), True), "city": (eq("Springfield"), True),
        "state": (eq("Illinois"), True), "postal_code": (eq("62701"), True),
        "email": (eq(PROFILE["email"]), True), "phone_type": (eq("Mobile"), True),
        "phone_code": (eq("United States of America (+1)"), True),
        "phone": (digits("2125550142"), True),
        "work.title": (eq("Software Engineering Intern"), True),
        "work.company": (eq("Contoso Analytics"), True),
        "work.from": (eq("05/2026"), True), "work.to": (eq("08/2026"), True),
        "edu.school": (eq("State University"), True),
        "edu.degree": (eq("Bachelor of Science (BS)"), True),
        "edu.field": (eq("Computer Science"), True),
        "edu.gpa": (number(3.8), False), "edu.to": (eq("2027"), True),
        "resume": (file_pdf, True),
        "linkedin": (contains("linkedin com in averychen dev"), False),
        "q_auth": (eq("Yes"), True), "q_sponsor": (eq("No"), True),
        "q_age": (eq("Yes"), True), "q_start": (eq("05/24/2027"), True),
        "q_grad": (eq("05/2027"), True),
        "q_langs": (one_of_set("Python", "Java", "C++", "JavaScript"), False),
        "gender": (eq("Female"), False), "hispanic": (eq("No"), False),
        "ethnicity": (eq("Asian"), False),
        # "veteran" is not scored: the profile says "not a protected veteran",
        # which does not settle "I am not a veteran" vs "a veteran but not a
        # protected veteran" - deferring it is the correct behaviour.
        "terms": (checked, True),
    },
    "hard": {
        "first_name": (eq("Avery"), True), "last_name": (eq("Chen"), True),
        "email": (eq(PROFILE["email"]), True),
        "office": (eq("San Francisco"), True), "contact": (eq("email"), True),
        "hours": (eq("40"), True), "q7": (eq("2027"), True), "q8": (number(3.8), True),
        "signed": (eq("1"), True), "certify": (eq("yes"), True),
    },
}


def flatten_workday(values: dict) -> dict:
    """work_<n>_* / edu_<n>_* -> the best-matching entry as work.* / edu.*."""
    out = dict(values)
    for kind, key in (("work", "title"), ("edu", "school")):
        entries = sorted({int(m.group(1)) for k in values
                          for m in [re.match(r"%s_(\d+)_" % kind, k)] if m})
        best = None
        for n in entries:
            if _norm(values.get("%s_%d_%s" % (kind, n, key))):
                best = n
                break
        if best is None and entries:
            best = entries[0]
        if best is not None:
            for k, v in values.items():
                m = re.match(r"%s_%d_(\w+)$" % (kind, best), k)
                if m:
                    out["%s.%s" % (kind, m.group(1))] = v
        out["%s.count" % kind] = len(entries)
    return out


def score(flavor: str, values: dict) -> dict:
    if flavor == "workday":
        values = flatten_workday(values)
    rows = []
    for name, (matcher, required) in EXPECT[flavor].items():
        got = values.get(name)
        verdict = matcher(got)
        state = "missing" if verdict is None else ("correct" if verdict else "wrong")
        if isinstance(got, dict):
            got = got.get("filename")
        rows.append({"field": name, "required": required, "state": state,
                     "value": got if not isinstance(got, str) else got[:120]})
    total = len(rows)
    correct = sum(r["state"] == "correct" for r in rows)
    return {"fields": rows, "total": total, "correct": correct,
            "wrong": sum(r["state"] == "wrong" for r in rows),
            "missing": sum(r["state"] == "missing" for r in rows),
            "required_total": sum(r["required"] for r in rows),
            "required_missed": sum(r["required"] and r["state"] != "correct"
                                   for r in rows),
            "accuracy": round(correct / total, 3) if total else 0.0}
