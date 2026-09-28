"""Read-only Outlook-on-the-web fallback (headless, persistent profile).

Used only when Microsoft Graph isn't connected (e.g. the school blocks the
device-code sign-in). It opens the signed-in OWA profile headlessly and reads
the message list / calendar agenda from the page's accessibility labels.
Drafting and sending need Graph.
"""

from __future__ import annotations

import re

from ._cap_browser import NeedsLogin, SERVICES, has_profile, open_context


def _labels(page, selector, limit):
    return page.eval_on_selector_all(
        selector, "(els, n) => els.slice(0, n).map(e => e.getAttribute('aria-label') || e.innerText || '')", limit)


def clean_label(s: str) -> str:
    s = " ".join((s or "").split())
    s = re.sub(r"^(Has attachments|Flagged|Pinned)\s+", "", s)
    return s[:260]


def inbox(person_id: str, limit: int = 10, search: str = "") -> list[str]:
    if not has_profile(person_id, "outlook"):
        raise NeedsLogin("outlook", person_id)
    with open_context(person_id, "outlook") as ctx:
        page = ctx.new_page()
        page.goto(SERVICES["outlook"]["url"], wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector('[role="option"][aria-label], [role="listbox"]', timeout=30000)
        except Exception:
            pass
        if not SERVICES["outlook"]["ok"](page.url):
            raise NeedsLogin("outlook", person_id)
        if search:
            box = page.locator('input[aria-label*="Search"], #topSearchInput').first
            box.click()
            box.fill(search)
            box.press("Enter")
            page.wait_for_timeout(4000)
        return [clean_label(x) for x in _labels(page, '[role="option"][aria-label]', limit) if x.strip()]


def agenda(person_id: str, limit: int = 20) -> list[str]:
    if not has_profile(person_id, "outlook"):
        raise NeedsLogin("outlook", person_id)
    with open_context(person_id, "outlook") as ctx:
        page = ctx.new_page()
        page.goto("https://outlook.office.com/calendar/view/day", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        if "outlook.office" not in page.url or "login" in page.url:
            raise NeedsLogin("outlook", person_id)
        return [clean_label(x) for x in _labels(page, '[role="button"][aria-label*=":"]', limit)
                if re.search(r"\d{1,2}:\d\d", x or "")]
