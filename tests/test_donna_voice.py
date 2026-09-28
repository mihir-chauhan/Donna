"""Voice messages: an iMessage audio message is transcribed and handled as
if it had been typed. Transcription is faked except in the last test, which
runs the real afconvert + whisper.cpp when they're on this Mac."""
import os
import shutil
import sqlite3
import subprocess
import time
import types

import pytest

from ajap import chatdb
from donna import daemon, persons, voice
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401

CAF = {"mime": "", "uti": "com.apple.coreaudio-format",
       "name": "Audio Message.caf"}


def _clip(tmp_path, name="Audio Message.caf", data=b"caff-bytes"):
    path = tmp_path / name
    path.write_bytes(data)
    return dict(CAF, path=str(path))


@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d.heard = []

    def hear(m):
        d.heard.append(m["rowid"])
        return "remind me to call mom at 5", ""
    d.transcribe = hear
    for pid in persons.IDS:
        d.poll_person(pid)
    yield d
    d.shutdown()


def test_a_voice_message_is_heard_and_handled_like_a_text(
        donna, fake_llm, tmp_path):
    donna.io.say("alex", "", attachments=[_clip(tmp_path)], is_audio=True)
    assert donna.poll_person("alex") == 1
    assert donna.heard
    prompt = fake_llm.runs[-1]["prompt"]
    assert "(voice message) remind me to call mom at 5" in prompt
    assert donna.io.texts("alex") == ["on it"]
    last = [m for m in donna.kb("alex").recent(5) if m["role"] == "user"][-1]
    assert "via" in last["meta"] and "voice" in last["meta"]
    assert donna.poll_person("alex") == 0          # heard once


def test_texts_and_other_attachments_are_unchanged(donna, fake_llm, tmp_path):
    doc = tmp_path / "notes.pdf"        # files: test_donna_attachments.py
    doc.write_bytes(b"%PDF-1.4")
    pdf = {"path": str(doc), "mime": "application/pdf",
           "uti": "com.adobe.pdf", "name": "notes.pdf"}
    donna.io.say("alex", "what's on my calendar", attachments=[pdf])
    donna.io.say("alex", "", attachments=[pdf])       # a bare file
    assert donna.poll_person("alex") == 2             # neither is heard
    assert not donna.heard
    assert "(voice message)" not in fake_llm.runs[-1]["prompt"]


def test_a_voice_message_still_downloading_is_waited_for(
        donna, fake_llm, tmp_path):
    clip = dict(CAF, path=str(tmp_path / "late.caf"))
    donna.io.say("alex", "", attachments=[clip], is_audio=True)
    donna.io.say("alex", "and also this")
    assert donna.poll_person("alex") == 0          # nothing skipped past it
    assert not donna.heard and not fake_llm.runs
    (tmp_path / "late.caf").write_bytes(b"now here")
    assert donna.poll_person("alex") == 2          # in order, one turn
    assert len(fake_llm.runs) == 1


def test_a_voice_message_that_never_downloads_is_given_up_on(
        donna, fake_llm, tmp_path):
    clip = dict(CAF, path=str(tmp_path / "never.caf"))
    donna.io.say("alex", "", attachments=[clip], is_audio=True,
                 when=time.time() - voice.WAIT_SECS - 5)
    donna.transcribe = voice.transcribe_message      # the real one
    assert donna.poll_person("alex") == 1
    assert "couldn't transcribe it" in fake_llm.runs[-1]["prompt"]


def test_a_failed_transcription_reaches_donna(donna, fake_llm, tmp_path):
    donna.transcribe = lambda m: ("", "whisper failed")
    donna.io.say("alex", "", attachments=[_clip(tmp_path)], is_audio=True)
    assert donna.poll_person("alex") == 1
    assert ("(voice message) [couldn't transcribe it: whisper failed]"
            in fake_llm.runs[-1]["prompt"])


def test_a_voice_yes_resolves_like_a_typed_yes(donna, fake_llm, tmp_path):
    donna.transcribe = lambda m: ("Yes.", "")
    donna.io.say("alex", "", attachments=[_clip(tmp_path)], is_audio=True)
    donna.poll_person("alex")
    rows = [m for m in donna.kb("alex").recent(5) if m["role"] == "user"]
    assert rows[-1]["text"] == "(voice message) Yes."
    assert daemon.approval_verdict("Yes.") is True


def test_audio_files_detection():
    assert voice.audio_files({"attachments": [dict(CAF, path="a.caf")]})
    assert voice.audio_files({"attachments": [
        {"path": "x.m4a", "mime": "audio/x-m4a"}]})
    assert not voice.audio_files({"attachments": [
        {"path": "a.pdf", "mime": "application/pdf"}]})
    assert voice.clean(" [BLANK_AUDIO] hi there (music) ") == "hi there"


def test_chatdb_returns_attachments(tmp_path):
    db = tmp_path / "chat.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT,
            text TEXT, attributedBody BLOB, handle_id INTEGER,
            is_from_me INTEGER, date INTEGER, is_audio_message INTEGER,
            associated_message_type INTEGER, item_type INTEGER);
        CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, filename TEXT,
            mime_type TEXT, uti TEXT, transfer_name TEXT);
        CREATE TABLE message_attachment_join (message_id INTEGER,
            attachment_id INTEGER);
        INSERT INTO handle VALUES (1, '+15550000002');
        INSERT INTO chat VALUES (1, '+15550000002');
        INSERT INTO chat_handle_join VALUES (1, 1);
        INSERT INTO message VALUES (5, 'g5', 'hi', NULL, 1, 0, 0, 0, 0, 0);
        INSERT INTO message VALUES (6, 'g6', char(65532), NULL, 1, 0, 0, 1,
                                    0, 0);
        INSERT INTO chat_message_join VALUES (1, 5), (1, 6);
        INSERT INTO attachment VALUES (9,
            '~/Library/Messages/Attachments/ab/Audio Message.caf', NULL,
            'com.apple.coreaudio-format', 'Audio Message.caf');
        INSERT INTO message_attachment_join VALUES (6, 9);
    """)
    conn.commit()
    conn.close()
    rows = chatdb.Reader(str(db)).messages_after(["+15550000002"], 0)
    assert [r["text"] for r in rows] == ["hi", ""]
    assert rows[0]["attachments"] == [] and not rows[0]["is_audio"]
    assert rows[1]["is_audio"]
    [att] = rows[1]["attachments"]
    assert att["path"] == os.path.expanduser(
        "~/Library/Messages/Attachments/ab/Audio Message.caf")
    assert voice.audio_files(rows[1])


@pytest.mark.skipif(not (voice.available()[0] and shutil.which("say")),
                    reason="whisper.cpp / model / say not on this Mac")
def test_real_transcription_of_an_opus_caf(tmp_path):
    aiff, caf = tmp_path / "v.aiff", tmp_path / "Audio Message.caf"
    subprocess.run(["say", "-o", str(aiff), "Remind me to buy milk "
                    "tomorrow morning."], check=True)
    subprocess.run(["afconvert", str(aiff), "-f", "caff", "-d",
                    "opus@24000", "-c", "1", str(caf)], check=True)
    text, err = voice.transcribe(str(caf))
    assert not err
    assert "milk" in text.lower() and "tomorrow" in text.lower()
