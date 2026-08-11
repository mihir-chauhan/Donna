"""Read the applicant's resume so the agent can answer from it.

The resume was already uploaded — but only as a file to attach. Nothing read
it, so the agent knew the applicant's name and school and nothing about their
actual experience, and had to defer or under-answer every question like "have
you completed any internships?" or "which of these fields apply to you?" that
the resume answers outright.

The extracted text goes into the cached part of the system prompt, so it costs
roughly one thousand tokens once per application and pennies thereafter.
"""
from __future__ import annotations


import logging
import os
import re

log = logging.getLogger("ajap.resume")

MAX_CHARS = 8000   # a two-page resume; anything longer is probably not a resume


def extract_text(path: str) -> str:
    """Plain text of a PDF (or text file) resume. '' when it can't be read."""
    if not path or not os.path.exists(path):
        return ""
    if path.lower().endswith((".txt", ".md")):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return _tidy(fh.read())
        except OSError as e:
            log.warning("could not read resume %s: %s", path, e)
            return ""
    try:
        from pypdf import PdfReader
    except ImportError:
        log.warning("pypdf not installed; resume text unavailable")
        return ""
    try:
        reader = PdfReader(path)
        pages = [page.extract_text() or "" for page in reader.pages[:4]]
        return _tidy("\n".join(pages))
    except Exception as e:                      # malformed/encrypted PDFs
        log.warning("could not parse resume %s: %s", path, e)
        return ""


def _tidy(text: str) -> str:
    """Collapse the whitespace PDF extraction leaves behind."""
    text = text.replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    return text[:MAX_CHARS].strip()


def resume_path(docs: list) -> str:
    """Path of the resume among the operator's uploaded documents."""
    for doc in docs or []:
        if (doc.get("kind") or "").lower() == "resume":
            return doc.get("path") or ""
    return ""


def render(docs: list) -> str:
    """The resume block for the system prompt, or a note that there isn't one."""
    text = extract_text(resume_path(docs))
    if not text:
        return "  (no readable resume — answer only from the profile above)"
    return text
