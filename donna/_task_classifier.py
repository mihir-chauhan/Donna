"""Approval classifier for Donna's task agents.

The user's rule: ask by text ONLY before
  * spending money (purchases, paid plans/upgrades, checkout or payment APIs,
    domain purchases, paid sign-ups, paid cloud resources), and
  * sending an email or a message to anyone other than the person
    (SMTP/sendmail, Mail.app send, Messages send, Slack/Discord/Teams/Telegram
    posts, Outlook/Gmail/Graph send, SMS APIs, calendar invites to others).

Everything else - installs, deploys, git push, public repos, drafts, file
edits, web browsing - runs without asking. So this module is deliberately
narrow: it returns None for anything that is not clearly spending or sending.

classify(tool_name, tool_input, cwd=None) -> Gate | None
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass

SPEND = "spend"
SEND = "send"


@dataclass(frozen=True)
class Gate:
    kind: str       # "spend" | "send"
    reason: str     # short machine-ish reason
    summary: str    # one line a human can approve from a phone


def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.I | re.S | re.M)


# ---------------------------------------------------------------- spending
# Commands / API calls that cost money. Kept specific so free-tier deploys,
# installs and `gh repo create` never trip it.
_SPEND_CMD = _rx(
    # domain registration
    r"\b(vercel|now)\s+domains?\s+(buy|purchase)\b",
    r"\bnetlify\s+domains?:?(create|buy|purchase)\b",
    r"\baws\s+route53domains\s+register-domain\b",
    r"\bgcloud\s+domains\s+registrations\s+register\b",
    r"\bdoctl\s+.*\bdomain\b.*\bbuy\b",
    r"api\.(namecheap|godaddy|porkbun|name|dynadot|gandi)\.(com|net|io)[^\s'\"]*"
    r"(register|purchase|domains/create|domain\.create|orders)",
    r"\bnamecheap\.domains\.create\b",
    # payment processors - creating charges / checkouts / subscriptions
    r"api\.stripe\.com/v1/(charges|payment_intents|checkout|subscriptions|invoices/[^/\s]+/pay|payouts|transfers)",
    r"\bstripe\s+(charges|payment_intents|checkout|subscriptions)\s+create\b",
    r"api(-m)?\.paypal\.com/v\d/(payments|checkout|billing)",
    r"\bcoinbase\b.*\b(buy|send)\b",
    # paid plans / upgrades via CLIs
    r"\b(vercel|netlify|heroku|railway|fly|flyctl|render|supabase)\b[^\n|;&]*\b(upgrade|billing|plan\s+(set|change|upgrade)|subscribe|pro\s+plan)\b",
    r"\bgh\s+api\b[^\n]*\b(sponsors|marketplace_purchases|copilot/billing)\b",
    r"\bheroku\s+(ps:(type|resize)|addons:create\s+\S+:(?!free|hobby-dev|mini\b)\S+)",
    # paid cloud resources
    r"\baws\s+ec2\s+(run-instances|purchase|allocate-hosts)\b",
    r"\baws\s+(lightsail\s+create-instances|rds\s+create-db-instance|redshift\s+create-cluster|sagemaker\s+create-(training-job|endpoint|notebook))\b",
    r"\bgcloud\s+compute\s+instances\s+create\b",
    r"\bgcloud\s+billing\b",
    r"\baz\s+vm\s+create\b",
    r"\bdoctl\s+compute\s+droplet\s+create\b",
    r"\b(hcloud|linode-cli|vultr-cli)\s+(server|linodes|instance)\s+create\b",
    r"\bflyctl?\s+(scale\s+(vm|count|memory)|machines?\s+(run|create))\b",
    # app stores / shopping CLIs
    r"\bmas\s+purchase\b",
    r"\b(amazon|instacart|doordash|ubereats|grubhub)\b[^\n]*\b(order|checkout|purchase|buy)\b",
)

# Code (scripts the agent runs) that spends.
_SPEND_CODE = _rx(
    r"stripe\.(Charge|PaymentIntent|checkout\.Session|Subscription|Invoice)\.(create|pay)",
    r"stripe\.(charges|paymentIntents|checkout\.sessions|subscriptions)\.create",
    r"paypalrestsdk\.Payment|orders\.capture|/v2/checkout/orders",
    r"api\.stripe\.com/v1/(charges|payment_intents|checkout|subscriptions)",
    r"route53domains.*register_domain|register-domain",
    r"(?=[\s\S]*stripe)[\s\S]*\b(charges|paymentIntents|payment_intents|PaymentIntent|checkout\.sessions|subscriptions)\.create\s*\(",
)

# Browser automation: clicking / submitting something that spends.
_SPEND_UI = _rx(
    r"\b(place\s+(your\s+)?order|buy\s+now|complete\s+(purchase|order|checkout)|confirm\s+(purchase|payment|order)|"
    r"pay\s+now|pay\s+\$|purchase|checkout|proceed\s+to\s+(checkout|payment)|subscribe\s+(now|for)|"
    r"start\s+(paid|pro)\s+plan|upgrade\s+(now|to\s+(pro|plus|premium|team|paid))|add\s+payment\s+method|"
    r"register\s+domain|buy\s+domain|add\s+to\s+cart|submit\s+payment|confirm\s+and\s+pay)\b",
)

# ---------------------------------------------------------------- sending
_SEND_CMD = _rx(
    # local mailers
    r"(^|[;&|(`])\s*(sudo\s+)?(/usr/s?bin/)?(sendmail|ssmtp|msmtp|swaks|mutt|neomutt)\b(?!\s+--?(help|version)\b)",
    r"(^|[;&|(`])\s*(mail|mailx)\s+(-[a-zA-Z]+\s+\S+\s+)*-s\b",
    r"(^|[;&|(`])\s*(mail|mailx)\s+[^\s|;&]+@[^\s|;&]+",
    # SaaS mail / chat / SMS APIs
    r"api\.sendgrid\.com/v3/mail/send",
    r"api\.mailgun\.net/v\d/[^\s'\"]+/messages",
    r"api\.postmarkapp\.com/email",
    r"api\.resend\.com/emails",
    r"api\.brevo\.com/v3/smtp/email|api\.sendinblue\.com",
    r"email\.[a-z0-9-]+\.amazonaws\.com|\baws\s+(ses|sesv2)\s+send",
    r"hooks\.slack\.com/(services|workflows)",
    r"slack\.com/api/(chat\.(postMessage|scheduleMessage|meMessage)|files\.upload)",
    r"discord(app)?\.com/api/(v\d+/)?(webhooks|channels/\d+/messages)",
    r"api\.telegram\.org/bot[^\s/]*/send",
    r"api\.twilio\.com/[^\s'\"]*/(Messages|Calls)",
    r"graph\.microsoft\.com/[^\s'\"]*/(sendMail|send\b|reply\b|replyAll\b|forward\b|chats/[^\s'\"]+/messages|channels/[^\s'\"]+/messages)",
    r"outlook\.office(365)?\.com/api/[^\s'\"]*/(sendmail|send)\b",
    r"gmail\.googleapis\.com/gmail/v1/users/[^\s/]+/(messages/send|drafts/send)",
    r"api\.(twitter|x)\.com/\d/tweets",
    r"\bgh\s+api\b[^\n]*\bnotifications\b[^\n]*-X\s*POST",
    r"\b(slack-cli|slackcat)\b",
    r"\btwilio\s+api:core:messages:create\b",
    r"\bsignal-cli\b[^\n]*\bsend\b",
)

_SEND_CODE = _rx(
    r"smtplib\.SMTP(_SSL)?\b[\s\S]*\.(send_message|sendmail)\s*\(",
    r"\.sendMail\s*\(",                                   # nodemailer
    r"sgMail\.send|SendGridAPIClient|mailgun.*messages\.create|resend\.emails\.send",
    r"WebClient\([^)]*\)[\s\S]*chat_postMessage|chat_postMessage\s*\(",
    r"discord\.(Webhook|SyncWebhook)|webhook\.send\s*\(|channel\.send\s*\(",
    r"twilio[\s\S]*messages\.create\s*\(",
    r"users\(\)\.messages\(\)\.send|users\(\)\.drafts\(\)\.send",
    r"/sendMail\b|/messages/[^\"']+/send\b",
)

# osascript: Mail.app / Messages.app / Outlook sending.
_OSA_MAIL_SEND = _rx(
    r'tell\s+application\s+"?(Mail|Microsoft Outlook)"?[\s\S]*\bsend\b',
)
_OSA_MESSAGES_SEND = _rx(
    r'tell\s+application\s+"?Messages"?[\s\S]*\bsend\b',
)

_SEND_UI = _rx(
    r"^\s*(send|send\s+now|send\s+email|send\s+message|reply\s+all|post\s+(message|comment|tweet)?|tweet|publish\s+post|share\s+post)\s*$",
    r"\b(send\s+(email|message|invite|invitation)s?|send\s+now)\b",
)

_BROWSER_TOOL = re.compile(
    r"(browser|playwright|puppeteer|chrome|computer|page|cdp)", re.I)
_CLICKY_KEYS = ("element", "text", "selector", "ref", "label", "name",
                "button", "target", "description", "action", "key")

_SCRIPT_RUN = re.compile(
    r"(?:^|[\s;&|(])(?:python3?|node|bun|deno\s+run|ruby|bash|sh|zsh|tsx|ts-node|npx\s+tsx)\s+"
    r"(?:-[\w-]+\s+)*([^\s;&|<>]+\.(?:py|js|mjs|cjs|ts|rb|sh))")
_INLINE_CODE = re.compile(
    r"(?:python3?|node)\s+(?:-c|-e)\s+(['\"])([\s\S]*?)\1")


def _first(s: str, n: int = 140) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _read_script(path: str, cwd: str | None) -> str:
    try:
        p = path if os.path.isabs(path) else os.path.join(cwd or os.getcwd(), path)
        if os.path.isfile(p) and os.path.getsize(p) < 400_000:
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read()
    except OSError:
        pass
    return ""


def _recipient(cmd: str) -> str:
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", cmd)
    if m:
        return m.group(0)
    m = re.search(r'(?:buddy|participant|to)\s+"([^"]+)"', cmd, re.I)
    return m.group(1) if m else ""


def _self_target(cmd: str, self_handles: tuple[str, ...]) -> bool:
    """True when every recipient we can see is one of the person's own handles."""
    if not self_handles:
        return False
    found = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+|\+?\d[\d\s().-]{7,}\d", cmd))
    if not found:
        return False
    norm = {re.sub(r"[\s().-]", "", h).lower() for h in self_handles}
    return all(re.sub(r"[\s().-]", "", f).lower() in norm for f in found)


def classify_command(cmd: str, cwd: str | None = None,
                     self_handles: tuple[str, ...] = ()) -> Gate | None:
    """Classify a shell command string."""
    if not cmd or not cmd.strip():
        return None
    text = cmd
    # Pull in scripts that the command runs so `python send.py` is caught.
    scripts = []
    for m in _SCRIPT_RUN.finditer(cmd):
        body = _read_script(m.group(1), cwd)
        if body:
            scripts.append((m.group(1), body))
    inline = " ".join(m.group(2) for m in _INLINE_CODE.finditer(cmd))

    if "osascript" in text or "tell application" in text:
        if _OSA_MESSAGES_SEND.search(text):
            if _self_target(text, self_handles):
                return None
            who = _recipient(text)
            return Gate(SEND, "messages-send",
                        f"Send an iMessage{' to ' + who if who else ''}: {_first(text)}")
        if _OSA_MAIL_SEND.search(text):
            who = _recipient(text)
            return Gate(SEND, "mail-send",
                        f"Send an email{' to ' + who if who else ''} via Mail/Outlook: {_first(text)}")

    m = _SEND_CMD.search(text)
    if m and not _self_target(text, self_handles):
        who = _recipient(text)
        return Gate(SEND, "send-api",
                    f"Send a message{' to ' + who if who else ''} ({m.group(0)[:40]}): {_first(text)}")
    m = _SPEND_CMD.search(text)
    if m:
        return Gate(SPEND, "spend-cmd", f"Spend money ({m.group(0)[:50]}): {_first(text)}")

    for code, label in [(inline, "inline code")] + [(b, n) for n, b in scripts]:
        if not code:
            continue
        if _SEND_CODE.search(code) and not _self_target(code, self_handles):
            who = _recipient(code)
            return Gate(SEND, "send-code",
                        f"Run {label} that sends email/messages{' to ' + who if who else ''}: {_first(text)}")
        if _SPEND_CODE.search(code):
            return Gate(SPEND, "spend-code", f"Run {label} that makes a payment: {_first(text)}")
    return None


def _flatten(d, depth=0) -> list[str]:
    out = []
    if depth > 4:
        return out
    if isinstance(d, dict):
        for v in d.values():
            out += _flatten(v, depth + 1)
    elif isinstance(d, (list, tuple)):
        for v in d:
            out += _flatten(v, depth + 1)
    elif isinstance(d, str):
        out.append(d)
    return out


# Donna's own capability tools that send / spend (mcp__donna__*).
_OWN_SEND_TOOLS = {"send_email", "send_draft", "reply_email", "send_message"}


def classify(tool_name: str, tool_input: dict | None, cwd: str | None = None,
             self_handles: tuple[str, ...] = ()) -> Gate | None:
    """Return a Gate if the tool call needs the person's OK, else None."""
    tool_input = tool_input or {}
    base = tool_name.split("__")[-1]

    if tool_name == "Bash" or base in ("Bash", "bash", "shell", "run_command", "exec"):
        return classify_command(str(tool_input.get("command", "")), cwd, self_handles)

    # Donna capability tools
    if base in _OWN_SEND_TOOLS:
        to = tool_input.get("to") or tool_input.get("recipients") or ""
        return Gate(SEND, "donna-send", f"Send email {tool_input.get('draft_id', '')} "
                    f"to {to}: {_first(str(tool_input.get('subject', '')))}".strip())
    if base in ("create_event", "calendar_create") and tool_input.get("attendees"):
        att = tool_input.get("attendees")
        return Gate(SEND, "calendar-invite",
                    f"Send calendar invites to {att} for '{_first(str(tool_input.get('title', '')), 60)}'")
    if base in ("delete_event", "update_event") and tool_input.get("notify_attendees"):
        verb = "cancellation" if base == "delete_event" else "update"
        return Gate(SEND, "calendar-invite",
                    f"Send a calendar {verb} to the attendees of '{_first(str(tool_input.get('title', '')), 60)}'")

    # Built-in file tools, search, fetch, subagents, skills: never gated.
    if tool_name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob",
                     "Grep", "WebSearch", "WebFetch", "Task", "Agent", "TodoWrite",
                     "Skill", "LS"):
        return None

    # Browser automation tools (MCP) - look at what is being clicked/typed.
    if _BROWSER_TOOL.search(tool_name):
        texts = []
        for k in _CLICKY_KEYS:
            v = tool_input.get(k)
            if isinstance(v, str):
                texts.append(v)
        blob = " ".join(texts)
        clicky = re.search(r"click|press|tap|submit|select", base, re.I) or \
            str(tool_input.get("action", "")).lower() in ("click", "left_click", "tap", "submit")
        if not clicky:
            blob = ""   # typing / navigating / reading never spends or sends by itself
        code =" ".join(str(tool_input.get(k, "")) for k in ("function", "code", "script", "expression"))
        if blob and _SPEND_UI.search(blob):
            return Gate(SPEND, "spend-ui", f"Click '{_first(blob, 60)}' in the browser (may spend money)")
        if blob and _SEND_UI.search(blob):
            return Gate(SEND, "send-ui", f"Click '{_first(blob, 60)}' in the browser (sends a message)")
        if code.strip():
            if _SEND_CODE.search(code):
                return Gate(SEND, "send-code", f"Browser script that sends: {_first(code)}")
            if _SPEND_CODE.search(code):
                return Gate(SPEND, "spend-code", f"Browser script that pays: {_first(code)}")
        return None

    # Generic MCP tools with obviously-sending names (slack_post_message, gmail_send…)
    lname = base.lower()
    if re.search(r"(^|_)(send|post)(_|$)", lname) and re.search(
            r"mail|message|slack|discord|sms|tweet|chat|teams|telegram|email", lname):
        return Gate(SEND, "mcp-send", f"{base}: {_first(' '.join(_flatten(tool_input)))}")
    if re.search(r"(^|_)(purchase|checkout|buy|pay|charge|subscribe|register_domain)", lname):
        return Gate(SPEND, "mcp-spend", f"{base}: {_first(' '.join(_flatten(tool_input)))}")
    return None
