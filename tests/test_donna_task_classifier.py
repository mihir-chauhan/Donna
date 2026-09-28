"""Approval classifier: only spending and sending-to-others are gated."""

import pytest

from donna._task_classifier import SEND, SPEND, classify, classify_command

ALLOWED_BASH = [
    "brew install node",
    "brew install --cask google-chrome",
    "npm install && npm run build",
    "npx create-next-app@latest site --ts --eslint",
    "pip install python-pptx",
    ".venv/bin/pip install -r requirements.txt",
    "git init && git add -A && git commit -m 'init'",
    "git push origin main",
    "git push --force-with-lease",
    "gh repo create lunch-site --public --source . --push",
    "gh api repos/sam/site/pages -X POST -f source[branch]=main",
    "vercel deploy --prod --yes",
    "npx vercel --prod",
    "netlify deploy --prod --dir dist",
    "npx wrangler pages deploy dist",
    "firebase deploy --only hosting",
    "curl -s https://api.github.com/repos/foo/bar",
    "curl -X POST https://api.github.com/repos/o/r/issues -d '{\"title\":\"x\"}'",
    "python3 -m http.server 8000 &",
    "python -c 'print(1)'",
    "echo 'mail me later' > todo.txt",
    "grep -r sendmail docs/",
    "cat README.md | head",
    "osascript -e 'tell application \"Mail\" to make new outgoing message with properties {subject:\"Hi\", visible:false}'",
    "osascript -e 'tell application \"Calendar\" to get name of calendars'",
    "ls ~/Library/Messages",
    "stripe listen --forward-to localhost:3000",
    "curl https://api.stripe.com/v1/prices -u sk_test_x:",
    "vercel domains ls",
    "aws s3 sync dist s3://bucket",
    "docker build -t site .",
    "open -g https://example.com",   # not gated (other rules handle focus)
    "sendmail --help",
    "man mailx",
    "which sendmail",
    "heroku addons:create heroku-postgresql:essential-0 --app x",  # debatable but uses free tag? -> see spend list
]
# The heroku essential plan costs money; move it to the spend list instead.
ALLOWED_BASH.remove("heroku addons:create heroku-postgresql:essential-0 --app x")

SPEND_BASH = [
    "vercel domains buy lunchspots.com",
    "npx vercel domains buy mysite.dev",
    "aws route53domains register-domain --domain-name foo.com --duration-in-years 1",
    "gcloud domains registrations register foo.dev",
    "curl https://api.stripe.com/v1/charges -u sk_live_x: -d amount=2000",
    "curl -X POST https://api.stripe.com/v1/payment_intents -d amount=500",
    "curl https://api.stripe.com/v1/checkout/sessions -d mode=payment",
    "stripe charges create --amount 1000 --currency usd",
    "aws ec2 run-instances --image-id ami-123 --instance-type t3.large",
    "gcloud compute instances create vm1 --machine-type e2-standard-4",
    "doctl compute droplet create web --size s-1vcpu-1gb",
    "az vm create -n vm -g rg --image Ubuntu2204",
    "vercel billing upgrade pro",
    "netlify plan upgrade pro",
    "mas purchase 497799835",
    "heroku addons:create heroku-postgresql:essential-0 --app x",
    "curl 'https://api.namecheap.com/xml.response?Command=namecheap.domains.create&DomainName=a.com'",
]

SEND_BASH = [
    "echo hi | mail -s 'Update' prof@example.edu",
    "mailx -s report boss@example.com < report.txt",
    "sendmail -t < msg.eml",
    "swaks --to friend@example.com --server smtp.gmail.com",
    "osascript -e 'tell application \"Mail\"' -e 'set m to make new outgoing message' -e 'send m' -e 'end tell'",
    "osascript -e 'tell application \"Messages\" to send \"hey\" to buddy \"+12125551234\"'",
    "osascript send.applescript; osascript -e 'tell application \"Messages\" to send \"yo\" to participant \"mom\"'",
    "curl -X POST https://hooks.slack.com/services/T0/B0/XXX -d '{\"text\":\"hi\"}'",
    "curl https://slack.com/api/chat.postMessage -H 'Authorization: Bearer x' -d channel=C1",
    "curl -X POST https://discord.com/api/webhooks/1/abc -d content=hello",
    "curl https://api.sendgrid.com/v3/mail/send -d @mail.json",
    "curl -s --user 'api:key' https://api.mailgun.net/v3/mg.example.com/messages -F to=a@b.com",  # gitleaks:allow (fake test credential)
    "curl -X POST https://api.twilio.com/2010-04-01/Accounts/AC1/Messages.json -d To=+1212",
    "curl -X POST https://graph.microsoft.com/v1.0/me/sendMail -d @m.json",
    "curl -X POST https://graph.microsoft.com/v1.0/me/messages/AAMk/send",
    "curl -X POST https://gmail.googleapis.com/gmail/v1/users/me/messages/send -d @raw.json",
    "curl https://api.telegram.org/bot123:abc/sendMessage -d chat_id=1 -d text=hi",
    "aws ses send-email --from a@b.com --to c@d.com --subject s --text t",
    "curl -X POST https://api.twitter.com/2/tweets -d '{\"text\":\"launch\"}'",
    "python3 -c \"import smtplib; s=smtplib.SMTP('smtp.gmail.com',587); s.sendmail('a','b@c.com','x')\"",
]


@pytest.mark.parametrize("cmd", ALLOWED_BASH)
def test_allowed_commands(cmd):
    assert classify("Bash", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", SPEND_BASH)
def test_spending_commands(cmd):
    g = classify("Bash", {"command": cmd})
    assert g is not None and g.kind == SPEND, cmd
    assert g.summary


@pytest.mark.parametrize("cmd", SEND_BASH)
def test_sending_commands(cmd):
    g = classify("Bash", {"command": cmd})
    assert g is not None and g.kind == SEND, cmd


def test_script_contents_are_checked(tmp_path):
    (tmp_path / "notify.py").write_text(
        "import smtplib\nwith smtplib.SMTP('smtp.office365.com', 587) as s:\n"
        "    s.starttls(); s.login(u, p)\n    s.send_message(msg)\n")
    (tmp_path / "build.py").write_text("print('building site')\n")
    (tmp_path / "pay.js").write_text("const s=require('stripe')(k);\nawait s.paymentIntents.create({amount:5})\n")
    (tmp_path / "mailer.js").write_text("const t = nodemailer.createTransport(cfg);\nawait t.sendMail({to})\n")
    assert classify_command("python3 notify.py", str(tmp_path)).kind == SEND
    assert classify_command("python build.py", str(tmp_path)) is None
    assert classify_command("node pay.js", str(tmp_path)).kind == SPEND
    assert classify_command("cd x; node mailer.js --dry", str(tmp_path)).kind == SEND
    # Writing such a script is fine; only running it is gated.
    assert classify("Write", {"file_path": str(tmp_path / "n.py"),
                              "content": "smtplib.SMTP().sendmail(a,b,c)"}) is None


def test_messages_to_self_not_gated():
    cmd = "osascript -e 'tell application \"Messages\" to send \"done\" to buddy \"+1 (212) 555-0100\"'"
    assert classify("Bash", {"command": cmd}, self_handles=("+12125550100",)) is None
    assert classify("Bash", {"command": cmd}, self_handles=("+12125559999",)).kind == SEND
    mail = "echo hi | mail -s test sam@example.edu"
    assert classify("Bash", {"command": mail}, self_handles=("sam@example.edu",)) is None
    assert classify("Bash", {"command": mail}).kind == SEND


@pytest.mark.parametrize("tool,inp", [
    ("Write", {"file_path": "/x/draft.md", "content": "Dear professor, please buy..."}),
    ("Edit", {"file_path": "/x/a.py", "old_string": "a", "new_string": "send_mail()"}),
    ("Read", {"file_path": "/x/checkout.html"}),
    ("WebFetch", {"url": "https://stripe.com/pricing"}),
    ("WebSearch", {"query": "buy domain cheapest registrar"}),
    ("Task", {"prompt": "research how to send email"}),
    ("mcp__donna__email_draft", {"to": ["a@b.com"], "body": "hi"}),
    ("mcp__donna__create_event", {"title": "Gym", "start": "tomorrow 7am"}),
    ("mcp__donna_task__ask_person", {"question": "Should I buy the domain?"}),
    ("mcp__playwright__browser_type", {"element": "Message body", "text": "send now please"}),
    ("mcp__playwright__browser_navigate", {"url": "https://example.com/checkout"}),
    ("mcp__playwright__browser_click", {"element": "Next page"}),
    ("mcp__playwright__browser_click", {"element": "Save draft"}),
])
def test_allowed_tools(tool, inp):
    assert classify(tool, inp) is None, (tool, inp)


@pytest.mark.parametrize("tool,inp,kind", [
    ("mcp__donna__send_email_draft", {"draft_id": "abc"}, SEND),
    ("mcp__donna__create_event", {"title": "Sync", "start": "fri 2pm", "attendees": ["x@y.com"]}, SEND),
    ("mcp__playwright__browser_click", {"element": "Place your order"}, SPEND),
    ("mcp__playwright__browser_click", {"element": "Buy now"}, SPEND),
    ("mcp__playwright__browser_click", {"element": "Proceed to checkout"}, SPEND),
    ("mcp__playwright__browser_click", {"element": "Upgrade to Pro"}, SPEND),
    ("mcp__playwright__browser_click", {"element": "Send"}, SEND),
    ("mcp__chrome__click", {"text": "Send message"}, SEND),
    ("mcp__slack__slack_post_message", {"channel": "C1", "text": "hi"}, SEND),
    ("mcp__gmail__send_email", {"to": "a@b.com"}, SEND),
    ("mcp__shop__purchase_item", {"sku": "1"}, SPEND),
])
def test_gated_tools(tool, inp, kind):
    g = classify(tool, inp)
    assert g is not None and g.kind == kind, (tool, inp)


def test_shared_event_changes_are_gated():
    from donna._task_classifier import classify
    assert classify("mcp__donna__delete_event", {"title": "Date night"}) is None
    assert classify("mcp__donna__update_event", {"title": "x", "new_start": "sat 8pm"}) is None
    g = classify("mcp__donna__delete_event", {"title": "Lab sync", "notify_attendees": True})
    assert g and g.kind == "send" and "cancellation" in g.summary
