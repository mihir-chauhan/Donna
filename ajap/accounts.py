"""Which account a job portal wants, and the credentials AJAP keeps for it.

Portals like Workday, iCIMS and Taleo make you register before they take an
application — and they do it per *employer*, not per vendor: an account on
acme.wd5.myworkdayjobs.com does not sign you in at globex.wd1.myworkdayjobs.com.
Keying the credential store on the bare host gets this wrong both ways (two
Workday tenants on one host share nothing; one iCIMS tenant spans several
hosts), so `site_key` names the account the way the portal scopes it:

    acme.wd5.myworkdayjobs.com/en-US/External  ->  myworkdayjobs.com/acme
    careers-acme.icims.com/jobs/123            ->  careers-acme.icims.com
    jobs.lever.co/acme/abc                     ->  lever.co/acme
    careers.acme.com/apply                     ->  acme.com

One email everywhere (cfg.account_email, else the profile's), and a generated
password per site — stored locally, never shown to a model.
"""
from __future__ import annotations


import ipaddress
from urllib.parse import urlsplit

# The employer is the first label of the host: <tenant>.<vendor-domain>.
_SUBDOMAIN_TENANT = ("myworkdayjobs.com", "myworkdaysite.com")
# The whole host is the tenant (careers-acme.icims.com, acme.taleo.net, ...).
_HOST_TENANT = ("icims.com", "taleo.net", "successfactors.com",
                "successfactors.eu", "oraclecloud.com", "brassring.com",
                "jobvite.com", "ultipro.com", "paylocity.com", "adp.com")
# The employer is the first path segment: <vendor-host>/<tenant>/...
_PATH_TENANT = ("greenhouse.io", "lever.co", "ashbyhq.com",
                "smartrecruiters.com", "workable.com", "recruitee.com",
                "bamboohr.com")

# Second-level labels under which a registrable domain has three parts.
_COMPOUND_TLDS = ("co.uk", "ac.uk", "org.uk", "com.au", "co.jp", "co.in",
                  "com.br", "co.nz", "com.sg", "com.cn")


def _registrable(host: str) -> str:
    """acme.careers.example.co.uk -> example.co.uk; www.acme.com -> acme.com."""
    labels = [l for l in host.split(".") if l]
    if len(labels) <= 2:
        return ".".join(labels)
    keep = 3 if ".".join(labels[-2:]) in _COMPOUND_TLDS else 2
    return ".".join(labels[-keep:])


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def site_key(url: str) -> str:
    """The credential-store key for the account this URL belongs to."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    if host == "localhost" or _is_ip(host):
        # No registrable domain to fold to: each host:port is its own site.
        return f"{host}:{parts.port}" if parts.port else host
    domain = _registrable(host)
    if domain in _SUBDOMAIN_TENANT:
        tenant = host[:-len(domain)].rstrip(".").split(".")[0]
        return f"{domain}/{tenant}" if tenant else domain
    if domain in _HOST_TENANT:
        return host
    if domain in _PATH_TENANT:
        segment = next((s for s in parts.path.split("/") if s), "")
        return f"{domain}/{segment.lower()}" if segment else domain
    return domain


def account_email(store, cfg) -> str:
    return ((getattr(cfg, "account_email", "") or "").strip()
            or (store.profile_all().get("email") or "").strip())


def credentials_for(store, cfg, url: str) -> dict:
    """{site, email, password, status, login_url} for this URL's account.

    Creates (and stores) a password on first use; the account itself is only
    created when the portal's sign-up form is submitted with it. `status` is
    "" for a password that has never been used yet.
    """
    site = site_key(url)
    creds = store.get_or_create_credentials(site, account_email(store, cfg))
    row = store.get_credentials(site) or {}
    return {"site": site, "email": creds["email"],
            "password": creds["password"],
            "status": row.get("status") or "",
            "login_url": row.get("login_url") or ""}
