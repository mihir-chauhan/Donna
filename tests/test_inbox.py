"""ajap/inbox.py: the code or link a job site just emailed, read over IMAP.

The IMAP server is a fake that serves canned messages; nothing here opens a
socket. What matters: only mail from the site (or naming it) that arrived
after the step started is read, the mailbox is opened read-only, the right
code / link comes out, and the password never shows up in an error or repr.
"""
import time
from email.message import EmailMessage
from email.utils import formatdate

from ajap import inbox
from ajap.config import AppConfig


def _mail(sender, subject, text="", html=None, age=0.0, now=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "sam@example.com"
    msg["Subject"] = subject
    msg["Date"] = formatdate((now or time.time()) - age)
    msg.set_content(text or "see the html part")
    if html:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


class FakeIMAP:
    def __init__(self, messages, fail_login=False):
        self.messages = list(messages)
        self.fail_login = fail_login
        self.selected = None
        self.logins = []

    def login(self, user, password):
        self.logins.append(user)
        if self.fail_login:
            raise RuntimeError(f"AUTHENTICATIONFAILED for {user} with {password}")

    def select(self, folder, readonly=False):
        self.selected = (folder, readonly)
        return "OK", [b"1"]

    def search(self, charset, criteria):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, num, what):
        assert "PEEK" in what, "reading must not mark mail as seen"
        return "OK", [(b"1 (BODY[] {1}", self.messages[int(num) - 1]), b")"]

    def logout(self):
        pass


def _box(messages, **kw):
    fake = FakeIMAP(messages, **kw)
    box = inbox.Inbox("imap.example.com", "sam@example.com", "app-pass-123",
                      wait_secs=0, poll_secs=0, imap=lambda: fake, sleep=lambda s: None)
    return box, fake


def test_a_code_from_the_site_is_found_and_the_box_is_opened_read_only():
    box, fake = _box([_mail("Oracle <no-reply@oracle.com>", "Your verification code",
                            "Hello,\nYour verification code is 482913\nIt expires soon.")])
    assert box.wait_for_code(time.time() - 60, hosts=("example.fa.us2.oraclecloud.com",)) == "482913"
    assert fake.selected == ("INBOX", True)


def test_mail_from_before_the_step_or_from_elsewhere_is_ignored():
    old = _mail("no-reply@oracle.com", "Your code", "Your verification code is 111111",
                age=3600)
    other = _mail("deals@shop.example", "Code inside", "Your code is 222222")
    box, _ = _box([old, other])
    assert box.wait_for_code(time.time() - 60, hosts=("example.fa.us2.oraclecloud.com",)) == ""


def test_the_newest_code_wins():
    first = _mail("no-reply@icims.com", "Code", "Your one-time code is 111111", age=50)
    second = _mail("no-reply@icims.com", "Code", "Your one-time code is 222222", age=5)
    box, _ = _box([first, second])
    assert box.wait_for_code(time.time() - 100, hosts=("careers-acme.icims.com",)) == "222222"


def test_a_message_naming_the_employer_counts_as_from_the_site():
    box, _ = _box([_mail("talent@mailer.somewhere.net", "BirchTech Careers: confirm",
                         "Use code: A1B2C3 to continue your BirchTech application")])
    assert box.wait_for_code(time.time() - 60, hosts=("birchtech.example",),
                             names=("BirchTech",)) == "A1B2C3"


def test_a_year_or_a_word_is_not_a_code():
    assert inbox.find_code("Your code", "Your code is below. Copyright 2026") == ""
    assert inbox.find_code("", "verification code: 2026") == ""
    assert inbox.find_code("Your security code is 73920155", "") == "73920155"


def test_a_failed_sign_in_never_shows_the_password():
    box, _ = _box([], fail_login=True)
    assert box.wait_for_code(time.time(), hosts=("x.com",)) == ""
    assert "app-pass-123" not in box.last_error and "•••" in box.last_error
    assert "app-pass-123" not in repr(box)
    assert "app-pass-123" not in box.check()


def test_from_config_is_off_until_set_up():
    assert inbox.from_config(AppConfig()) is None
    assert inbox.from_config(AppConfig(inbox_enabled=True)) is None      # no password
    cfg = AppConfig(inbox_enabled=True, account_email="sam@gmail.com",
                    smtp_password="app-pass")
    box = inbox.from_config(cfg)
    assert box is not None and box.host == "imap.gmail.com"
    assert box.user == "sam@gmail.com"
    cfg = AppConfig(inbox_enabled=True, imap_user="me@school.edu", imap_password="p",
                    imap_host="mail.school.edu")
    assert inbox.from_config(cfg).host == "mail.school.edu"


def test_the_employer_is_named_as_a_word_not_inside_another():
    box, _ = _box([_mail("alerts@mail.somewhere.net", "Your inbox digest",
                         "Your code is 111111 for your inbox")])
    assert box.wait_for_code(time.time() - 60, hosts=("box.example",),
                             names=("Box",)) == ""
    box, _ = _box([_mail("alerts@mail.somewhere.net", "Box careers",
                         "Your code is 222222")])
    assert box.wait_for_code(time.time() - 60, hosts=("box.example",),
                             names=("Box",)) == "222222"


def test_another_vendors_mail_is_not_this_sites():
    # An iCIMS code arriving while a Workday site waits for its own.
    box, _ = _box([_mail("no-reply@icims.com", "Your code", "Your verification code is 111111")])
    assert box.wait_for_code(time.time() - 60,
                             hosts=("acme.wd5.myworkdayjobs.com",)) == ""
    # Workday's own mail (from myworkday.com) for a myworkdayjobs.com site is.
    box, _ = _box([_mail("acme@myworkday.com", "Your code", "Your verification code is 222222")])
    assert box.wait_for_code(time.time() - 60,
                             hosts=("acme.wd5.myworkdayjobs.com",)) == "222222"


def test_a_look_alike_host_is_on_no_vendor():
    from ajap import ats
    wd = ("acme.wd5.myworkdayjobs.com",)
    for host in ("myworkdayjobs.com.evil.io", "acme.myworkday.com.attacker.net",
                 "evil-myworkdayjobs.com", "evil-myworkday.com",
                 "evil.io\\.acme.wd5.myworkdayjobs.com"):
        assert ats.vendor("https://" + host + "/verify") == "", host
        assert not inbox._same_vendor(host, wd), host
        assert not inbox._from_site("a@" + host, "Your code", "Your code is 123456",
                                    wd, ()), host
    assert inbox._from_site("acme@myworkday.com", "s", "b", wd, ())


def test_links_in_mail_are_nobodys_business_here():
    # Codes only: nothing in this module finds or returns a link.
    assert not hasattr(inbox, "find_link")
    assert not hasattr(inbox.Inbox, "wait_for_link")
