"""Donna Ears (donna/ears.py): the microphone helper's Python side. The
real helper isn't needed: a fake unix-socket server speaks its protocol."""
import json
import os
import plistlib
import shutil
import socket
import tempfile
import threading
import time

import numpy as np
import pytest

from donna import ears


@pytest.fixture
def sock_path():
    # AF_UNIX paths are limited to ~104 bytes; pytest's tmp_path is too long.
    d = tempfile.mkdtemp(prefix="ears-", dir="/tmp")
    yield os.path.join(d, "s.sock")
    shutil.rmtree(d, ignore_errors=True)


class FakeEars:
    """Accepts clients; `respond(conn, request_dict)` handles each one."""

    def __init__(self, path, respond):
        self.path, self.respond = path, respond
        self.requests = []
        self.hangups = threading.Event()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(4)
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                line = b""
                while not line.endswith(b"\n"):
                    line += conn.recv(1)
                req = json.loads(line)
                self.requests.append(req)
                self.respond(conn, req)

    def close(self):
        self.srv.close()


def test_plist_runs_the_app_binary_on_the_socket():
    p = ears.plist(binary="/X/Donna Ears.app/Contents/MacOS/donna-ears",
                   sock="/X/ears.sock", log="/L/donna-ears.log")
    assert p["Label"] == "com.donna.ears"
    assert p["ProgramArguments"] == [
        "/X/Donna Ears.app/Contents/MacOS/donna-ears", "--socket", "/X/ears.sock"]
    assert p["RunAtLoad"] is True and p["KeepAlive"] is True
    assert p["StandardErrorPath"] == "/L/donna-ears.log"
    plistlib.loads(plistlib.dumps(p))       # serialisable as-is


def test_default_paths_are_stable():
    # The module's own defaults (tests redirect them: conftest), read in a
    # fresh interpreter so nothing here touches the real folder.
    import json
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-c",
                          "import json; from donna import ears; print(json.dumps("
                          "[ears.APP_DIR, ears.SOCKET, ears.BINARY, ears.PLIST, ears.OWNER]))"],
                         capture_output=True, text=True, check=True).stdout
    app_dir, sock, binary, plist, owner = json.loads(out)
    root = os.path.expanduser("~/Library/Application Support/Donna")
    assert app_dir == root and owner == os.path.join(root, "owner")
    assert sock == os.path.join(root, "ears.sock")
    assert binary.startswith(os.path.join(root, "Donna Ears.app"))
    assert plist == os.path.expanduser(
        "~/Library/LaunchAgents/com.donna.ears.plist")


def test_info_plist_declares_the_microphone():
    with open(os.path.join(ears.SRC_DIR, "Info.plist"), "rb") as fh:
        info = plistlib.load(fh)
    assert info["CFBundleIdentifier"] == "com.donna.ears"
    assert info["CFBundleExecutable"] == "donna-ears"
    assert info["LSBackgroundOnly"] and info["LSUIElement"]
    assert "FaceTime" in info["NSMicrophoneUsageDescription"]


def test_rebuild_only_when_the_source_changes(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for name in ears.SOURCES:
        (src / name).write_text(name)
    binary, hash_file = tmp_path / "donna-ears", tmp_path / "hash"
    args = dict(binary=str(binary), hash_file=str(hash_file), src_dir=str(src))
    assert ears.needs_build(**args)                 # nothing built yet
    binary.write_text("bin")
    hash_file.write_text(ears.source_hash(str(src)) + "\n")
    assert not ears.needs_build(**args)
    (src / "main.swift").write_text("changed")
    assert ears.needs_build(**args)


def test_encode_and_split_reply():
    assert json.loads(ears.encode("capture", device="BlackHole 2ch", rate=16000)) \
        == {"cmd": "capture", "device": "BlackHole 2ch", "rate": 16000}
    assert ears.encode("status").endswith(b"\n")
    assert ears.split_reply(b'{"ok":tr') == (None, b'{"ok":tr')
    reply, rest = ears.split_reply(b'{"ok":true,"rate":16000}\n\x00\x00\x80?')
    assert reply == {"ok": True, "rate": 16000} and rest == b"\x00\x00\x80?"


def test_status_when_the_helper_is_not_running(sock_path):
    st = ears.status(timeout=1, path=sock_path)
    assert st["ok"] is False and st["error"]


def test_status_and_request_against_a_fake_helper(sock_path):
    def respond(conn, req):
        mic = "authorized" if req["cmd"] == "request" else "undetermined"
        conn.sendall(json.dumps({"ok": True, "mic": mic, "devices": ["BlackHole 2ch"],
                                 "pid": 7}).encode() + b"\n")
    srv = FakeEars(sock_path, respond)
    try:
        assert ears.status(path=sock_path) == {
            "ok": True, "mic": "undetermined", "devices": ["BlackHole 2ch"], "pid": 7}
        assert ears.request_permission(timeout=2, path=sock_path) == "authorized"
        assert [r["cmd"] for r in srv.requests] == ["status", "request"]
    finally:
        srv.close()


def test_stream_chunks_the_samples(sock_path):
    samples = np.sin(np.arange(16000 * 2) / 10).astype("<f4")   # 2 s at 16 kHz

    def respond(conn, req):
        data = samples.tobytes()
        # the ok line and the first samples arrive together, then odd-sized
        # pieces that split floats across recv() boundaries
        conn.sendall(b'{"ok":true,"rate":16000}\n' + data[:1001])
        for i in range(1001, len(data), 777):
            conn.sendall(data[i:i + 777])
        try:                                    # wait for the client to hang up
            while conn.recv(1024):
                pass
        except OSError:
            pass
        srv.hangups.set()
    srv = FakeEars(sock_path, respond)
    try:
        st = ears.Stream("BlackHole", 16000, path=sock_path)
        got = []
        while len(got) < len(samples) // 512:
            x = st.read(timeout=2)
            assert x is not None
            got.append(x)
        assert all(x.dtype == np.float32 and x.shape == (512,) for x in got)
        np.testing.assert_array_equal(np.concatenate(got), samples[:len(got) * 512])
        assert srv.requests == [{"cmd": "capture", "device": "BlackHole", "rate": 16000}]
        st.close()
        assert srv.hangups.wait(2)              # closing hangs up on the helper
        assert st.closed.is_set()
    finally:
        srv.close()


def test_stream_raises_on_an_error_reply(sock_path):
    def respond(conn, req):
        conn.sendall(b'{"ok":false,"error":"microphone permission is undetermined"}\n')
    srv = FakeEars(sock_path, respond)
    try:
        with pytest.raises(RuntimeError, match="permission is undetermined"):
            ears.Stream(path=sock_path)
    finally:
        srv.close()


def test_stream_notices_the_helper_going_away(sock_path):
    def respond(conn, req):
        conn.sendall(b'{"ok":true,"rate":16000}\n' + b"\0" * 2048)
    srv = FakeEars(sock_path, respond)
    try:
        st = ears.Stream(path=sock_path)
        assert st.read(timeout=2) is not None
        assert st.closed.wait(2)                # EOF ends the stream
        st.close()
    finally:
        srv.close()


def test_stream_without_a_helper_raises(sock_path):
    with pytest.raises(RuntimeError, match="not running"):
        ears.Stream(path=sock_path, timeout=1)
