"""Which account a portal URL belongs to, and the credentials kept for it.

Workday and iCIMS scope accounts per employer, so keying on the bare host
would share one password across employers — or split one account in two.
"""
import pytest

from ajap import accounts
from ajap.config import AppConfig


@pytest.mark.parametrize("url, key", [
    ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/123",
     "myworkdayjobs.com/acme"),
    ("https://globex.wd1.myworkdayjobs.com/Careers", "myworkdayjobs.com/globex"),
    ("https://careers-acme.icims.com/jobs/123/login", "careers-acme.icims.com"),
    ("https://acme.taleo.net/careersection/2/apply.ftl", "acme.taleo.net"),
    ("https://boards.greenhouse.io/Acme/jobs/1", "greenhouse.io/acme"),
    ("https://jobs.lever.co/acme/abc-123", "lever.co/acme"),
    ("https://jobs.ashbyhq.com/acme/xyz", "ashbyhq.com/acme"),
    ("https://www.careers.acme.com/apply?x=1", "acme.com"),
    ("https://jobs.acme.co.uk/apply", "acme.co.uk"),
    ("", ""),
    ("not a url", ""),
])
def test_site_key(url, key):
    assert accounts.site_key(url) == key


def test_two_workday_employers_get_two_accounts(store):
    cfg = AppConfig(enable_autofill_bridge=False, account_email="me@x.com")
    a = accounts.credentials_for(
        store, cfg, "https://acme.wd5.myworkdayjobs.com/External")
    b = accounts.credentials_for(
        store, cfg, "https://globex.wd5.myworkdayjobs.com/External")
    assert a["site"] != b["site"]
    assert a["password"] != b["password"]


def test_the_same_employer_reuses_its_password(store):
    cfg = AppConfig(enable_autofill_bridge=False)
    store.profile_set("email", "profile@x.com")
    first = accounts.credentials_for(store, cfg, "https://acme.icims.com/jobs/1")
    again = accounts.credentials_for(store, cfg, "https://acme.icims.com/jobs/2")
    assert first["password"] == again["password"]
    assert first["email"] == "profile@x.com", "blank account_email -> profile"
    assert first["status"] == ""


def test_status_comes_back_from_the_store(store):
    cfg = AppConfig(enable_autofill_bridge=False)
    creds = accounts.credentials_for(store, cfg, "https://acme.icims.com/jobs/1")
    store.update_credentials(creds["site"], status="failed",
                             login_url="https://acme.icims.com/login")
    again = accounts.credentials_for(store, cfg, "https://acme.icims.com/x")
    assert again["status"] == "failed"
    assert again["login_url"] == "https://acme.icims.com/login"


def test_ip_and_localhost_sites_are_keyed_by_host_and_port():
    assert accounts.site_key("http://127.0.0.1:8123/portal/1") == "127.0.0.1:8123"
    assert accounts.site_key("http://localhost:9000/x") == "localhost:9000"
    assert accounts.site_key("http://127.0.0.1:8123/a") != \
        accounts.site_key("http://127.0.0.1:8124/a")
