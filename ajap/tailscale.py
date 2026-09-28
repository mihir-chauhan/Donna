"""Find this Mac's Tailscale address, so the review page is reachable from a phone.

The review page must never listen on every interface: it shows an application's
answers, which carry an address and EEO responses. Tailscale gives the Mac a
private 100.x address that only the user's own devices can reach, so the server
binds that one address (plus loopback) and the emailed link points at it.

Everything here is best effort. Tailscale may not be installed, may be the App
Store build with the CLI tucked inside the app bundle, or may be logged out —
each of those simply means "no Tailscale address", never an exception.
"""
from __future__ import annotations


import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger("ajap.tailscale")

# The Mac App Store / standalone builds ship the CLI inside the bundle and do
# not put it on PATH; Homebrew and the open-source build do.
CLI_CANDIDATES = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
)

# Tailscale's CGNAT range. Anything outside it is not a tailnet address.
_TAILNET = ipaddress.ip_network("100.64.0.0/10")

CACHE_SECS = 60.0
_TIMEOUT = 3.0

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "info": None}


def is_tailscale_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in _TAILNET
    except ValueError:
        return False


def cli_path() -> str | None:
    """The `tailscale` CLI, wherever this install keeps it."""
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in CLI_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _run(args: list) -> str:
    """stdout of a short command, or '' on any failure."""
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("%s failed: %s", args[0], e)
        return ""
    return done.stdout if done.returncode == 0 else ""


def _from_cli(cli: str) -> dict:
    info = {"ip": None, "dns_name": None}
    raw = _run([cli, "status", "--json"])
    if raw:
        try:
            me = (json.loads(raw) or {}).get("Self") or {}
        except ValueError:
            me = {}
        info["ip"] = next((ip for ip in me.get("TailscaleIPs") or []
                           if is_tailscale_ip(ip)), None)
        # MagicDNS names come fully qualified, with the root's trailing dot.
        name = str(me.get("DNSName") or "").rstrip(".")
        info["dns_name"] = name or None
    if not info["ip"]:
        info["ip"] = next((ip for ip in _run([cli, "ip", "-4"]).split()
                           if is_tailscale_ip(ip)), None)
    return info


def _from_interfaces() -> str | None:
    """A 100.x address on a local interface, for installs without a CLI."""
    for ip in re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", _run(["ifconfig"])):
        if is_tailscale_ip(ip):
            return ip
    return None


def status(refresh: bool = False) -> dict:
    """{"ip": "100.x.y.z" | None, "dns_name": "mac.tailnet.ts.net" | None}.

    Cached for a minute: callers ask on every email and every server start, and
    shelling out each time is wasted work for an answer that rarely changes.
    """
    with _lock:
        if (not refresh and _cache["info"] is not None
                and time.time() - _cache["at"] < CACHE_SECS):
            return dict(_cache["info"])
    cli = cli_path()
    info = _from_cli(cli) if cli else {"ip": None, "dns_name": None}
    if not info["ip"]:
        info["ip"] = _from_interfaces()
    if not info["ip"]:
        info["dns_name"] = None   # a name without a reachable address is useless
    with _lock:
        _cache.update(at=time.time(), info=dict(info))
    return info


def ipv4() -> str | None:
    return status()["ip"]


def dns_name() -> str | None:
    return status()["dns_name"]


def clear_cache() -> None:
    with _lock:
        _cache.update(at=0.0, info=None)
