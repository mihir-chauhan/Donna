"""Tests for ajap.doctor — the checks must observe, never change anything."""
import os
import socket

import pytest

from ajap import config, doctor
from ajap.config import AppConfig


def test_read_only_open_never_creates_a_database(tmp_path):
    path = str(tmp_path / "absent.db")
    assert doctor._read_only(path) is None
    assert not os.path.exists(path)


def test_port_free_sees_a_bound_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        free, err = doctor._port_free(s.getsockname()[1])
        assert free is False and err
    finally:
        s.close()


@pytest.fixture
def rows(monkeypatch, tmp_path):
    """Run the doctor quietly and hand back its report rows by name."""
    monkeypatch.setattr(doctor.tailscale, "status",
                        lambda refresh=False: {"ip": None, "dns_name": None})
    monkeypatch.setattr(doctor.tailscale, "cli_path", lambda: None)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "none.db"))
    captured = []
    monkeypatch.setattr(doctor.Report, "add",
                        lambda self, status, name, detail="", fix="":
                        captured.append((status, name, detail)) or status)
    monkeypatch.setattr(doctor.Report, "render", lambda self: 0)

    def run(**cfg):
        captured.clear()
        doctor.run(AppConfig(enable_autofill_bridge=False, autofill_port=0,
                             review_port=0, **cfg))
        return {name: (status, detail) for status, name, detail in captured}
    return run


def test_doctor_does_not_create_the_database(rows, tmp_path):
    rows()
    assert not os.path.exists(tmp_path / "none.db")


def test_smtp_settings_are_checked_only_when_email_is_on(rows):
    assert "email (SMTP)" not in rows(email_enabled=False)
    status, detail = rows(email_enabled=True, smtp_user="", smtp_password="")[
        "email (SMTP)"]
    assert status == doctor.FAIL and "smtp_user" in detail
    status, _ = rows(email_enabled=True, smtp_user="me@gmail.com",
                     smtp_password="app-pass")["email (SMTP)"]
    assert status == doctor.OK


def test_tailscale_and_review_port_are_reported(rows):
    report = rows(review_enabled=True)
    assert report["tailscale"] == (doctor.WARN, "not installed")
    assert any(name.startswith("review page") for name in report)


def test_jobfinder_database_presence(rows, tmp_path):
    status, detail = rows(enable_jobfinder=True,
                          jobfinder_db_path=str(tmp_path / "jobs.db"))["jobfinder"]
    assert status == doctor.WARN and "not found" in detail
    assert "jobfinder" not in rows(enable_jobfinder=False)
