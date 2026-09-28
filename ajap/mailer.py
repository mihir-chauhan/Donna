"""Email a short recap of a filled application, linking to the review page.

The email is a pointer, not the review itself. It says which job, how many
answers want a look, and whether anything needs the user at the Mac (a CAPTCHA,
a login, a verification code) — then links to the review page, which is where
answers are read, edited and approved. Answers themselves are left out on
purpose: they include EEO responses and a home address, and an inbox is a far
less private place than a login-protected page on the user's own tailnet.

Two modes (cfg.email_mode):
  * "per_application" — send_recap() as each application is ready;
  * "when_waiting"    — send_digest(): one email grouping everything waiting on
                        the user, sent when AJAP has to stop and wait.
A job that needs the user at the Mac carries two links, "I'm at the Mac now"
and "Not now — come back later". Both open a confirm page behind the review
page's login; nothing changes until that page's button is pressed.

A sign-in step the site wants from the user — an emailed or texted code, an
authenticator code, a password, a security answer — is emailed on its own and
at once, whatever the mode (send_auth_request): codes expire in minutes. The
email says what is wanted and links to the form for it on the review page; it
never carries a code, a password or an answer.

Gmail over STARTTLS with an app password is the expected setup; any SMTP server
that speaks STARTTLS (or implicit TLS on 465) works the same way.

Everything here works from the `cfg` it is given and nothing else: with two
people on one Mac, callers pass that person's effective config (people.Person
.config), so each person's mail goes from their own account to their own
address, links to their own review pages, and — when more than one person is
set up — has their name in the subject ("[Sam] Review: ...").
"""
from __future__ import annotations


import html
import logging
import re
import smtplib
import ssl
import os
import time
from email.message import EmailMessage

from . import people, remoteauth, webreview

log = logging.getLogger("ajap.mailer")

TIMEOUT_SECS = 20
EXCERPT_WORDS = 70

_AUTH_HELP = ("the server rejected the login. For Gmail, use an App Password "
              "(Google Account > Security > 2-Step Verification > App "
              "passwords), not your account password.")


def _recipient(cfg) -> str:
    return (cfg.notify_email or cfg.smtp_user or "").strip()


def _one_line(text) -> str:
    """Header-safe: no CR/LF can reach a header and start a new one."""
    return re.sub(r"[\r\n]+", " ", str(text or "")).strip()


def _person_tag(cfg) -> str:
    """"[Name] " for a person's mail when several people share this Mac
    (they may well read one inbox); "" for a single person."""
    name = _one_line(getattr(cfg, "person_name", ""))
    if not name or not getattr(cfg, "person_id", "") \
            or not os.path.exists(people.registry_path()):
        return ""
    try:
        household = people.Household.load(shared=cfg)
    except (OSError, ValueError):
        return ""
    return f"[{name}] " if len(household.people) > 1 else ""


def _missing_settings(cfg) -> str:
    if not cfg.smtp_host:
        return "no SMTP server set"
    if not cfg.smtp_user or not cfg.smtp_password:
        return "SMTP user or app password not set"
    if not _recipient(cfg):
        return "no address to send to"
    return ""


def _send(cfg, message: EmailMessage) -> None:
    """Deliver one message. Raises smtplib/OS errors for the caller to report."""
    context = ssl.create_default_context()
    port = int(cfg.smtp_port or 587)
    if port == 465:
        server = smtplib.SMTP_SSL(cfg.smtp_host, port, timeout=TIMEOUT_SECS,
                                  context=context)
    else:
        server = smtplib.SMTP(cfg.smtp_host, port, timeout=TIMEOUT_SECS)
    try:
        if port != 465:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        server.login(cfg.smtp_user, cfg.smtp_password)
        server.send_message(message)
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            pass


def _message(cfg, subject: str, text: str, html_body: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = _one_line(_person_tag(cfg) + subject)
    message["From"] = _one_line(cfg.smtp_user)
    message["To"] = _one_line(_recipient(cfg))
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")
    return message


# ------------------------------------------------------------------ pieces

esc = html.escape
_BUTTON = ("display:inline-block;background:#2563eb;color:#fff;"
           "text-decoration:none;padding:14px 28px;border-radius:10px;"
           "font-weight:600;font-size:17px")
_SMALL_BUTTON = ("display:inline-block;border:1px solid #2563eb;color:#2563eb;"
                 "text-decoration:none;padding:8px 14px;border-radius:8px;"
                 "font-weight:600;margin:6px 8px 0 0")


def _html_page(heading: str, content: str) -> str:
    return f"""<!doctype html><html><body style="margin:0;padding:24px;
font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
font-size:15px;line-height:1.5;color:#111">
<div style="max-width:560px;margin:0 auto">
<p style="margin:0;color:#666;font-size:13px">AJAP - {esc(heading)}</p>
{content}
<p style="color:#888;font-size:12px">Answers are shown on the review page
(login required), not in this email.</p>
</div></body></html>"""


def _presence_links(cfg, token: str) -> list:
    """[(text, url)] for a job that needs the user at the Mac."""
    return [("I'm at the Mac now", webreview.presence_url(cfg, token, "at_mac")),
            ("Not now — come back later",
             webreview.presence_url(cfg, token, "later"))]


def should_send_per_application(cfg) -> bool:
    """Whether each application gets its own email (vs. one digest)."""
    return bool(cfg.email_enabled) and \
        (cfg.email_mode or "per_application") != "when_waiting"


# ------------------------------------------------------------------ recap

def build_recap(cfg, store, listing_id: str) -> tuple | None:
    """(subject, text, html) for one application, or None if there is none."""
    listing = store.get_listing(listing_id)
    app = store.application(listing_id)
    if not listing or not app:
        return None
    company = listing.get("company") or "Unknown company"
    title = listing.get("title") or "Application"
    location = listing.get("location") or ""
    url = listing.get("url") or ""
    link = webreview.review_url(cfg, app["review_token"])

    answers = app.get("answers") or []
    flagged = sum(1 for a in answers if a.get("flagged"))
    unanswered = sum(1 for a in answers
                     if a.get("required") and not str(a.get("value") or "").strip())
    blockers = webreview.blockers_for(store, listing, app)
    words = (app.get("cover_letter") or "").split()
    excerpt = " ".join(words[:EXCERPT_WORDS])
    if len(words) > EXCERPT_WORDS:
        excerpt += " ..."

    summary = [f"{len(answers)} answers filled, {flagged} flagged for review."]
    if unanswered:
        summary.append(f"{unanswered} required question(s) still empty.")
    try:
        from . import packet
        warm = packet.hold(cfg, store, listing)
        if warm.required and listing.get("status") == "awaiting_approval":
            summary.append(warm.line() + ".")
    except Exception:           # a line of context, never a failed recap
        pass
    presence = _presence_links(cfg, app["review_token"]) if blockers else []
    blocker_lines = []
    if blockers:
        blocker_lines = (["", "Needs you at the Mac:"]
                         + [f"  - {b['question']}" for b in blockers]
                         + [f"{text}: {href}" for text, href in presence])

    text = "\n".join(
        [f"{title} at {company}", location, url, ""] + summary + blocker_lines
        + (["", "Cover letter (start):", excerpt] if excerpt else [])
        + ["", f"Review & approve: {link}", "",
           "Answers are on the review page, not in this email."])

    blocker_html = ""
    if blockers:
        items = "".join(f"<li>{esc(b['question'])}</li>" for b in blockers)
        buttons = "".join(f'<a href="{esc(href, quote=True)}" '
                          f'style="{_SMALL_BUTTON}">{esc(label)}</a>'
                          for label, href in presence)
        blocker_html = (f'<p style="margin:16px 0 4px;color:#b45309"><b>Needs '
                        f'you at the Mac</b></p><ul style="margin:0">{items}'
                        f'</ul><p style="margin:4px 0 0">{buttons}</p>')
    excerpt_html = (f'<p style="margin:16px 0 4px"><b>Cover letter (start)</b></p>'
                    f'<p style="margin:0;color:#444">{esc(excerpt)}</p>'
                    if excerpt else "")
    posting_html = (f'<a href="{esc(url, quote=True)}" style="color:#2563eb">'
                    f'View posting</a>' if url.startswith(("http://", "https://"))
                    else "")
    html_body = _html_page("needs you at the Mac" if blockers
                           else "ready for review", f"""
<h1 style="margin:4px 0 2px;font-size:21px">{esc(title)}</h1>
<p style="margin:0 0 4px;font-size:16px">{esc(company)}</p>
<p style="margin:0 0 12px;color:#666">{esc(location)} {posting_html}</p>
<p style="margin:0">{"<br>".join(esc(line) for line in summary)}</p>
{blocker_html}
{excerpt_html}
<p style="margin:28px 0"><a href="{esc(link, quote=True)}" style="{_BUTTON}">
Review &amp; approve</a></p>""")
    prefix = "Needs you at the Mac" if blockers else "Review"
    return f"{prefix}: {title} at {company}", text, html_body


def send_recap(cfg, store, listing_id: str) -> bool:
    """Email the recap for one application. Never raises; True when sent."""
    try:
        missing = _missing_settings(cfg)
        if not should_send_per_application(cfg) or missing:
            log.info("recap email not sent: %s",
                     "email is off" if not cfg.email_enabled
                     else missing or "email mode is one digest when waiting")
            return False
        recap = build_recap(cfg, store, listing_id)
        if recap is None:
            log.warning("recap email not sent: no application for %s",
                        listing_id)
            return False
        _send(cfg, _message(cfg, *recap))
        store.save_application(listing_id, emailed_at=time.time())
        log.info("recap emailed for %s", listing_id)
        return True
    except smtplib.SMTPAuthenticationError:
        log.warning("recap email failed: %s", _AUTH_HELP)
    except Exception as e:     # SMTP, network, DB — a recap is never fatal
        log.warning("recap email failed: %s: %s", type(e).__name__, e)
    return False


# ------------------------------------------------------- sign-in steps

def build_auth_request(cfg, store, listing_id: str) -> tuple | None:
    """(subject, text, html) asking for the sign-in steps this application
    waits on, or None when it waits on none."""
    listing = store.get_listing(listing_id)
    if not listing:
        return None
    app = store.application(listing_id) or store.save_application(listing_id)
    steps = [i for i in store.review_items(listing_id, unresolved_only=True)
             if i.get("kind") in remoteauth.AUTH_KINDS
             and not i.get("auth_state")]
    if not steps:
        return None
    company = listing.get("company") or "Unknown company"
    title = listing.get("title") or "Application"
    token = app["review_token"]
    lines, blocks = [f"{title} at {company}", ""], []
    for item in steps:
        kind = item["kind"]
        link = webreview.auth_url(cfg, token, item["id"])
        asked = time.strftime("%H:%M", time.localtime(item.get("created_at")
                                                     or time.time()))
        error = item.get("auth_error") or ""
        what = remoteauth.TITLES.get(kind, "Sign-in step")
        help_ = remoteauth.HELP.get(kind, "")
        lines += [f"{what} (asked at {asked})", help_]
        if error:
            lines.append(f"The last try was rejected: {error}")
        if kind in remoteauth.REMOTE_KINDS:
            lines += [f"Enter it here: {link}", ""]
        else:
            lines += [f"{text}: {href}" for text, href in
                      _presence_links(cfg, token)] + [""]
        action = (f'<p style="margin:14px 0"><a href="{esc(link, quote=True)}" '
                  f'style="{_BUTTON}">Enter it on the review page</a></p>'
                  if kind in remoteauth.REMOTE_KINDS else
                  "<p>" + "".join(f'<a href="{esc(href, quote=True)}" '
                                  f'style="{_SMALL_BUTTON}">{esc(text)}</a>'
                                  for text, href in _presence_links(cfg, token))
                  + "</p>")
        rejected = (f'<p style="margin:6px 0;color:#b42318">The last try was '
                    f'rejected: {esc(error)}</p>' if error else "")
        blocks.append(f'<h2 style="font-size:17px;margin:18px 0 4px">'
                      f'{esc(what)}</h2><p style="margin:0;color:#666">Asked at '
                      f'{esc(asked)}. {esc(help_)}</p>{rejected}{action}')
    lines.append("Nothing you enter there is ever put in an email.")
    html_body = _html_page("sign-in step", f"""
<h1 style="margin:4px 0 2px;font-size:21px">{esc(title)}</h1>
<p style="margin:0 0 4px;font-size:16px">{esc(company)}</p>
{"".join(blocks)}""")
    return (remoteauth.subject(steps[0]["kind"], company), "\n".join(lines),
            html_body)


def send_auth_request(cfg, store, listing_id: str) -> bool:
    """Email the sign-in steps one application waits on, now. Sent whatever
    email_mode is (a code expires long before a digest goes out). Never
    raises; True when sent."""
    try:
        missing = _missing_settings(cfg)
        if not cfg.email_enabled or missing:
            log.info("sign-in email not sent: %s",
                     "email is off" if not cfg.email_enabled else missing)
            return False
        message = build_auth_request(cfg, store, listing_id)
        if message is None:
            return False
        _send(cfg, _message(cfg, *message))
        store.save_application(listing_id, emailed_at=time.time())
        log.info("sign-in step emailed for %s", listing_id)
        return True
    except smtplib.SMTPAuthenticationError:
        log.warning("sign-in email failed: %s", _AUTH_HELP)
    except Exception as e:     # SMTP, network, DB — never fatal
        log.warning("sign-in email failed: %s: %s", type(e).__name__, e)
    return False


# ------------------------------------------------------------------ digest

def build_digest(cfg, store) -> tuple | None:
    """(subject, text, html) listing everything waiting on the user, grouped
    as on the review page. None when nothing is waiting."""
    groups = webreview.grouped(store, cfg.recap_retention_days)
    waiting = sum(len(entries) for key, _t, entries in groups
                  if key in webreview.WAITING_GROUPS)
    if not waiting:
        return None
    lines, sections = [], []
    for key, title, entries in groups:
        if not entries:
            continue
        lines += ["", f"{title} ({len(entries)})"]
        rows = []
        for entry in entries:
            listing, app = entry["listing"], entry["application"]
            name = (f"{listing.get('company') or '?'} - "
                    f"{listing.get('title') or 'Application'}")
            link = webreview.review_url(cfg, app["review_token"])
            lines.append(f"  - {name} [{entry['badge']}]: {link}")
            extra = ""
            if key == "at_mac":
                links = _presence_links(cfg, app["review_token"])
                lines += [f"      {text}: {href}" for text, href in links]
                extra = "<br>" + "".join(
                    f'<a href="{esc(href, quote=True)}" '
                    f'style="{_SMALL_BUTTON}">{esc(text)}</a>'
                    for text, href in links)
            need = (f'<br><span style="color:#b45309">'
                    f'{esc(entry["blockers"][0].get("question") or "")}</span>'
                    if entry["blockers"] else "")
            rows.append(
                f'<li style="margin:0 0 10px"><a href="{esc(link, quote=True)}"'
                f' style="color:#2563eb;font-weight:600">{esc(name)}</a> '
                f'<span style="color:#666">({esc(entry["badge"])})</span>'
                f'{need}{extra}</li>')
        sections.append(f'<h2 style="font-size:17px;margin:20px 0 6px">'
                        f'{esc(title)} ({len(entries)})</h2>'
                        f'<ul style="margin:0;padding-left:18px">'
                        f'{"".join(rows)}</ul>')
    home = webreview.home_url(cfg)
    text = "\n".join([f"{waiting} application(s) waiting on you."] + lines
                     + ["", f"Open the review page: {home}"])
    html_body = _html_page("waiting on you", f"""
<h1 style="margin:4px 0 8px;font-size:21px">{waiting} waiting on you</h1>
{"".join(sections)}
<p style="margin:28px 0"><a href="{esc(home, quote=True)}" style="{_BUTTON}">
Open the review page</a></p>""")
    subject = (f"AJAP: {waiting} application{'s' if waiting != 1 else ''} "
               f"waiting on you")
    return subject, text, html_body


def send_digest(cfg, store) -> bool:
    """Email one digest of everything waiting on the user. Never raises;
    True when sent (False when email is off, unconfigured, or nothing waits)."""
    try:
        missing = _missing_settings(cfg)
        if not cfg.email_enabled or missing:
            log.info("digest email not sent: %s",
                     "email is off" if not cfg.email_enabled else missing)
            return False
        digest = build_digest(cfg, store)
        if digest is None:
            log.info("digest email not sent: nothing is waiting")
            return False
        _send(cfg, _message(cfg, *digest))
        now = time.time()
        for key, _title, entries in webreview.grouped(
                store, cfg.recap_retention_days):
            if key in webreview.WAITING_GROUPS:
                for entry in entries:
                    store.save_application(entry["application"]["listing_id"],
                                           emailed_at=now)
        log.info("digest emailed")
        return True
    except smtplib.SMTPAuthenticationError:
        log.warning("digest email failed: %s", _AUTH_HELP)
    except Exception as e:     # SMTP, network, DB — never fatal
        log.warning("digest email failed: %s: %s", type(e).__name__, e)
    return False


def send_test(cfg) -> tuple:
    """Send a test email with the current settings. Returns (ok, message)."""
    missing = _missing_settings(cfg)
    if missing:
        return False, f"Not sent: {missing}."
    link = webreview.home_url(cfg)
    text = ("AJAP can send you email. Review links will look like this:\n"
            f"{link}\n")
    html_body = (f"<p>AJAP can send you email. Review links will look like "
                 f"this:</p><p><a href=\"{html.escape(link, quote=True)}\">"
                 f"{html.escape(link)}</a></p>")
    try:
        _send(cfg, _message(cfg, "AJAP test email", text, html_body))
    except smtplib.SMTPAuthenticationError:
        return False, "Not sent: " + _AUTH_HELP
    except Exception as e:
        return False, f"Not sent: {type(e).__name__}: {e}"
    return True, f"Sent to {_recipient(cfg)}."
