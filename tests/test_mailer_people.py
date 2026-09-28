"""Email with two people on one Mac: each person's mail uses their own
account, goes to their own address, links to their own pages and says whose
it is."""
import pytest

from ajap import mailer, people, webreview
from ajap.config import AppConfig

from .test_mailer import FakeSMTP, body_of, fake_smtp  # noqa: F401
from .test_webreview_people import home, seed  # noqa: F401


@pytest.fixture
def household(home):  # noqa: F811
    AppConfig(email_enabled=True, smtp_user="sam@gmail.com",
              smtp_password="sam-app-pw", notify_email="sam@x.com",
              email_mode="per_application").save()
    hh = people.Household.load()
    hh.add("Alex Kim")
    hh.update("me", name="Sam")
    hh.update("alex-kim", email_enabled=True, smtp_user="alex@gmail.com",
              smtp_password="alex-app-pw", notify_email="alex@x.com")
    hh = people.Household.load()
    for person, company in ((hh.get("me"), "MeCorp"),
                            (hh.get("alex-kim"), "AlexCorp")):
        seed(person, company)
    return hh


def sent_by(fake):
    """[(login user, message)] for every email sent."""
    return [(next(c[1] for c in smtp.calls if c[0:1] == ("login",)), m)
            for smtp in fake.instances for m in smtp.sent]


def send_each(household, fn):
    for person in household.people:
        store = person.store()
        try:
            assert fn(person.config(household.shared_config()), store)
        finally:
            store.close()


def test_recaps_use_each_persons_own_account_address_and_pages(
        household, fake_smtp):  # noqa: F811
    send_each(household, lambda cfg, store: mailer.send_recap(cfg, store, "L1"))
    (me_user, me_msg), (alex_user, alex_msg) = sent_by(fake_smtp)
    assert me_user == "sam@gmail.com" and alex_user == "alex@gmail.com"
    assert me_msg["From"] == "sam@gmail.com"
    assert me_msg["To"] == "sam@x.com" and alex_msg["To"] == "alex@x.com"
    assert me_msg["Subject"].startswith("[Sam] ")
    assert alex_msg["Subject"].startswith("[Alex Kim] ")
    assert "MeCorp" in me_msg["Subject"] and "AlexCorp" in alex_msg["Subject"]
    assert "/p/alex-kim/app/" in body_of(alex_msg, "plain")
    assert "/p/me/app/" in body_of(me_msg, "plain")
    assert "MeCorp" not in body_of(alex_msg, "plain")


def test_digest_is_per_person(household, fake_smtp):  # noqa: F811
    send_each(household, mailer.send_digest)
    (_u, me_msg), (_u2, alex_msg) = sent_by(fake_smtp)
    alex_text = body_of(alex_msg, "plain")
    assert "AlexCorp" in alex_text and "MeCorp" not in alex_text
    assert "http://127.0.0.1:38766/p/alex-kim/\n" in alex_text + "\n"
    assert alex_msg["Subject"].startswith("[Alex Kim] AJAP: 1 application")
    assert me_msg["To"] == "sam@x.com"


def test_sign_in_email_links_to_the_persons_form(household,
                                                 fake_smtp):  # noqa: F811
    send_each(household, lambda cfg, store:
              mailer.send_auth_request(cfg, store, "L1"))
    _u, alex_msg = sent_by(fake_smtp)[1]
    assert alex_msg["To"] == "alex@x.com"
    assert "/p/alex-kim/app/" in body_of(alex_msg, "plain")
    assert "#auth-" in body_of(alex_msg, "plain")


def test_email_off_for_one_person_only(household, fake_smtp):  # noqa: F811
    people.Household.load().update("alex-kim", email_enabled=False)
    hh = people.Household.load()
    cfgs = hh.configs()
    stores = {p.id: p.store() for p in hh.people}
    try:
        assert mailer.send_recap(cfgs["me"], stores["me"], "L1")
        assert not mailer.send_recap(cfgs["alex-kim"], stores["alex-kim"], "L1")
    finally:
        for s in stores.values():
            s.close()
    assert [u for u, _m in sent_by(fake_smtp)] == ["sam@gmail.com"]


def test_send_test_uses_the_persons_settings(household,
                                             fake_smtp):  # noqa: F811
    ok, message = mailer.send_test(household.configs()["alex-kim"])
    assert ok and "alex@x.com" in message
    (user, msg), = sent_by(fake_smtp)
    assert user == "alex@gmail.com"
    assert msg["Subject"] == "[Alex Kim] AJAP test email"
    assert "/p/alex-kim/" in body_of(msg, "plain")


def test_single_person_subjects_have_no_name(home, fake_smtp):  # noqa: F811
    shared = AppConfig(email_enabled=True, smtp_user="sam@gmail.com",
                       smtp_password="pw")
    hh = people.Household.load(shared=shared)
    cfg = hh.primary.config(shared)
    seed(hh.primary, "SoloCorp")
    store = hh.primary.store()
    try:
        assert mailer.send_recap(cfg, store, "L1")
    finally:
        store.close()
    (_u, msg), = sent_by(fake_smtp)
    assert msg["Subject"].startswith("Needs you at the Mac: ")
    assert "http://127.0.0.1:38766/app/" in body_of(msg, "plain")
    assert webreview.person_prefix(cfg) == ""
