"""The audio half of a FaceTime call (calls.py drives it).

Routing (two BlackHole virtual devices, installed once by `donna call-setup`):
    FaceTime speaker -> "BlackHole 2ch"  -> Ear   (Donna hears the caller)
    Mouth            -> "BlackHole 16ch" -> FaceTime microphone
FaceTime follows the system default input/output, so for the length of a
call the defaults point at those devices (Routing), then go back.

Everything runs locally:
- Vad: Silero VAD (onnx) on 16 kHz frames; Segmenter turns it into whole
  utterances (start on speech, end after a short silence).
- Listening goes through the Donna Ears helper (ears.py), which holds the
  microphone permission.
- Ear: whisper.cpp's whisper-server with the same small.en model voice.py
  uses, kept loaded for the call (~0.3 s per utterance on Metal).
- Voice: Kokoro-82M (onnx), a natural female voice; macOS `say` fallback.
- Mouth: plays synthesized audio to the call; stop() cuts it off (barge-in).
"""
from __future__ import annotations

import io
import logging
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import wave

from . import settings as settingsmod

log = logging.getLogger("donna.callaudio")

SR = 16000                      # what VAD and Whisper want
FRAME = 512                     # Silero's frame at 16 kHz (32 ms)
LISTEN_DEVICE = "BlackHole 2ch"
SPEAK_DEVICE = "BlackHole 16ch"
SWITCHER = shutil.which("SwitchAudioSource") or \
    "/opt/homebrew/bin/SwitchAudioSource"
WHISPER_SERVER = os.environ.get("DONNA_WHISPER_SERVER") or \
    shutil.which("whisper-server") or "/opt/homebrew/bin/whisper-server"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
PLAY_PEAK = 0.8                 # played files, a touch under full scale
PLAY_MAX_SECS = 15 * 60


def models_dir() -> str:
    return os.path.join(settingsmod.data_root(), "models")


def model_path(name: str) -> str:
    return os.path.join(models_dir(), name)


# ------------------------------------------------------------ helpers
def resample(x, sr_from: int, sr_to: int):
    """Linear resampling (speech only; plenty for 16/24/48 kHz)."""
    import numpy as np
    x = np.asarray(x, dtype=np.float32)
    if sr_from == sr_to or not len(x):
        return x
    n = int(round(len(x) * sr_to / sr_from))
    if sr_to < sr_from:       # crude anti-alias: average over the step
        k = int(sr_from // sr_to)
        if k > 1:
            x = np.convolve(x, np.ones(k, dtype=np.float32) / k, mode="same")
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)),
                     x).astype(np.float32)


def to_wav_bytes(x, sr: int = SR) -> bytes:
    import numpy as np
    pcm = (np.clip(np.asarray(x, dtype=np.float32), -1, 1) * 32767
           ).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


def read_wav(path: str):
    """(float32 mono samples, sample rate) from a 16-bit PCM wav."""
    import numpy as np
    with wave.open(path, "rb") as w:
        sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
        raw = w.readframes(n)
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def decode_audio(path: str, sr: int, start: float = 0.0,
                 seconds: float = None):
    """Any audio/video file -> float32 mono samples at `sr`, peak
    normalized to PLAY_PEAK (music is mastered louder than her voice).
    ffmpeg, else macOS afconvert. Raises ValueError with a plain reason."""
    import numpy as np
    path = os.path.abspath(os.path.expanduser(str(path or "")))
    if not os.path.isfile(path):
        raise ValueError(f"no such file: {path}")
    start = max(0.0, float(start or 0))
    secs = min(float(seconds), PLAY_MAX_SECS) if seconds else PLAY_MAX_SECS
    if os.path.exists(FFMPEG):
        cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{start:.3f}",
               "-t", f"{secs:.3f}", "-i", path, "-vn", "-ac", "1",
               "-ar", str(int(sr)), "-f", "f32le", "-"]
        done = subprocess.run(cmd, capture_output=True, timeout=120)
        if done.returncode != 0:
            raise ValueError("couldn't decode it: " + done.stderr.decode(
                "utf-8", "replace").strip()[-300:])
        x = np.frombuffer(done.stdout, dtype="<f4").astype(np.float32)
    else:
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "a.wav")
            done = subprocess.run(["afconvert", "-f", "WAVE", "-d",
                                   f"LEI16@{int(sr)}", "-c", "1", path, out],
                                  capture_output=True, text=True, timeout=120)
            if done.returncode != 0:
                raise ValueError("couldn't decode it: "
                                 + (done.stderr or done.stdout).strip()[-300:])
            x, got = read_wav(out)
        x = resample(x, got, sr)
        a = int(start * sr)
        x = x[a:a + int(secs * sr)]
    if not len(x):
        raise ValueError("no audio in it (or start is past the end)")
    peak = float(np.max(np.abs(x)))
    if peak > 1e-4:
        x = x * (PLAY_PEAK / peak)
    return x.astype(np.float32)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------ devices
def find_device(name: str, kind: str):
    """sounddevice index of the device whose name contains `name` with
    input (kind="input") or output channels; None if absent."""
    try:
        import sounddevice as sd
        devs = sd.query_devices()
    except Exception as e:
        log.info("no audio device list: %s", e)
        return None
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for i, d in enumerate(devs):
        if name.lower() in d["name"].lower() and d[key] > 0:
            return i
    return None


def readiness(listen: str = LISTEN_DEVICE, speak: str = SPEAK_DEVICE,
              ears_status: dict = None) -> list:
    """What still keeps Donna from taking a call ([] = ready). The
    microphone permission belongs to the Donna Ears helper (ears.py)."""
    missing = []
    try:
        import numpy  # noqa: F401
        import sounddevice  # noqa: F401
    except Exception as e:
        return [f"audio packages missing ({e})"]
    if find_device(listen, "input") is None:
        missing.append(f"the {listen} virtual audio device")
    if find_device(speak, "output") is None:
        missing.append(f"the {speak} virtual audio device")
    st = ears_status or {}
    if not st.get("ok"):
        missing.append("the Donna Ears helper (" + str(st.get("error") or
                                                   "not running") + ")")
    elif st.get("mic") != "authorized":
        missing.append("microphone permission for Donna Ears (it's "
                       + str(st.get("mic")) + ")")
    if not os.path.exists(WHISPER_SERVER):
        missing.append("whisper-server (brew install whisper-cpp)")
    for m in ("ggml-small.en.bin", "silero_vad.onnx"):
        if not os.path.exists(model_path(m)):
            missing.append(f"model {m}")
    if not os.path.exists(SWITCHER):
        missing.append("SwitchAudioSource (brew install switchaudio-osx)")
    return missing


class Routing:
    """Point the system default input/output at the call devices; restore
    whatever was there before on exit."""

    def __init__(self, listen: str = LISTEN_DEVICE, speak: str = SPEAK_DEVICE):
        self.listen, self.speak = listen, speak
        self.saved = {}

    @staticmethod
    def _run(*args) -> str:
        try:
            done = subprocess.run([SWITCHER, *args], capture_output=True,
                                  text=True, timeout=5)
            return done.stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("SwitchAudioSource %s failed: %s", args, e)
            return ""

    def current(self, kind: str) -> str:
        return self._run("-c", "-t", kind)

    def set(self, kind: str, name: str) -> None:
        self._run("-t", kind, "-s", name)

    @staticmethod
    def _osa(script: str) -> str:
        try:
            return subprocess.run(["osascript", "-e", script],
                                  capture_output=True, text=True,
                                  timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("osascript %r failed: %s", script, e)
            return ""

    def volume(self) -> tuple:
        """(output volume 0-100, muted) of the default output, or None."""
        out = self._osa("get {output volume, output muted} of "
                        "(get volume settings)")
        try:
            vol, muted = [x.strip() for x in out.split(",")]
            return int(vol), muted == "true"
        except ValueError:
            return None

    def set_volume(self, vol: int, muted: bool = False) -> None:
        self._osa(f"set volume output volume {int(vol)} "
                  f"{'with' if muted else 'without'} output muted")

    def __enter__(self):
        for kind in ("output", "input"):
            self.saved[kind] = self.current(kind)
        # FaceTime's speaker -> what Donna listens to; Donna's voice -> its mic
        self.set("output", self.listen)
        self.set("input", self.speak)
        # The output volume scales what reaches Donna's ear: at the Mac's
        # 81% BlackHole passed a quarter of FaceTime's level (-12 dB; quiet
        # speakerphone speech never reached the VAD threshold).
        self.saved_volume = self.volume()
        if self.saved_volume != (100, False):
            self.set_volume(100)
        log.info("audio routed to the call (was %s, volume %s)", self.saved,
                 self.saved_volume)
        return self

    def __exit__(self, *exc):
        sv = getattr(self, "saved_volume", None)
        if sv and sv != (100, False):
            self.set_volume(*sv)
        for kind, name in self.saved.items():
            if name:
                self.set(kind, name)
        log.info("audio routing restored")
        return False


class CpuShield:
    """During a call, other CPU-heavy work of this user (e.g. a task's video
    renders) runs under macOS background policy, i.e. on the efficiency
    cores, so the voice and speech models keep up in real time. Only what
    this shield throttled is restored afterwards (taskpolicy -B)."""

    KEEP = ("donna-ears", "whisper-server", "coreaudiod", "avconferenced",
            "callservicesd", "FaceTime", "NotificationCenter", "WindowServer",
            "claude", "Messages", "imagent", "identityservicesd", "say",
            "SwitchAudioSource", "launchd", "loginwindow", "Dock", "Finder")

    def __init__(self, min_cpu: float = 30.0):
        self.min_cpu = min_cpu
        self.throttled = set()
        self.me = os.getpid()
        self.uid = os.getuid()

    def _rows(self) -> list:
        try:
            out = subprocess.run(["ps", "-Ao", "pid=,ppid=,uid=,pcpu=,comm="],
                                 capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        rows = []
        for line in out.splitlines():
            parts = line.split(None, 4)
            if len(parts) == 5:
                try:
                    rows.append((int(parts[0]), int(parts[1]), int(parts[2]),
                                 float(parts[3]), parts[4]))
                except ValueError:
                    pass
        return rows

    def scan(self) -> int:
        """Throttle what's hogging the CPU now; how many new."""
        rows = self._rows()
        kids = {}
        for pid, ppid, *_ in rows:
            kids.setdefault(ppid, []).append(pid)
        mine, todo = set(), [self.me]
        while todo:                          # this process and its children
            p = todo.pop()
            if p not in mine:
                mine.add(p)
                todo += kids.get(p, [])
        new = 0
        for pid, _pp, uid, cpu, comm in rows:
            name = os.path.basename(comm)
            if uid != self.uid or cpu < self.min_cpu or pid in mine or \
                    pid in self.throttled or \
                    any(k.lower() in name.lower() for k in self.KEEP):
                continue
            if subprocess.run(["taskpolicy", "-b", "-p", str(pid)],
                              capture_output=True).returncode == 0:
                self.throttled.add(pid)
                new += 1
        if new:
            log.info("call: %d busy processes moved to the efficiency cores",
                     new)
        return new

    def restore(self) -> None:
        for pid in self.throttled:
            subprocess.run(["taskpolicy", "-B", "-p", str(pid)],
                           capture_output=True)
        if self.throttled:
            log.info("call over: %d processes back to normal priority",
                     len(self.throttled))
        self.throttled = set()


# ------------------------------------------------------------ listening
class Vad:
    """Silero VAD v5 (onnx): speech probability per 512-sample frame."""

    def __init__(self, path: str = None):
        import numpy as np
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = opts.intra_op_num_threads = 1
        self.sess = ort.InferenceSession(path or model_path("silero_vad.onnx"),
                                         sess_options=opts,
                                         providers=["CPUExecutionProvider"])
        self.np = np
        self.reset()

    def reset(self):
        np = self.np
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, 64), dtype=np.float32)

    def __call__(self, frame) -> float:
        np = self.np
        x = np.asarray(frame, dtype=np.float32).reshape(1, -1)
        x = np.concatenate([self.context, x], axis=1)
        out, self.state = self.sess.run(None, {
            "input": x, "state": self.state,
            "sr": np.array(SR, dtype=np.int64)})
        self.context = x[:, -64:]
        return float(out[0][0])


class Segmenter:
    """Frames in, utterances out. feed() returns a list of events:
    ("start", None) when speech begins, ("utterance", samples) when it
    ends (silence of end_ms), and cuts at max_secs. With early_ms, also
    ("tentative", samples) after that much silence, so the caller can
    start transcribing before the end is certain; `tentative_holds` then
    says whether the utterance that followed added no speech to it."""

    def __init__(self, vad, threshold: float = 0.5, end_ms: int = 700,
                 min_ms: int = 250, pre_ms: int = 300, max_secs: float = 30.0,
                 gain: bool = False, early_ms: int = 0):
        self.vad = vad
        self.threshold = threshold
        self.gain = gain                # level quiet call audio (_level)
        self.env = 0.0
        self.end_frames = max(1, int(end_ms / 32))
        self.min_frames = max(1, int(min_ms / 32))
        self.pre_frames = max(0, int(pre_ms / 32))
        self.max_frames = int(max_secs * SR / FRAME)
        self.buf = None
        self.pending = None
        self.max_p = 0.0                # loudest speech probability seen
        self.early_frames = int(early_ms / 32) if early_ms else 0
        self.tentative_len = 0          # samples in the last tentative
        self.tentative_holds = False
        self.reset()

    def reset(self):
        import numpy as np
        self.np = np
        self.pre = []
        self.speech = []
        self.voiced = 0
        self.silent = 0
        self.talking = False
        self.spoken = 0
        self.fresh = True               # speech since the last tentative
        self.pending = np.zeros(0, dtype=np.float32)

    @property
    def silent_ms(self) -> float:
        """How long the current utterance has been quiet (0 = voiced now)."""
        return self.silent * FRAME * 1000 / SR

    def feed(self, samples) -> list:
        np = self.np
        self.pending = np.concatenate(
            [self.pending, np.asarray(samples, dtype=np.float32)])
        events = []
        while len(self.pending) >= FRAME:
            frame, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            events += self._frame(frame)
        return events

    # Automatic gain: a peak follower with instant attack and ~3 s release
    # brings quiet speech (a phone on speaker: peaks -43 dBFS,
    # Silero <= 0.57) up to a level the VAD and Whisper handle; capped so
    # room hiss stays hiss.
    GAIN_TARGET = 0.3
    GAIN_MAX = 16.0                     # +24 dB
    GAIN_DECAY = 0.99                   # per 32 ms frame

    def _level(self, frame):
        np = self.np
        self.env = max(float(np.abs(frame).max()), self.env * self.GAIN_DECAY)
        g = min(self.GAIN_MAX, self.GAIN_TARGET / max(self.env, 1e-6))
        if g <= 1.0:
            return frame
        return np.clip(frame * g, -1.0, 1.0).astype(np.float32)

    def _frame(self, frame) -> list:
        if self.gain:
            frame = self._level(frame)
        p = self.vad(frame)
        self.max_p = max(self.max_p, p)
        speech = p >= self.threshold
        if not self.talking:
            self.pre.append(frame)
            if speech:
                self.voiced += 1
                if self.voiced >= 2:           # 64 ms of speech: it's real
                    self.talking = True
                    self.spoken = 2
                    self.speech = self.pre[-(self.pre_frames + 2):]
                    self.pre = []
                    self.silent = 0
                    self.fresh = True
                    return [("start", None)]
            else:
                self.voiced = 0
            self.pre = self.pre[-(self.pre_frames + 2):]
            return []
        self.speech.append(frame)
        self.silent = 0 if speech else self.silent + 1
        self.spoken += 1 if speech else 0
        out = []
        if speech:
            self.fresh = True
        elif self.early_frames and self.silent == self.early_frames and \
                self.early_frames < self.end_frames and \
                self.spoken >= self.min_frames:
            x = self.np.concatenate(self.speech)
            self.fresh, self.tentative_len = False, len(x)
            out.append(("tentative", x))
        if self.silent >= self.end_frames or len(self.speech) >= self.max_frames:
            frames = self.speech
            self.tentative_holds = not self.fresh and \
                self.silent >= self.end_frames
            self.talking, self.speech, self.voiced, self.silent = \
                False, [], 0, 0
            if self.spoken < self.min_frames:
                return out + [("noise", None)]
            return out + [("utterance", self.np.concatenate(frames))]
        return out


class Ear:
    """whisper-server kept loaded for the call; transcribe(samples)."""

    def __init__(self, model: str = None, threads: int = 6):
        self.model = model or model_path("ggml-small.en.bin")
        self.threads = threads
        self.proc = None
        self.port = 0

    def start(self, wait: float = 20.0) -> None:
        import requests
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [WHISPER_SERVER, "-m", self.model, "--host", "127.0.0.1",
             "--port", str(self.port), "-t", str(self.threads), "-l", "en",
             "-nt"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("whisper-server exited")
            try:
                requests.get(f"http://127.0.0.1:{self.port}/", timeout=1)
                return
            except requests.RequestException:
                time.sleep(0.2)
        raise RuntimeError("whisper-server did not start")

    def transcribe(self, samples) -> str:
        import requests
        from . import voice
        r = requests.post(
            f"http://127.0.0.1:{self.port}/inference",
            files={"file": ("u.wav", to_wav_bytes(samples), "audio/wav")},
            data={"response_format": "text", "temperature": "0.0"},
            timeout=30)
        r.raise_for_status()
        return voice.clean(r.text)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


# ------------------------------------------------------------ speaking
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")
_URL = re.compile(r"https?://\S+|www\.\S+")


def speakable(text: str) -> str:
    """Text as it should be read aloud: no markdown, links or emoji."""
    t = str(text or "")
    t = _URL.sub("the link", t)
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)
    t = _EMOJI.sub("", t)
    t = t.replace("&", " and ").replace(" w/ ", " with ")
    return " ".join(t.split())


class Voice:
    """Kokoro TTS (float32 samples at 24 kHz); `say` if Kokoro fails."""

    # A line Kokoro hasn't finished by then is spoken by `say` instead: with
    # the swap full and load 10 Kokoro once took 20.3 s for "One sec."
    # and the caller sat in 20 s of silence. Roughly 2.5 s + the line's own
    # length (about 15 characters per spoken second). The first line (the
    # greeting, rendered while it rings) loads the model and has no limit.
    DEADLINE_BASE = 2.5
    CHARS_PER_SEC = 15.0

    def __init__(self, voice: str = "af_heart", speed: float = 1.05,
                 fallback: str = "Samantha"):
        self.voice, self.speed, self.fallback = voice, speed, fallback
        self.kokoro = None
        self.slow = 0
        self.pool = None
        self.warm = False
        try:
            from kokoro_onnx import Kokoro
            self.kokoro = Kokoro(model_path("kokoro-v1.0.onnx"),
                                 model_path("voices-v1.0.bin"))
        except Exception as e:
            log.warning("Kokoro unavailable, using say: %s", e)

    def synth(self, text: str):
        text = speakable(text)
        if not text:
            return None, 24000
        kokoro = self.kokoro
        if kokoro is not None:
            import concurrent.futures as cf
            if self.pool is None:       # one worker: Kokoro runs one at a time
                self.pool = cf.ThreadPoolExecutor(1, "kokoro")
            limit = self.DEADLINE_BASE + len(text) / self.CHARS_PER_SEC \
                if self.warm else None
            started = []

            def run():
                started.append(time.monotonic())
                return kokoro.create(text, voice=self.voice,
                                     speed=self.speed, lang="en-us")
            job = self.pool.submit(run)
            try:
                try:
                    out = job.result(timeout=limit)
                except cf.TimeoutError:
                    if job.cancel():    # only queued behind another line
                        return self._say(text)
                    # running: the limit counts from when Kokoro started it
                    left = started[0] + limit - time.monotonic()
                    out = job.result(timeout=max(0.0, left))
                self.warm = True
                self._pace(time.monotonic() - started[0],
                           len(out[0]) / out[1])
                return out
            except cf.TimeoutError:
                log.warning("Kokoro took over %.1fs for one line; switching "
                            "to %s for the rest of the call", limit,
                            self.fallback)
                self.kokoro = None
            except Exception as e:
                log.warning("Kokoro failed (%s); using say", e)
        return self._say(text)

    def close(self) -> None:
        """Drop queued Kokoro lines once the call is over."""
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)

    def _pace(self, took: float, secs: float) -> None:
        """Kokoro slower than real time (the Mac is busy) twice in a row:
        the rest of the call uses `say`, which keeps up."""
        self.slow = self.slow + 1 if took > max(0.8, secs * 0.9) else 0
        if self.slow >= 2:
            log.warning("Kokoro can't keep up (%.1fs for %.1fs of speech); "
                        "switching to %s", took, secs, self.fallback)
            self.kokoro = None

    def _say(self, text: str):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "s.wav")
            subprocess.run(["say", "-v", self.fallback, "-o", out,
                            "--file-format=WAVE", "--data-format=LEI16@24000",
                            text], capture_output=True, timeout=60)
            return read_wav(out)


class Mouth:
    """A playback queue on the call's output device. play() queues audio;
    stop() drops everything queued or playing (barge-in)."""

    def __init__(self, device, rate: int = None):
        import numpy as np
        import sounddevice as sd
        self.np = np
        info = sd.query_devices(device)
        self.rate = int(rate or info["default_samplerate"] or 48000)
        self.channels = max(1, min(2, int(info["max_output_channels"])))
        self.lock = threading.Lock()
        self.buf = np.zeros(0, dtype=np.float32)
        self.stream = sd.OutputStream(device=device, samplerate=self.rate,
                                      channels=self.channels, dtype="float32",
                                      callback=self._cb, blocksize=0)
        self.stream.start()

    def _cb(self, out, frames, _time, _status):
        np = self.np
        with self.lock:
            n = min(frames, len(self.buf))
            chunk, self.buf = self.buf[:n], self.buf[n:]
        out.fill(0)
        if n:
            out[:n, :] = chunk[:, None]

    def play(self, samples, sr: int) -> float:
        """Queue it; seconds of audio queued."""
        x = resample(samples, sr, self.rate)
        with self.lock:
            self.buf = self.np.concatenate([self.buf, x])
        return len(x) / self.rate

    @property
    def busy(self) -> bool:
        with self.lock:
            return len(self.buf) > 0

    def remaining(self) -> float:
        with self.lock:
            return len(self.buf) / self.rate

    def stop(self) -> None:
        with self.lock:
            self.buf = self.buf[:0]

    def close(self) -> None:
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass


class Mic:
    """Input stream on a device -> a queue of 16 kHz mono float32 chunks.
    Only for processes that hold microphone permission themselves; live
    calls listen through the Donna Ears helper (ears.Stream) instead."""

    def __init__(self, device):
        import sounddevice as sd
        info = sd.query_devices(device)
        self.rate = int(info["default_samplerate"] or 48000)
        self.q = queue.Queue(maxsize=2000)
        self.stream = sd.InputStream(device=device, samplerate=self.rate,
                                     channels=min(2, info["max_input_channels"]),
                                     dtype="float32", callback=self._cb,
                                     blocksize=int(self.rate * 0.032))
        self.stream.start()

    def _cb(self, indata, _frames, _time, _status):
        x = indata.mean(axis=1) if indata.shape[1] > 1 else indata[:, 0]
        try:
            self.q.put_nowait(resample(x.copy(), self.rate, SR))
        except queue.Full:
            pass

    def read(self, timeout: float = 0.5):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass
