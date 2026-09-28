"""Tailscale discovery: parse the CLI, fall back quietly, never raise."""
import json
import subprocess

import pytest

from ajap import tailscale


@pytest.fixture(autouse=True)
def fresh_cache():
    tailscale.clear_cache()
    yield
    tailscale.clear_cache()


def fake_run(outputs: dict, calls: list = None):
    """subprocess.run stand-in keyed on the command's arguments after argv[0]."""
    def run(args, **kwargs):
        if calls is not None:
            calls.append(args)
        key = " ".join(args[1:]) if args[0] != "ifconfig" else "ifconfig"
        out = outputs.get(key)
        if isinstance(out, Exception):
            raise out
        return subprocess.CompletedProcess(args, 0 if out is not None else 1,
                                           stdout=out or "", stderr="")
    return run


STATUS = json.dumps({"Self": {"TailscaleIPs": ["fd7a:115c::1", "100.101.102.103"],
                              "DNSName": "my-mac.tail1234.ts.net."}})


def test_is_tailscale_ip():
    assert tailscale.is_tailscale_ip("100.64.0.1")
    assert tailscale.is_tailscale_ip("100.127.255.254")
    assert not tailscale.is_tailscale_ip("100.128.0.1")
    assert not tailscale.is_tailscale_ip("192.168.1.2")
    assert not tailscale.is_tailscale_ip("garbage")


def test_status_from_cli(monkeypatch):
    monkeypatch.setattr(tailscale, "cli_path", lambda: "/x/tailscale")
    monkeypatch.setattr(subprocess, "run", fake_run({"status --json": STATUS}))
    assert tailscale.status() == {"ip": "100.101.102.103",
                                  "dns_name": "my-mac.tail1234.ts.net"}


def test_status_falls_back_to_ip_command(monkeypatch):
    monkeypatch.setattr(tailscale, "cli_path", lambda: "/x/tailscale")
    monkeypatch.setattr(subprocess, "run", fake_run(
        {"status --json": "not json", "ip -4": "100.70.1.2\n"}))
    assert tailscale.ipv4() == "100.70.1.2"
    assert tailscale.dns_name() is None


def test_status_without_cli_reads_interfaces(monkeypatch):
    monkeypatch.setattr(tailscale, "cli_path", lambda: None)
    ifconfig = ("lo0: flags\n\tinet 127.0.0.1 netmask 0xff000000\n"
                "en0: flags\n\tinet 192.168.1.20 netmask\n"
                "utun4: flags\n\tinet 100.88.7.6 --> 100.88.7.6\n")
    monkeypatch.setattr(subprocess, "run", fake_run({"ifconfig": ifconfig}))
    assert tailscale.status() == {"ip": "100.88.7.6", "dns_name": None}


def test_status_never_raises(monkeypatch):
    monkeypatch.setattr(tailscale, "cli_path", lambda: "/x/tailscale")
    monkeypatch.setattr(subprocess, "run", fake_run({
        "status --json": subprocess.TimeoutExpired("t", 3),
        "ip -4": OSError("gone"), "ifconfig": OSError("gone")}))
    assert tailscale.status() == {"ip": None, "dns_name": None}


def test_logged_out_name_without_ip_is_dropped(monkeypatch):
    monkeypatch.setattr(tailscale, "cli_path", lambda: "/x/tailscale")
    logged_out = json.dumps({"Self": {"TailscaleIPs": [], "DNSName": "mac."}})
    monkeypatch.setattr(subprocess, "run",
                        fake_run({"status --json": logged_out, "ifconfig": ""}))
    assert tailscale.status() == {"ip": None, "dns_name": None}


def test_status_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(tailscale, "cli_path", lambda: "/x/tailscale")
    monkeypatch.setattr(subprocess, "run",
                        fake_run({"status --json": STATUS}, calls))
    tailscale.status()
    tailscale.status()
    assert len(calls) == 1
    tailscale.status(refresh=True)
    assert len(calls) == 2


def test_cli_path_finds_app_bundle(monkeypatch):
    monkeypatch.setattr(tailscale.shutil, "which", lambda name: None)
    bundle = tailscale.CLI_CANDIDATES[0]
    monkeypatch.setattr(tailscale.os.path, "isfile", lambda p: p == bundle)
    monkeypatch.setattr(tailscale.os, "access", lambda p, mode: p == bundle)
    assert tailscale.cli_path() == bundle
