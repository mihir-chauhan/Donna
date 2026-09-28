"""One-time sign-ins for Donna's capabilities. Run by the user, explicitly:

    python -m donna login outlook     --person <id>             # Microsoft Graph device code (any device)
    python -m donna login outlook     --person <id> --browser   # fallback: visible OWA login
    python -m donna login brightspace --person <id>             # visible browser: school SSO + Duo
    python -m donna login google      --person <id>             # Google Calendar OAuth (URL + paste)
    python -m donna login status      --person <id>

<id> is a person id from data/donna/people.json (default: the owner).

(The core's `python -m donna login ...` forwards here.) This is the ONLY code
path that opens a visible browser window, and only for `brightspace` and
`outlook --browser`.
"""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna login")
    ap.add_argument("service", choices=["outlook", "brightspace", "google", "status"])
    ap.add_argument("--person", default="", help="person id from people.json (default: the owner)")
    ap.add_argument("--browser", action="store_true", help="outlook: sign in to Outlook on the web instead")
    a = ap.parse_args(argv)
    from . import persons
    try:
        known = persons.IDS
        a.person = a.person or persons.owner()
    except persons.NotConfigured as e:
        print(e)
        return 2
    if a.person not in known:
        print(f"no person {a.person!r} in people.json (have: {', '.join(known)})")
        return 2

    if a.service == "status":
        from .capabilities import h_connections
        print(h_connections(a.person))
        return 0
    if a.service == "outlook" and not a.browser:
        from ._cap_msgraph import GraphAuthError, device_login
        try:
            t = device_login(a.person)
        except GraphAuthError as e:
            print(f"Microsoft sign-in failed: {e}\nFallback: python -m donna._cap_login outlook "
                  f"--person {a.person} --browser")
            return 1
        print("Outlook connected. Scopes:", t.get("scope", "")[:300])
        return 0
    if a.service == "google":
        from ._cap_google import GoogleAuthError, login
        try:
            login(a.person)
        except GoogleAuthError as e:
            print(f"Google sign-in failed: {e}")
            return 1
        print("Google Calendar connected.")
        return 0
    from ._cap_browser import interactive_login
    return 0 if interactive_login(a.person, a.service) else 1


if __name__ == "__main__":
    sys.exit(main())
