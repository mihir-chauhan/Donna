"""Voice messages: an iMessage audio message, heard as if it were typed.

A voice message arrives in chat.db as a row whose text is only U+FFFC (the
attachment placeholder) with one audio attachment — "Audio Message.caf"
(Opus in a CAF box) from an iPhone, sometimes an .m4a/.mp3 someone shares.
chatdb.Reader returns the row's attachments; here the audio is found,
converted with macOS's own `afconvert` to 16 kHz mono WAV (`ffmpeg` if
afconvert can't read it) and transcribed on this Mac with whisper.cpp
(`brew install whisper-cpp`, model data/donna/models/ggml-small.en.bin).
Nothing is uploaded anywhere; the WAV is deleted once heard.

DONNA_WHISPER_MODEL / DONNA_WHISPER_BIN override the model and binary.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time

from .settings import REPO

log = logging.getLogger("donna.voice")

MODEL = os.path.join(REPO, "data", "donna", "models", "ggml-small.en.bin")
MODEL_URL = ("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
             "ggml-small.en.bin")
TAG = "(voice message) "   # how the brain sees a transcript
WAIT_SECS = 180         # an attachment still downloading is waited for
CONVERT_TIMEOUT = 60
TRANSCRIBE_TIMEOUT = 300

_AUDIO_EXT = {".caf", ".m4a", ".mp3", ".aac", ".wav", ".aiff", ".aif",
              ".amr", ".opus", ".ogg", ".flac", ".3gp"}
# whisper's stand-ins for "nothing said": [BLANK_AUDIO], (music), [ Silence ]
_NOISE = re.compile(r"\[[^\]]*\]|\((?:music|silence|inaudible|blank[^)]*)\)",
                    re.I)


def audio_files(message: dict) -> list:
    """The audio attachments of a chat row, [{path, mime, uti, name}]."""
    out = []
    for a in message.get("attachments") or []:
        path = str(a.get("path") or a.get("name") or "")
        mime = str(a.get("mime") or "").lower()
        uti = str(a.get("uti") or "").lower()
        if (mime.startswith("audio/") or "audio" in uti
                or "coreaudio" in uti
                or os.path.splitext(path)[1].lower() in _AUDIO_EXT):
            out.append(a)
    if not out and message.get("is_audio"):
        out = list(message.get("attachments") or [])
    return out


def _ready(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def waiting(message: dict, now: float = None) -> bool:
    """True while a voice message's audio is still downloading (the row
    lands in chat.db before the file does) — read it again next pass. Gives
    up after WAIT_SECS, then transcribe() reports the missing file."""
    files = audio_files(message)
    if not files or any(_ready(a.get("path") or "") for a in files):
        return False
    when = float(message.get("when") or 0) or time.time()
    return ((now or time.time()) - when) < WAIT_SECS


def _bin() -> str:
    return (os.environ.get("DONNA_WHISPER_BIN") or shutil.which("whisper-cli")
            or next((p for p in ("/opt/homebrew/bin/whisper-cli",
                                 "/usr/local/bin/whisper-cli")
                     if os.path.exists(p)), ""))


def _model() -> str:
    return os.environ.get("DONNA_WHISPER_MODEL") or MODEL


def available() -> tuple:
    """(ok, why-not): whether this Mac can transcribe."""
    if not _bin():
        return False, "whisper.cpp isn't installed (brew install whisper-cpp)"
    if not os.path.isfile(_model()):
        return False, f"the Whisper model is missing ({_model()})"
    return True, ""


def _to_wav(src: str, dst: str) -> tuple:
    tries = [["/usr/bin/afconvert", src, "-f", "WAVE", "-d", "LEI16@16000",
              "-c", "1", dst]]
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        tries.append([ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i",
                      src, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                      dst])
    err = "no audio converter"
    for cmd in tries:
        if not os.path.exists(cmd[0]):
            continue
        try:
            done = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=CONVERT_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            err = f"{os.path.basename(cmd[0])}: {e}"
            continue
        if done.returncode == 0 and _ready(dst):
            return True, ""
        err = (f"{os.path.basename(cmd[0])}: "
               + (done.stderr or done.stdout or "failed").strip()[:200])
    return False, err


def clean(text: str) -> str:
    return " ".join(_NOISE.sub(" ", text or "").split())


def transcribe(path: str) -> tuple:
    """(text, error) for one audio file. Never raises; text is "" when
    nothing could be heard (error says why, or is "" for silence)."""
    path = os.path.expanduser(str(path or ""))
    if not _ready(path):
        return "", "the audio file never finished downloading"
    ok, why = available()
    if not ok:
        return "", why
    with tempfile.TemporaryDirectory(prefix="donna-voice-") as tmp:
        wav = os.path.join(tmp, "voice.wav")
        ok, why = _to_wav(path, wav)
        if not ok:
            return "", f"couldn't convert the audio ({why})"
        cmd = [_bin(), "-m", _model(), "-f", wav, "-nt", "-np",
               "-l", "auto" if not _model().endswith(".en.bin") else "en",
               "-t", str(max(2, min(8, (os.cpu_count() or 4) // 2)))]
        t0 = time.monotonic()
        try:
            done = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=TRANSCRIBE_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            return "", f"whisper failed ({type(e).__name__})"
        if done.returncode != 0:
            return "", ("whisper failed: "
                        + (done.stderr or "").strip()[-200:])
        text = clean(done.stdout)
        log.info("voice message transcribed in %.1fs (%d chars)",
                 time.monotonic() - t0, len(text))
        return text, ""


def transcribe_message(message: dict) -> tuple:
    """(text, error) for every audio attachment of a chat row, joined."""
    heard, errors = [], []
    for a in audio_files(message):
        text, err = transcribe(a.get("path") or "")
        if text:
            heard.append(text)
        elif err:
            errors.append(err)
    return " ".join(heard), ("" if heard else "; ".join(errors))
