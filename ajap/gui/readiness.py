"""The Home screen's readiness checklist, without any widgets.

Each check answers one "will pressing Start actually work?" question and names
the screen that fixes it. Quick checks read the config and database and run on
the Tk thread; slow ones (`claude auth status`, LaunchServices for the browser,
the Tailscale CLI) run on a worker and are merged in when they return.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    key: str
    label: str
    status: str          # ok | warn | fail | pending
    detail: str = ""
    fix: str = ""        # screen name that fixes it; "" = nothing to do


ORDER = ("profile", "resume", "context", "model", "extension", "browser", "email",
         "replies", "review", "tailscale")


def quick_checks(cfg, store, bridge=None, bridge_error: str = "") -> list:
    profile = store.profile_all()
    missing = [k for k in ("full_name", "email", "phone")
               if not (profile.get(k) or "").strip()]
    if not profile.get("full_name") and profile.get("first_name"):
        missing = [m for m in missing if m != "full_name"]
    out = [Check("profile", "Your profile", FAIL if missing else OK,
                 "missing " + ", ".join(m.replace("_", " ") for m in missing)
                 if missing else "%d fields filled in" % len(profile),
                 "profile")]

    resumes = [d for d in store.docs() if d.get("kind") == "resume"]
    present = [d for d in resumes if os.path.exists(d.get("path") or "")]
    out.append(Check(
        "resume", "Resume", OK if present else FAIL,
        present[0]["label"] if present else
        ("the file has moved" if resumes else "no resume uploaded"),
        "profile"))

    # Information only (saved writing Claude may reuse); never a failure.
    try:
        from .. import knowledge
        n_docs, n_words = knowledge.stats(store)
    except Exception:
        n_docs = n_words = 0
    out.append(Check("context", "Extra context", OK,
                     "%d doc%s, ~%s words" % (n_docs, "" if n_docs == 1
                                              else "s", format(n_words, ","))
                     if n_docs else "none (optional)", "profile"))

    if not getattr(cfg, "enable_autofill_bridge", True):
        out.append(Check("extension", "Browser extension link", FAIL,
                         "turned off in Settings", "settings"))
    elif bridge is None:
        out.append(Check("extension", "Browser extension link", FAIL,
                         bridge_error or "not started", "settings"))
    else:
        out.append(Check("extension", "Browser extension link", OK,
                         "listening on port %s" % getattr(bridge, "port", "?"),
                         "settings"))

    from .. import notify
    if notify.channel(cfg) == "imessage":
        # No Contacts lookup here (it can prompt); the doctor checks that.
        from .. import imessage
        to = imessage.contact_for(cfg) or getattr(cfg, "imessage_handle", "")
        out.append(Check("email", "Messages", OK if to else FAIL,
                         "to " + to if to else "no contact or number set",
                         "settings"))
    elif not getattr(cfg, "email_enabled", False):
        out.append(Check("email", "Email recaps", WARN,
                         "off — review happens in this app only", "settings"))
    elif not (cfg.smtp_user and cfg.smtp_password):
        out.append(Check("email", "Email recaps", FAIL,
                         "Gmail address or app password missing", "settings"))
    else:
        out.append(Check("email", "Email recaps", OK,
                         "to " + (cfg.notify_email or cfg.smtp_user),
                         "settings"))

    if not getattr(cfg, "review_enabled", False):
        out.append(Check("review", "Review web page", WARN, "turned off",
                         "settings"))
    elif not getattr(cfg, "review_password_hash", ""):
        out.append(Check("review", "Review web page", FAIL,
                         "set a password to turn it on", "settings"))
    else:
        out.append(Check("review", "Review web page", OK, "password set",
                         "settings"))
    return out


def tailscale_ip() -> str:
    """This Mac's Tailscale address, or '' when Tailscale is not up."""
    try:
        from .. import tailscale
        return tailscale.ipv4() or ""
    except Exception:           # best effort: never break the checklist
        return ""


def slow_checks(cfg) -> list:
    """Checks that touch the network or other processes. Run off the Tk thread."""
    from .. import browser, claudecode, config

    out = []
    answers_on = getattr(cfg, "use_local_ai", False)
    letters = config.normalize_cover_letter_engine(
        getattr(cfg, "cover_letter_engine", ""))
    if answers_on or letters == "claude_code":
        # Claude Code is the only writer: without it there are no AI answers
        # and no cover letters, so a missing or logged-out CLI is a failure.
        if not claudecode.available():
            out.append(Check("model", "AI text (Claude)", FAIL,
                             "`claude` is not installed — install Claude "
                             "Code, then `claude auth login`", "settings"))
        elif not claudecode.logged_in():
            out.append(Check("model", "AI text (Claude)", FAIL,
                             "not logged in — run `claude auth login`",
                             "settings"))
        else:
            out.append(Check("model", "AI text (Claude)", OK,
                             "claude -p ready", "settings"))
    else:
        out.append(Check("model", "AI text (Claude)", WARN, "not used",
                         "settings"))

    app = getattr(cfg, "browser_app", "Google Chrome")
    installed = browser.app_exists(app)
    out.append(Check("browser", "Browser", OK if installed else FAIL,
                     app if installed else "%s is not installed" % app,
                     "settings"))

    replies = replies_check(cfg)
    if replies is not None:
        out.append(replies)

    ip = tailscale_ip()
    out.append(Check("tailscale", "Tailscale",
                     OK if ip else WARN,
                     "reachable from your phone at " + ip if ip else
                     "not connected — the review page works on this Mac "
                     "only", "settings"))
    return out


def replies_check(cfg):
    """Can AJAP read your Messages replies? (Full Disk Access.) None when
    Messages is not the channel. Opens Messages' database read-only and
    reads no message."""
    from .. import notify
    if notify.channel(cfg) != "imessage":
        return None
    if not getattr(cfg, "imessage_replies", True):
        return Check("replies", "Message replies", WARN,
                     "off — answer questions on the review page", "settings")
    try:
        from .. import chatdb
        status, detail = chatdb.cached_access()
    except Exception as e:        # never break the checklist
        return Check("replies", "Message replies", WARN, str(e)[:120],
                     "settings")
    if status == chatdb.OK:
        return Check("replies", "Message replies", OK,
                     "reply in Messages to answer, send codes, approve",
                     "settings")
    if status == chatdb.DENIED:
        return Check("replies", "Message replies", WARN,
                     "can't read your replies — " + chatdb.fda_help(),
                     "settings")
    return Check("replies", "Message replies", WARN, detail, "settings")


def merge(*groups) -> list:
    """All checks, in ORDER; later groups replace earlier ones by key."""
    by_key = {}
    for group in groups:
        for check in group:
            by_key[check.key] = check
    return [by_key[k] for k in ORDER if k in by_key]


def summary(checks) -> tuple:
    """(one line, label kind) for a person's checklist, for Home's cards."""
    failing = [c.label for c in checks if c.status == FAIL]
    if failing:
        return "✕ %d to fix: %s" % (len(failing), ", ".join(failing)), "Bad"
    if any(c.status == "pending" for c in checks):
        return "… Checking", "Muted"
    return "✓ Ready", "Good"
