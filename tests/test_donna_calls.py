"""FaceTime calls: answering the right caller, a whole call through fake
audio / fake Claude (history rows, barge-in, hang-up, summary note), and
the pure helpers. Nothing real is touched: no AX, no audio devices, no
Claude, no whisper-server."""
import threading
import time
import types

import numpy as np
import pytest

import claude_agent_sdk
import claude_agent_sdk.types as sdk_types
from donna import calls, callaudio, daemon, facetime
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401


@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    for pid in ("me", "alex"):
        d.poll_person(pid)              # first look: cursor at "now"
    yield d
    d.shutdown()


# ------------------------------------------------------------ helpers
def test_speech_pieces_split_on_finished_sentences():
    pieces, rest = calls._speech_pieces("Sure. It's 3.5 miles away! And", False)
    assert pieces == ["Sure.", "It's 3.5 miles away!"]
    assert rest == "And"
    pieces, rest = calls._speech_pieces("Line one\nline two", False)
    assert pieces == ["Line one"] and rest == "line two"


def test_first_piece_breaks_at_a_comma_when_long():
    buf = ("Okay so the closest one that's still open tonight is the Thai "
           "place on State Street, and after that there's")
    pieces, rest = calls._speech_pieces(buf, True)
    assert pieces and pieces[0].endswith("State Street,")
    assert rest.startswith("and after")


def test_first_piece_is_short():
    """An 80-char first sentence took Kokoro 1.9 s; now the first piece
    stops at its first clause once past 48 chars."""
    buf = ("Two deadlines at 11:59 tonight: your PHYS 210 draft and the ENGL "
           "105 status report. Also")
    pieces, rest = calls._speech_pieces(buf, True)
    assert pieces[0] == "Two deadlines at 11:59 tonight:"
    assert pieces[1].startswith("your PHYS 210") and rest == "Also"
    # still streaming, no sentence end yet: cut at the first clause
    pieces, rest = calls._speech_pieces("Tomorrow morning: weights at 6:45, "
                                        "then", True)
    assert pieces == ["Tomorrow morning:"] and rest.startswith("weights")
    # short sentences and later pieces are left alone
    assert calls._speech_pieces("Loud and clear, Alex. Go", True) == \
        (["Loud and clear, Alex."], "Go")
    assert calls._speech_pieces("Two deadlines at 11:59 tonight: your PHYS "
                                "210 draft is due. ", False)[0] == \
        ["Two deadlines at 11:59 tonight: your PHYS 210 draft is due."]
    # no clause before 48 chars in a sentence: whole sentence
    long = "The sync job verified one hundred twenty two files out of two fifty five."
    assert calls._speech_pieces(long + " ", True)[0] == [long]
    # times and thousands don't count as clause breaks
    assert calls._speech_pieces("It's at 6:45 and costs 1,200 dollars, "
                                "which is", True)[0] == \
        ["It's at 6:45 and costs 1,200 dollars,"]


def test_caller_matching():
    m = facetime.caller_matches
    assert m("FaceTime Audio · Alex Rivera", ["Alex Rivera"], [])
    assert m("FaceTime Audio · +1 (212) 555-0102", ["Alex Rivera"],
             ["+12125550102"])
    assert m("FaceTime Audio · alex@icloud.example", [], ["Alex@iCloud.example"])
    assert not m("FaceTime Audio · Alex Riverason", ["Alex Rivera"], [])
    assert not m("FaceTime Audio · +1 (212) 555-9999", ["Alex Rivera"],
                 ["+12125550102"])


def test_speakable_strips_text_only_bits():
    assert callaudio.speakable("**Done** — see https://x.co/a 👍") == \
        "Done — see the link"


def test_segmenter_finds_utterances():
    class LoudVad:
        def __call__(self, frame):
            return 1.0 if np.abs(frame).mean() > 0.05 else 0.0
    seg = callaudio.Segmenter(LoudVad(), end_ms=320)
    quiet = np.zeros(8000, dtype=np.float32)
    loud = np.full(16000, 0.3, dtype=np.float32)
    events = []
    for part in (quiet, loud, quiet, np.full(1000, 0.3, np.float32), quiet):
        events += seg.feed(part)
    kinds = [k for k, _ in events]
    assert kinds == ["start", "utterance", "start", "noise"]
    utt = events[1][1]
    assert 16000 <= len(utt) <= 16000 + 12000


def test_barge_in_counts_only_overlap_with_donna_talking():
    """A sound that started while Donna was thinking
    cut her reply off 20 ms in. The clock now starts when she plays."""
    from donna.calls import BargeIn
    b = BargeIn(0.45)
    # caller (or a blip) started at t=0, Donna is silent: never a barge-in
    assert not b.update(0.0, False, True, True)
    assert not b.update(2.5, False, True, True)
    # she starts at t=3.0 while it is still going: not at once ...
    assert not b.update(3.0, True, True, True)
    assert not b.update(3.3, True, True, True)
    # ... only once it has overlapped her for longer than 0.45 s
    assert b.update(3.6, True, True, True)


def test_barge_in_ignores_a_blip_that_ends_or_goes_quiet():
    from donna.calls import BargeIn
    b = BargeIn(0.45)
    assert not b.update(0.0, True, True, True)
    assert not b.update(0.3, True, False, False)     # blip ended as noise
    assert not b.update(0.6, True, True, True)       # new overlap: clock reset
    assert not b.update(0.9, True, True, True)
    # still "talking" (end-of-speech hangover) but nothing voiced lately
    assert not b.update(1.2, True, True, False)
    assert b.update(1.5, True, True, True)
    # fires once, then needs a fresh 0.45 s of overlap
    assert not b.update(1.6, True, True, True)
    assert not b.update(1.8, False, True, True)


def test_voice_speaks_with_say_when_kokoro_stalls(monkeypatch):
    """Kokoro took 20 s for "One sec." on a swapped-out Mac. A warm Kokoro that misses the per-line deadline hands the line to
    `say` and stays off for the rest of the call."""
    import threading
    import numpy as np
    from donna import callaudio
    release = threading.Event()

    class SlowKokoro:
        calls = 0

        def create(self, text, **k):
            SlowKokoro.calls += 1
            if SlowKokoro.calls > 1:        # the greeting is quick
                release.wait(5)
            return np.zeros(2400, dtype=np.float32), 24000

    v = callaudio.Voice.__new__(callaudio.Voice)
    v.voice, v.speed, v.fallback = "af_heart", 1.0, "Samantha"
    v.kokoro, v.slow, v.pool, v.warm = SlowKokoro(), 0, None, False
    v.DEADLINE_BASE, v.CHARS_PER_SEC = 0.2, 1e9
    said = []
    monkeypatch.setattr(v, "_say", lambda t: (said.append(t) or
                                              (np.ones(10), 24000)))
    out, sr = v.synth("Hey Alex, it's Donna.")
    assert v.warm and not said and len(out) == 2400
    t0 = time.monotonic()
    out, sr = v.synth("One sec.")
    assert time.monotonic() - t0 < 2.0
    assert said == ["One sec."] and v.kokoro is None
    v.synth("Still on it.")                 # straight to say, no wait
    assert said == ["One sec.", "Still on it."] and SlowKokoro.calls == 2
    release.set()


def test_voice_line_queued_behind_another_keeps_kokoro(monkeypatch):
    """Review of the deadline: a "still on it" line waiting behind a long,
    healthy reply line must not count the wait and turn Kokoro off."""
    import threading
    import numpy as np
    from donna import callaudio

    class Kokoro:
        def create(self, text, **k):
            time.sleep(1.2 if len(text) > 20 else 0.05)
            return np.zeros(2400, dtype=np.float32), 24000

    v = callaudio.Voice.__new__(callaudio.Voice)
    v.voice, v.speed, v.fallback = "af_heart", 1.0, "Samantha"
    v.kokoro, v.slow, v.pool, v.warm = Kokoro(), 0, None, True
    # long line: limit 1.75 s, takes 1.2 s; "Still on it.": limit 0.8 s,
    # but waits 1.1 s behind it
    v.DEADLINE_BASE, v.CHARS_PER_SEC = 0.2, 20.0
    said = []
    monkeypatch.setattr(v, "_say", lambda t: (said.append(t) or
                                              (np.ones(10), 24000)))
    v._pace = lambda took, secs: None
    long = threading.Thread(target=v.synth,
                            args=("A long healthy reply line here.",))
    long.start()
    time.sleep(0.1)
    v.synth("Still on it.")             # queued past its limit: say
    long.join()
    assert said == ["Still on it."] and v.kokoro is not None
    out, sr = v.synth("Next line.")     # Kokoro still serves the call
    assert len(out) == 2400 and said == ["Still on it."]
    v.close()


def test_voice_first_line_has_no_deadline():
    import numpy as np
    from donna import callaudio

    class ColdKokoro:
        def create(self, text, **k):
            time.sleep(0.4)                 # model load on the first line
            return np.zeros(2400, dtype=np.float32), 24000

    v = callaudio.Voice.__new__(callaudio.Voice)
    v.voice, v.speed, v.fallback = "af_heart", 1.0, "Samantha"
    v.kokoro, v.slow, v.pool, v.warm = ColdKokoro(), 0, None, False
    v.DEADLINE_BASE, v.CHARS_PER_SEC = 0.05, 1e9
    out, sr = v.synth("Hey Alex.")
    assert len(out) == 2400 and v.kokoro is not None and v.warm


def _barge_run(speech_until: float, play_at: float = 2.0):
    """Caller voiced from 1.0 s to speech_until, Donna plays from play_at;
    32 ms frames through a real Segmenter, as the listener gets them. The
    first barge-in time after play_at, or None."""
    import numpy as np
    from donna import callaudio
    from donna.calls import BargeIn
    fs = callaudio.FRAME / callaudio.SR
    t = [0.0]
    seg = callaudio.Segmenter(lambda f: 0.9 if 1.0 <= t[0] < speech_until
                              else 0.05, end_ms=550)
    b = BargeIn(0.45)
    while t[0] < play_at + 2.0:
        seg.feed(np.zeros(callaudio.FRAME, dtype=np.float32))
        t[0] += fs
        if b.update(t[0], t[0] >= play_at, seg.talking,
                    seg.silent_ms < BargeIn.VOICED_MS):
            return t[0] - play_at
    return None


def test_barge_in_through_the_segmenter():
    assert _barge_run(2.05) is None            # stopped as she began
    assert _barge_run(2.2) is None             # a 0.2 s "mhm" over her
    assert _barge_run(2.3) is None
    took = _barge_run(4.0)                     # really talking over her
    assert took is not None and 0.45 < took < 0.6


def test_segmenter_tentative_end():
    """Whisper may start after 250 ms of quiet; its text counts only if
    nothing more was said before the real end (550 ms)."""
    import numpy as np
    from donna import callaudio
    F = callaudio.FRAME

    def run(pattern):
        probs = iter(pattern)
        seg = callaudio.Segmenter(lambda f: next(probs), end_ms=550,
                                  early_ms=250)
        ev = seg.feed(np.zeros(F * len(pattern), dtype=np.float32))
        return seg, [k for k, _ in ev], ev

    # 0.5 s talk, quiet: tentative at 7 quiet frames, utterance at 17
    seg, kinds, ev = run([0.9] * 16 + [0.0] * 20)
    assert kinds == ["start", "tentative", "utterance"]
    assert seg.tentative_holds and seg.tentative_len == len(ev[1][1])
    # a pause past 250 ms, then more speech: that guess is stale
    seg, kinds, ev = run([0.9] * 16 + [0.0] * 9 + [0.9] * 10 + [0.0] * 20)
    assert kinds == ["start", "tentative", "tentative", "utterance"]
    assert seg.tentative_holds and seg.tentative_len == len(ev[2][1])
    assert len(ev[2][1]) > len(ev[1][1])
    # cut at max_secs while still talking: no guess holds
    probs = iter([0.9] * 400)
    seg = callaudio.Segmenter(lambda f: next(probs), end_ms=550,
                              early_ms=250, max_secs=1.0)
    kinds = [k for k, _ in seg.feed(np.zeros(F * 40, dtype=np.float32))]
    assert "utterance" in kinds and not seg.tentative_holds


def test_segmenter_silent_ms():
    import numpy as np
    from donna import callaudio
    probs = iter([0.9] * 4 + [0.0] * 5)
    seg = callaudio.Segmenter(lambda f: next(probs), end_ms=700)
    seg.feed(np.zeros(callaudio.FRAME * 4, dtype=np.float32))
    assert seg.talking and seg.silent_ms == 0
    seg.feed(np.zeros(callaudio.FRAME * 5, dtype=np.float32))
    assert seg.talking and seg.silent_ms == 160


def test_segmenter_gain_lifts_quiet_speech_but_not_hiss():
    """Speech reached the VAD at -43 dBFS peaks and never crossed
    the threshold; the gain stage brings it up (capped, so hiss stays
    quiet), and Whisper gets the levelled samples."""
    class LevelVad:                      # "speech" only above a real level
        def __call__(self, frame):
            return 1.0 if np.abs(frame).max() > 0.05 else 0.0
    t = np.arange(16000) / 16000
    quiet = (0.007 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
    gap = np.zeros(16000, np.float32)
    plain = callaudio.Segmenter(LevelVad(), end_ms=320)
    assert [k for k, _ in plain.feed(np.concatenate([quiet, gap]))] == []
    seg = callaudio.Segmenter(LevelVad(), end_ms=320, gain=True)
    ev = seg.feed(np.concatenate([quiet, gap]))
    assert [k for k, _ in ev] == ["start", "utterance"]
    assert 0.1 < np.abs(ev[1][1]).max() <= 0.3 + 1e-6
    hiss = (np.random.default_rng(0).standard_normal(48000) * 10 ** (-75 / 20)
            ).astype(np.float32)
    seg = callaudio.Segmenter(LevelVad(), end_ms=320, gain=True)
    assert seg.feed(hiss) == []           # +24 dB max: hiss stays < 0.05
    loud = np.full(4000, 0.6, np.float32)  # never turned down or clipped
    assert np.allclose(seg._level(loud[:512]), 0.6)


def test_routing_sets_full_volume_for_the_call_and_restores(monkeypatch):
    """At the Mac's 81% output volume BlackHole passed a quarter of
    FaceTime's level to Donna's ear; the call runs at 100%."""
    r = callaudio.Routing()
    calls_ = []
    state = {"vol": (81, False), "out": "MacBook Pro Speakers",
             "in": "MacBook Pro Microphone"}
    monkeypatch.setattr(r, "current", lambda kind: state[kind[:3] if
                                                         kind == "output" else "in"])
    monkeypatch.setattr(r, "set", lambda kind, name: calls_.append((kind, name)))
    monkeypatch.setattr(r, "volume", lambda: state["vol"])
    monkeypatch.setattr(r, "set_volume",
                        lambda v, muted=False: calls_.append(("vol", v, muted)))
    with r:
        assert ("vol", 100, False) in calls_
        assert calls_.index(("output", callaudio.LISTEN_DEVICE)) < \
            calls_.index(("vol", 100, False))     # on the call's device
    after = calls_[calls_.index(("vol", 100, False)) + 1:]
    assert after[0] == ("vol", 81, False)          # back before the device
    assert ("output", "MacBook Pro Speakers") in after
    calls_.clear()
    state["vol"] = (100, False)                    # already right: no-op
    with r:
        pass
    assert not [c for c in calls_ if c[0] == "vol"]
    calls_.clear()
    state["vol"] = None                            # osascript failed
    with r:
        pass
    assert ("vol", 100, False) in calls_ and calls_[-1][0] != "vol"


def test_routing_volume_parses_osascript(monkeypatch):
    r = callaudio.Routing()
    monkeypatch.setattr(r, "_osa", lambda s: "81, false")
    assert r.volume() == (81, False)
    monkeypatch.setattr(r, "_osa", lambda s: "")
    assert r.volume() is None


def test_resample_lengths():
    x = np.zeros(24000, dtype=np.float32)
    assert len(callaudio.resample(x, 24000, 48000)) == 48000
    assert len(callaudio.resample(x, 48000, 16000)) == 8000


# ------------------------------------------------------------ fakes
class FakeMouth:
    def __init__(self):
        self.played = []
        self.until = 0.0

    def play(self, samples, sr):
        self.played.append(len(samples) / sr)
        self.until = max(self.until, time.monotonic()) + 0.05

    @property
    def busy(self):
        return time.monotonic() < self.until

    def stop(self):
        self.until = 0.0


class FakeAudio:
    """Serves scripted "speech" chunks: each item is (delay_s, seconds of
    loud audio); silence in between. Audio runs ~8x real time; an item
    (delay_s, secs, "idle") waits after its silence until `self.idle()`
    (e.g. Donna finished her turn) before the speech."""
    IDLE = object()

    def __init__(self, script):
        self.mouth = FakeMouth()
        self.chunks = []
        self.idle = lambda: True
        for pause, secs, *wait in script:
            self.chunks += [np.zeros(512, np.float32)] * int(pause * 31)
            if wait:
                self.chunks.append(self.IDLE)
            self.chunks += [np.full(512, 0.3, np.float32)] * int(secs * 31)
        self.chunks += [np.zeros(512, np.float32)] * 40
        self.closed = False

    def read(self, timeout=0.5):
        if self.chunks and self.chunks[0] is self.IDLE:
            time.sleep(0.02)
            if not self.idle():
                return None
            self.chunks.pop(0)
        if self.chunks:
            time.sleep(0.004)
            return self.chunks.pop(0)
        time.sleep(0.05)
        return None

    def close(self):
        self.closed = True


class FakeEar:
    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = 0

    def start(self):
        pass

    def transcribe(self, samples):
        self.calls += 1
        return self.texts.pop(0) if self.texts else ""

    def stop(self):
        pass


class FakeVoice:
    def synth(self, text):
        return np.zeros(2400, dtype=np.float32), 24000


class LoudVad:
    def __call__(self, frame):
        return 1.0 if np.abs(frame).mean() > 0.05 else 0.0


class StreamEvent:
    def __init__(self, event):
        self.event = event


class ResultMessage:
    pass


class AssistantMessage:
    def __init__(self, text):
        self.content = [TextBlock(text)]


class TextBlock:
    def __init__(self, text):
        self.text = text


class FakeClient:
    """ClaudeSDKClient stand-in: replies[i] answers the i-th real query
    (after the context primer), streamed in small deltas."""
    instances = []

    def __init__(self, options=None, replies=()):
        self.options = options
        self.queries = []
        self.replies = list(replies)
        FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        self.queries.append(prompt)

    async def interrupt(self):
        pass

    async def receive_response(self):
        if len(self.queries) == 1:          # the primer
            yield AssistantMessage("ok")
            yield ResultMessage()
            return
        text = self.replies.pop(0) if self.replies else "Mm-hm."
        if text.startswith("TOOL:"):        # a tool runs before the words
            yield StreamEvent({"type": "content_block_start",
                               "content_block": {"type": "tool_use"}})
            text = "SLOW:" + text[5:]
        if text.startswith("SLOW:"):
            import asyncio
            await asyncio.sleep(1.2)
            text = text[5:]
        for i in range(0, len(text), 7):
            yield StreamEvent({"type": "content_block_delta",
                               "delta": {"type": "text_delta",
                                         "text": text[i:i + 7]}})
        yield StreamEvent({"type": "message_stop"})
        yield ResultMessage()


@pytest.fixture
def fake_sdk(monkeypatch):
    FakeClient.instances = []
    monkeypatch.setattr(sdk_types, "StreamEvent", StreamEvent)
    monkeypatch.setattr(claude_agent_sdk, "ResultMessage", ResultMessage)
    monkeypatch.setattr(claude_agent_sdk, "AssistantMessage", AssistantMessage)
    monkeypatch.setattr(claude_agent_sdk, "TextBlock", TextBlock)

    def install(replies):
        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient",
                            lambda options=None: FakeClient(options, replies))
    return install


def _session(donna, audio, texts, **kw):
    hung = threading.Event()
    s = calls.CallSession(donna, "alex", audio_factory=lambda: audio,
                          alive=lambda: not hung.is_set(),
                          hang_up=lambda: hung.set() or True,
                          ear=FakeEar(texts), voice=FakeVoice(), vad=LoudVad(),
                          greeting="Hey Alex. What do you need?", **kw)
    return s, hung


# ------------------------------------------------------------ whole calls
def test_a_call_is_logged_in_the_chat_history_and_summarized(
        donna, fake_llm, fake_sdk):
    fake_llm.text_reply = "Alex asked what's due; Donna listed CS 340 Lab 4."
    fake_sdk(["CS 340 Lab 4 is due tomorrow. Anything else?",
              "Talk soon, Alex. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8), (1.5, 0.6, "idle")])
    s, hung = _session(donna, audio, ["What's due tomorrow?", "Nope, bye."])
    audio.idle = lambda: not s.turn_live and not audio.mouth.busy
    s.start()
    s.join(90)      # two real-time turns: ~30 s when the Mac is busy
    assert not s.is_alive() and not s.error
    assert hung.is_set() and audio.closed
    rows = donna.kb("alex").recent(20)
    said = [(r["role"], r["text"]) for r in rows]
    assert ("donna", "(call) Hey Alex. What do you need?") in said
    assert ("user", "(call) What's due tomorrow?") in said
    assert ("donna", "(call) CS 340 Lab 4 is due tomorrow. Anything else?") \
        in said
    assert ("user", "(call) Nope, bye.") in said
    assert ("donna", "(call) Talk soon, Alex.") in said
    # whisper ran once per utterance: the early (250 ms) guess was used
    assert s.ear.calls == 2
    summary = [t for r, t in said if t.startswith("(call summary)")]
    assert summary and "CS 340 Lab 4" in summary[0]
    assert "CS 340 Lab 4" in donna.kb("alex").read_note("calls")
    # Same brain: Donna's own system prompt plus the call rules, her tools.
    [client] = FakeClient.instances
    sysprompt = client.options.system_prompt
    assert "Donna Paulsen" in sysprompt and "LIVE FACETIME AUDIO CALL" \
        in sysprompt
    assert "donna" in client.options.mcp_servers
    assert "<context>" in client.queries[0]
    assert client.queries[1] == "Alex (on the call): What's due tomorrow?"
    # a reply after she finished is its own turn, not merged
    assert client.queries[2] == "Alex (on the call): Nope, bye."
    # The summary call saw the whole transcript.
    assert "Donna: CS 340 Lab 4 is due tomorrow" in fake_llm.texts[-1]["prompt"]


def test_call_rows_reach_the_next_chat_turn(donna, fake_llm, fake_sdk):
    fake_sdk(["Got it, I'll remind you at five. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8)])
    s, _ = _session(donna, audio, ["Remind me to call mom at five."])
    s.start()
    s.join(20)
    donna.io.say("alex", "wait what time did I say for that?")
    donna.poll_person("alex")
    prompt = fake_llm.runs[-1]["prompt"]
    assert "Alex: (call) Remind me to call mom at five." in prompt
    assert "(call summary)" in prompt


def test_no_dead_air_while_a_slow_turn_runs(donna, fake_llm, fake_sdk,
                                            monkeypatch):
    monkeypatch.setattr(calls, "STILL_AFTER_SECS", 0.3)
    fake_sdk(["SLOW:Found it. Bye! [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8)])
    s, hung = _session(donna, audio, ["Look up my grades."])
    s.start()
    s.join(20)
    # greeting + at least one "still on it" + the answer
    assert len(audio.mouth.played) >= 3
    said = [r["text"] for r in donna.kb("alex").recent(10)
            if r["role"] == "donna"]
    assert said[-1] == "(call) Found it. Bye!"
    assert not any(x in " ".join(said) for x in calls.STILL)


# ------------------------------------------------------------ turn merging
def test_a_pause_mid_thought_gets_one_answer(donna, fake_llm, fake_sdk):
    """A pause mid-thought ("the server already has the token, looks
    like" ... "the other one.") used to get two answers. Now she drops her first reply and
    answers the whole thing once."""
    fake_sdk(["SLOW:Let me check the server for it.",
              "Right, the server and the other one are the same machine. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8), (1.0, 0.8)])
    s, hung = _session(donna, audio, [
        "So the server already has the token, looks like", "the other one."])
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    [client] = FakeClient.instances
    first = "So the server already has the token, looks like"
    assert client.queries[1:] == [
        f"Alex (on the call): {first}",
        f"Alex (on the call, {calls.MERGED}): {first} the other one."]
    said = [r["text"] for r in donna.kb("alex").recent(20)
            if r["role"] == "donna"]
    assert not any("Let me check" in t for t in said)   # dropped, unheard
    assert "(call) Right, the server and the other one are the same machine." in said


def test_merges_chain_over_several_pauses(donna, fake_llm, fake_sdk):
    fake_sdk(["SLOW:One.", "SLOW:Two.", "Got all of it. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8), (1.0, 0.8), (1.0, 0.8, "idle")])
    s, hung = _session(donna, audio, ["So when I pause", "and keep going",
                                      "answer it all."])
    # part 3 starts while she is answering parts 1+2 (audio clock waits)
    audio.idle = lambda: s.turn_live and "keep going" in s.turn_said
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    q = FakeClient.instances[0].queries
    assert q[-1] == (f"Alex (on the call, {calls.MERGED}): So when I pause "
                     "and keep going answer it all.")
    said = [r["text"] for r in donna.kb("alex").recent(20)
            if r["role"] == "donna"]
    assert said[-1] == "(call) Got all of it." and len(said) == 2


def test_a_merge_that_was_only_noise_asks_again(donna, fake_llm, fake_sdk):
    fake_sdk(["SLOW:You have nothing today.",
              "You have CS 101 at ten thirty. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8), (1.0, 0.8)])
    s, hung = _session(donna, audio, ["What's on my calendar", ""])
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    [client] = FakeClient.instances
    assert client.queries[1:] == [
        "Alex (on the call): What's on my calendar",
        f"Alex (on the call, {calls.REASK}): What's on my calendar"]


def test_no_merge_once_a_tool_has_started(donna, fake_llm, fake_sdk):
    """A half-run tool (a text sent, a task started) isn't redone: what
    they add becomes the next turn."""
    fake_sdk(["TOOL:Sent it.", "Okay. [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8), (1.0, 0.8)])
    s, hung = _session(donna, audio, ["Text me the to-do list", "by date."])
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    [client] = FakeClient.instances
    assert client.queries[1:] == ["Alex (on the call): Text me the to-do list",
                                  "Alex (on the call): by date."]


class TalkingMouth(FakeMouth):
    """Busy for as long as the audio it was given."""
    def play(self, samples, sr):
        self.played.append(len(samples) / sr)
        self.until = max(self.until, time.monotonic()) + len(samples) / sr


class LongVoice:
    def synth(self, text):                  # 2 s a line, short greeting
        n = 2400 if text.startswith("Hey Alex") else 24000 * 2
        return np.zeros(n, dtype=np.float32), 24000


def _talking_session(donna, pause, texts):
    """She answers fast and talks 2 s a piece; their next words start
    only once she is talking (`pause` s of audio after they stopped)."""
    audio = FakeAudio([(0.3, 0.8), (pause, 4.5, "idle")])
    audio.mouth = TalkingMouth()
    s, hung = _session(donna, audio, texts)
    s.voice = LongVoice()
    audio.idle = lambda: bool(s.turn_said and any(s.turn_spoken)
                              and audio.mouth.busy)
    return s, hung, audio


def test_talking_over_her_soon_after_a_pause_merges(donna, fake_llm,
                                                    fake_sdk):
    fake_sdk(["Sure, here's the plan.", "Got it, both parts. [[hangup]]"])
    s, hung, _ = _talking_session(donna, 1.0, ["What's the plan", "for "
                                               "tomorrow morning?"])
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    q = FakeClient.instances[0].queries
    assert q[1:] == ["Alex (on the call): What's the plan",
                     f"Alex (on the call, {calls.MERGED}): What's the plan"
                     " for tomorrow morning?"]


def test_a_late_barge_in_is_its_own_turn(donna, fake_llm, fake_sdk):
    fake_sdk(["Sure, here's the plan.", "Okay, stopping. [[hangup]]"])
    s, hung, _ = _talking_session(donna, 4.0, ["What's the plan",
                                               "No, wait, stop."])
    s.start()
    s.join(60)
    assert not s.is_alive() and not s.error and hung.is_set()
    q = FakeClient.instances[0].queries
    assert q[1:] == ["Alex (on the call): What's the plan",
                     "Alex (on the call): No, wait, stop."]


def test_a_tool_start_is_counted_by_hook(donna, fake_sdk):
    """The stream event can lag behind the tool itself (Kokoro busy), so a
    PreToolUse hook counts it the moment it starts."""
    import asyncio
    fake_sdk([])
    s, _ = _session(donna, FakeAudio([]), [])
    opts = s._options()
    hooks = [h for m in opts.hooks["PreToolUse"] for h in m.hooks]
    assert s._tool_started in hooks
    s.turn_tools = 0
    assert asyncio.run(s._tool_started({"tool_name": "Bash"}, "t1", None)) \
        == {}
    assert s.turn_tools == 1
    s.turn_said, s.turn_live, s.utt_end = "hi", True, 10.0
    s.mouth = FakeMouth()
    assert not s._merge_ok(10.5, s.mouth.busy)


def test_merge_ok_rules(donna):
    s, _ = _session(donna, FakeAudio([]), [])
    s.mouth = FakeMouth()
    s.turn_said, s.utt_end, s.turn_live, s.turn_spoken = "hi", 10.0, True, []
    assert s._merge_ok(12.9, False)             # soon after they stopped
    assert s._merge_ok(30.0, False)             # she hasn't said anything
    s.turn_spoken = ["Sure, here's"]
    assert s._merge_ok(12.9, False) and not s._merge_ok(13.5, False)
    s.turn_live = False                         # she's done: a reply to her
    assert not s._merge_ok(11.0, s.mouth.busy)
    s.mouth.until = time.monotonic() + 5        # ... unless still talking
    assert s._merge_ok(11.0, s.mouth.busy)
    s.turn_tools = 1                            # a tool ran: never
    assert not s._merge_ok(11.0, s.mouth.busy)
    s.turn_tools, s.turn_said = 0, ""           # nothing to merge into
    assert not s._merge_ok(11.0, s.mouth.busy)


def test_the_other_side_hanging_up_ends_the_call(donna, fake_llm, fake_sdk):
    fake_sdk([])
    audio = FakeAudio([])
    s, hung = _session(donna, audio, [])
    hung.set()                   # alive() is False from the start
    s.start()
    s.join(20)
    assert not s.is_alive() and audio.closed
    events = [r["text"] for r in donna.kb("alex").recent(5)
              if r["role"] == "event"]
    assert any("nothing was said" in e for e in events)


# ------------------------------------------------------------ the watcher
class Started(list):
    pass


@pytest.fixture
def watcher(donna, monkeypatch):
    started = Started()

    class StubSession:
        def __init__(self, hub, pid, **kw):
            self.pid = pid

        def start(self):
            started.append(self.pid)

        def is_alive(self):
            return False
    monkeypatch.setattr(calls, "CallSession", StubSession)
    monkeypatch.setattr(facetime, "missed_since", lambda since: [])
    monkeypatch.setattr(facetime, "dark", lambda *a: False)
    w = calls.CallWatcher(donna)
    w.started = started
    w.acted = []
    monkeypatch.setattr(facetime, "accept",
                        lambda c: w.acted.append("accept") or True)
    monkeypatch.setattr(facetime, "decline",
                        lambda c: w.acted.append("decline") or True)
    from donna import ears
    monkeypatch.setattr(ears, "status", lambda *a, **k: {"ok": True,
                                                        "mic": "authorized"})
    monkeypatch.setattr(callaudio, "readiness", lambda *a, **k: [])
    monkeypatch.setattr(callaudio, "Ear", lambda *a, **k: FakeEar([]))
    monkeypatch.setattr(callaudio, "Voice", lambda *a, **k: FakeVoice())
    monkeypatch.setattr(callaudio, "Vad", lambda *a, **k: LoudVad())
    monkeypatch.setattr(calls, "route", lambda s, p=None:
                        w.acted.append("route") or "R")
    monkeypatch.setattr(calls, "unroute", lambda r, p=None:
                        w.acted.append("unroute"))
    return w


def _ring(monkeypatch, text, audio=True):
    monkeypatch.setattr(facetime, "incoming", lambda *a, **k:
                        facetime.Incoming(object(), text, audio))


def test_alexs_call_is_answered(watcher, monkeypatch):
    _ring(monkeypatch, "FaceTime Audio · Alex Rivera")
    watcher.poll()
    assert watcher.acted == ["route", "accept"]
    assert watcher.started == ["alex"]


def test_audio_goes_back_if_accept_fails(watcher, monkeypatch):
    monkeypatch.setattr(facetime, "accept", lambda c: False)
    _ring(monkeypatch, "FaceTime Audio · Alex Rivera")
    watcher.poll()
    assert watcher.acted == ["route", "unroute"] and watcher.started == []


def test_alexs_call_by_number_is_answered(watcher, monkeypatch):
    _ring(monkeypatch, "FaceTime Audio · +1 (555) 000-0002")
    watcher.poll()
    assert watcher.started == ["alex"]


def test_anyone_else_is_declined(watcher, monkeypatch):
    for who in ("FaceTime Audio · Sam Lee", "FaceTime Audio · +1 (317) "
                "555-0000", "FaceTime Audio · Alex C"):
        _ring(monkeypatch, who)
        watcher.last_card = ""
        watcher.poll()
    assert watcher.acted == ["decline"] * 3 and watcher.started == []


def test_not_ready_declines_and_texts_once(watcher, donna, monkeypatch):
    monkeypatch.setattr(callaudio, "readiness",
                        lambda *a, **k: ["the BlackHole 2ch virtual audio "
                                         "device"])
    _ring(monkeypatch, "FaceTime Audio · Alex Rivera")
    watcher.poll()
    watcher.last_card = ""
    watcher.poll()
    assert watcher.acted == ["decline", "decline"]
    texts = donna.io.texts("alex")
    assert len(texts) == 1 and "BlackHole 2ch" in texts[0]


def test_video_calls_get_a_nudge_to_call_on_audio(watcher, donna,
                                                  monkeypatch):
    _ring(monkeypatch, "FaceTime Video · Alex Rivera", audio=False)
    watcher.poll()
    assert watcher.acted == ["decline"]
    assert "FaceTime Audio" in donna.io.texts("alex")[0]


def test_switched_off_does_nothing(watcher, donna, monkeypatch):
    donna.settings.facetime_calls = False
    _ring(monkeypatch, "FaceTime Audio · Alex Rivera")
    watcher.poll()
    assert watcher.acted == []


def test_no_restart_mid_call(donna):
    donna.calls = types.SimpleNamespace(active=lambda: True)
    assert donna.idle_reason() == "on a FaceTime call"
    donna.calls = types.SimpleNamespace(active=lambda: False,
                                        shutdown=lambda: None)
    assert donna.idle_reason() == ""


def test_call_thread_starts_once_and_after_a_hot_deploy(donna, monkeypatch):
    passes = []
    monkeypatch.setattr(type(donna), "_real_messages", lambda self: True)
    monkeypatch.setattr(type(donna), "_call_pass",
                        lambda self: passes.append(1))
    donna._call_thread = None          # as after a hot deploy: no thread yet
    donna.ensure_call_thread()
    first = donna._call_thread
    donna.ensure_call_thread()
    assert donna._call_thread is first and first.is_alive()
    time.sleep(0.2)
    assert passes
    donna.stop.set()
    first.join(3)
    assert not first.is_alive()


def test_calling_back_during_an_important_reminder_hears_it(watcher, donna,
                                                           monkeypatch):
    from donna import _cap_notes as notes, escalate
    greetings = []

    class StubSession:
        def __init__(self, hub, pid, **kw):
            greetings.append(kw["greeting"])

        def start(self):
            pass

        def is_alive(self):
            return False
    monkeypatch.setattr(calls, "CallSession", StubSession)
    donna._escalator = escalate.Escalator(donna, dialer=escalate.DryRunDialer())
    r = notes.add_reminder("alex", "Submit PA3 by 11:45", "in 1 min",
                           important=True)
    notes.due_reminders("alex", now=r["due"])
    assert donna.escalator.start("alex", r)
    _ring(monkeypatch, "FaceTime Audio · Alex Rivera")
    watcher.poll()
    assert "important reminder" in greetings[0] and "Submit PA3" in greetings[0]
    assert donna.escalator.live("alex") == []
    assert notes.get_reminder("alex", r["id"])["acked"]


# ------------------------------------------------------------ playing files
def _tone_wav(tmp_path, secs=2.0, sr=44100, amp=0.3, name="clip.wav"):
    t = np.arange(int(secs * sr)) / sr
    path = tmp_path / name
    path.write_bytes(callaudio.to_wav_bytes(amp * np.sin(2 * np.pi * 440 * t),
                                            sr))
    return str(path)


@pytest.mark.parametrize("ffmpeg", [True, False])
def test_decode_audio_resamples_trims_and_normalizes(tmp_path, monkeypatch,
                                                     ffmpeg):
    if not ffmpeg:                      # the afconvert fallback
        monkeypatch.setattr(callaudio, "FFMPEG", "/nonexistent/ffmpeg")
    elif not __import__("os").path.exists(callaudio.FFMPEG):
        pytest.skip("no ffmpeg")
    path = _tone_wav(tmp_path)
    x = callaudio.decode_audio(path, 48000)
    assert x.dtype == np.float32 and abs(len(x) / 48000 - 2.0) < 0.05
    assert abs(float(np.abs(x).max()) - callaudio.PLAY_PEAK) < 0.02
    part = callaudio.decode_audio(path, 16000, start=0.5, seconds=1.0)
    assert abs(len(part) / 16000 - 1.0) < 0.05
    with pytest.raises(ValueError):
        callaudio.decode_audio(str(tmp_path / "nope.mp3"), 48000)
    with pytest.raises(ValueError):
        callaudio.decode_audio(path, 48000, start=10)


def test_play_file_queues_audio_logs_it_and_keeps_the_call_open(
        donna, tmp_path):
    s, _ = _session(donna, FakeAudio([]), [])
    s.mouth = FakeMouth()
    before = time.time()
    secs = s.play_file(_tone_wav(tmp_path, secs=3.0, name="A-B.wav"))
    assert abs(secs - 3.0) < 0.05 and s.mouth.played
    assert s.last_heard >= before + 2.9     # idle timer counts from its end
    said = [r["text"] for r in donna.kb("alex").recent(5)]
    assert "(call) [played A-B.wav into the call, 3s]" in said


def test_play_on_call_tool(donna, tmp_path, monkeypatch):
    import asyncio
    from donna import tools
    ts = {t.name: t for t in tools.build(donna, "alex")}
    path = _tone_wav(tmp_path)
    out = asyncio.run(ts["play_on_call"].handler({"path": path}))
    assert out.get("is_error") and "send_file" in out["content"][0]["text"]
    s, _ = _session(donna, FakeAudio([]), [])
    s.mouth = FakeMouth()
    monkeypatch.setattr(s, "is_alive", lambda: True)
    monkeypatch.setitem(calls.LIVE, "alex", s)
    out = asyncio.run(ts["play_on_call"].handler({"path": path,
                                                   "seconds": 1}))
    assert not out.get("is_error"), out
    assert "Playing clip.wav" in out["content"][0]["text"]
    assert abs(s.mouth.played[-1] - 1.0) < 0.05
    out = asyncio.run(ts["play_on_call"].handler(
        {"path": str(tmp_path / "missing.mp3")}))
    assert out.get("is_error") and "no such file" in out["content"][0]["text"]
    # Not Sam's call: her tools can't reach Alex's call.
    other = {t.name: t for t in tools.build(donna, "me")}
    out = asyncio.run(other["play_on_call"].handler({"path": path}))
    assert out.get("is_error")


def test_a_live_call_is_registered_and_its_prompt_knows_it_can_play(
        donna, fake_llm, fake_sdk):
    seen = {}
    fake_sdk(["Bye! [[hangup]]"])
    audio = FakeAudio([(0.3, 0.8)])
    s, _ = _session(donna, audio, ["Bye."])
    orig = s._turn

    async def spy(client, said, note=""):
        seen["live"] = calls.live_session("alex")
        await orig(client, said, note)
    s._turn = spy
    s.start()
    s.join(20)
    assert seen["live"] is s and calls.live_session("alex") is None
    sysprompt = FakeClient.instances[-1].options.system_prompt
    assert "play_on_call" in sysprompt
    assert "KNOW WHAT'S RUNNING" in sysprompt and "task_logs" in sysprompt


# ------------------------------------------------------------ lid shut
def test_a_missed_call_is_called_back_once(watcher, donna, monkeypatch):
    now = time.time()
    rows = [{"id": 16, "at": now + 1, "handle": "+15550000002"},
            {"id": 17, "at": now + 2, "handle": "+12175550143"}]
    monkeypatch.setattr(facetime, "incoming", lambda *a, **k: None)
    monkeypatch.setattr(facetime, "missed_since", lambda since: rows)
    monkeypatch.setattr(facetime, "blocker", lambda: "my Mac's lid is closed")
    backs = []
    donna._escalator = types.SimpleNamespace(
        call_now=lambda pid, why, greeting="": backs.append(
            (pid, why, greeting)) or "calling")
    watcher.poll()
    assert [b[0] for b in backs] == ["alex"]
    assert "lid is closed" in backs[0][1] and "missed your call" in backs[0][2]
    watcher.missed_checked = 0
    watcher.poll()
    assert len(backs) == 1                         # each missed call once


def test_a_ring_donna_saw_and_declined_isnt_called_back(watcher, donna,
                                                        monkeypatch):
    _ring(monkeypatch, "FaceTime Video · Alex Rivera", audio=False)
    watcher.poll()
    monkeypatch.setattr(facetime, "incoming", lambda *a, **k: None)
    monkeypatch.setattr(facetime, "missed_since", lambda since: [
        {"id": 20, "at": time.time(), "handle": "+15550000002"}])
    backs = []
    donna._escalator = types.SimpleNamespace(
        call_now=lambda *a, **k: backs.append(a) or "calling")
    watcher.missed_checked = 0
    watcher.poll()
    assert backs == []


def test_missed_since_reads_call_history(tmp_path):
    import sqlite3
    db = str(tmp_path / "ch.sqlite")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE ZCALLRECORD (Z_PK INTEGER, ZDATE REAL, "
                "ZADDRESS TEXT, ZORIGINATED INTEGER, ZANSWERED INTEGER, "
                "ZSERVICE_PROVIDER TEXT)")
    t = 1_790_000_000 - facetime.EPOCH_2001
    con.executemany("INSERT INTO ZCALLRECORD VALUES (?,?,?,?,?,?)", [
        (1, t - 100, "+15555550188", 0, 0, "com.apple.FaceTime"),   # old
        (2, t + 5, "+15555550188", 0, 0, "com.apple.FaceTime"),     # missed
        (3, t + 6, "+15555550188", 0, 1, "com.apple.FaceTime"),     # answered
        (4, t + 7, "+15555550188", 1, 0, "com.apple.FaceTime")])    # outgoing
    con.commit()
    con.close()
    got = facetime.missed_since(1_790_000_000, db=db)
    assert [g["id"] for g in got] == [2] and got[0]["handle"] == "+15555550188"


def test_dark_wake_is_read_from_pmset():
    assert facetime.dark("CPU Network")
    assert not facetime.dark("CPU Graphics Audio Network")
    assert not facetime.dark("")                   # unknown: don't guess


def test_placing_a_call_wakes_the_mac_first(monkeypatch):
    order = []
    monkeypatch.setattr(facetime, "wake", lambda *a, **k: order.append("wake"))
    monkeypatch.setattr(facetime, "keep_awake", lambda: order.append("keep"))
    monkeypatch.setattr(facetime.subprocess, "run",
                        lambda *a, **k: order.append("open"))
    monkeypatch.setattr(facetime, "app_element", lambda b: object())
    monkeypatch.setattr(facetime, "find_control",
                        lambda root, labels: ("el", "AXPress")
                        if labels == facetime.CONFIRM else (None, None))
    monkeypatch.setattr(facetime, "perform", lambda el, act: True)
    monkeypatch.setattr(facetime.time, "sleep", lambda s: None)
    assert facetime.place_call("5555550188")
    assert order[:2] == ["wake", "open"]


def test_keep_awake_runs_during_a_call(donna, monkeypatch):
    woke = []
    monkeypatch.setattr(facetime, "keep_awake", lambda: woke.append(1))
    donna.calls = types.SimpleNamespace(active=lambda: True, poll=lambda: None,
                                        shutdown=lambda: None)
    donna._escalator = types.SimpleNamespace(tick=lambda: None, ringing=None)
    donna._call_pass()
    assert woke == [1]
    donna.calls = types.SimpleNamespace(active=lambda: False,
                                        poll=lambda: None,
                                        shutdown=lambda: None)
    donna._call_pass()
    assert woke == [1]


def test_a_shut_lid_gets_one_heads_up(watcher, donna, monkeypatch):
    from donna import quiet
    monkeypatch.setattr(facetime, "incoming", lambda *a, **k: None)
    monkeypatch.setattr(facetime, "dark", lambda *a: True)
    monkeypatch.setattr(facetime, "lid_closed", lambda: True)
    monkeypatch.setattr(quiet, "in_window", lambda s, now: False)
    clock = [1_790_000_000.0]
    monkeypatch.setattr(calls.time, "time", lambda: clock[0])
    assert watcher.check_lid() == []                 # just shut: wait
    clock[0] += calls.LID_ALERT_AFTER + 61
    assert watcher.check_lid() == ["alex"]
    assert "lid is closed" in donna.io.texts("alex")[-1]
    clock[0] += 3600
    assert watcher.check_lid() == []                 # once, not every hour
    monkeypatch.setattr(facetime, "dark", lambda *a: False)
    clock[0] += 61
    assert watcher.check_lid() == []                 # opened: reset


# ------------------------------------------------- back-to-back calls
def _history(tmp_path, rows):
    import sqlite3
    db = str(tmp_path / "ch.sqlite")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS ZCALLRECORD (Z_PK INTEGER, "
                "ZDATE REAL, ZDURATION REAL, ZORIGINATED INTEGER, "
                "ZANSWERED INTEGER, ZSERVICE_PROVIDER TEXT)")
    con.executemany("INSERT INTO ZCALLRECORD VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


def test_a_second_call_right_after_the_first_is_not_over_at_once(tmp_path):
    """Call 1 connected 16:46:02 for 40.7 s, the owner
    called again and Donna answered at 16:46:51.5. Call 1's row made call 2
    'over' in 0.3 s while FaceTime stayed up for 9.4 s of silence."""
    t1 = 1796075162.0                          # 16:46:02 EST
    answered2 = t1 + 49.5
    db = _history(tmp_path, [
        (120, t1 - 15337 - facetime.EPOCH_2001, 304.5, 1, 0,
         "com.apple.FaceTime"),
        (121, t1 - facetime.EPOCH_2001, 40.7, 0, 1, "com.apple.FaceTime")])
    assert facetime.ended_since(answered2, db=db)        # the old bug
    mark = facetime.history_mark(db=db)
    assert mark == 121
    assert not facetime.ended_since(answered2, db=db, after_pk=mark)
    _history(tmp_path, [(122, answered2 + 0.4 - facetime.EPOCH_2001, 9.4,
                         0, 1, "com.apple.FaceTime")])      # call 2 ends
    assert facetime.ended_since(answered2, db=db, after_pk=mark)


def test_history_mark_without_a_database(tmp_path):
    assert facetime.history_mark(db=str(tmp_path / "missing")) == 0


def test_call_alive_only_counts_rows_after_its_mark(monkeypatch):
    seen = []
    monkeypatch.setattr(facetime, "history_mark", lambda: 121)
    monkeypatch.setattr(facetime, "ended_since",
                        lambda at, after_pk=0: seen.append(after_pk) or False)
    monkeypatch.setattr(facetime, "has_call_controls", lambda: True)
    alive = calls.CallAlive(time.time())
    assert alive() and seen == [121]


def test_a_call_left_up_after_the_session_is_hung_up(donna, fake_llm,
                                                     fake_sdk):
    fake_sdk([])
    audio = FakeAudio([])
    s, hung = _session(donna, audio, [], still_up=lambda: True)
    s._alive = lambda: False           # session thinks the call is over
    s.start()
    s.join(20)
    assert not s.is_alive() and hung.is_set() and s.hung_up


def test_a_finished_call_is_not_hung_up_twice(donna, fake_llm, fake_sdk):
    fake_sdk([])
    audio = FakeAudio([])
    ups = []
    s, hung = _session(donna, audio, [],
                       still_up=lambda: ups.append(1) or False)
    hung.set()                          # they hung up; FaceTime agrees
    s.start()
    s.join(20)
    assert ups == [1] and not s.hung_up


def test_greeting_waits_for_facetime_audio(donna, fake_llm, fake_sdk):
    fake_sdk([])
    audio = FakeAudio([])
    s, hung = _session(donna, audio, [], greet_after=0.4)
    t0 = time.monotonic()
    played = []
    audio.mouth.play = lambda x, sr: played.append(time.monotonic() - t0)
    s.greeting_audio = (np.zeros(2400, np.float32), 24000)
    s.start()
    time.sleep(1.0)
    hung.set()
    s.join(20)
    assert played and played[0] >= 0.4


class CodexClient(FakeClient):
    """Codex at its plan's usage limit: every query fails, nothing said."""

    def __init__(self, options=None):
        super().__init__(options, [])
        self.error, self.last_text = "", ""

    async def receive_response(self):
        self.error = ("codex: You’ve hit your usage limit. Upgrade to Pro "
                      "or try again at Dec 3rd, 2026 2:31 AM.")
        yield ResultMessage()


def test_a_refusing_codex_hands_the_call_to_claude(donna, fake_llm, fake_sdk,
                                                   monkeypatch):
    """The engine was pinned to Codex, Codex was at its limit for days, and
    every call turn went silent."""
    fake_sdk(["Your queue is moving. [[hangup]]"])
    from donna import codex_engine
    monkeypatch.setattr(codex_engine, "CodexClient", CodexClient)
    codex = CodexClient()
    monkeypatch.setattr(calls.CallSession, "_client",
                        lambda self: (setattr(self, "client_opts", None),
                                      codex)[1])
    audio = FakeAudio([(0.3, 0.8)])
    s, hung = _session(donna, audio, ["Is my AJAP queue moving?"])
    s.start()
    s.join(60)
    assert not s.error and hung.is_set()
    claude = [c for c in FakeClient.instances if c is not codex]
    assert len(claude) == 1
    assert "<context>" in claude[0].queries[0]
    assert claude[0].queries[1] == "Alex (on the call): Is my AJAP queue moving?"
    said = [r["text"] for r in donna.kb("alex").recent(10)
            if r["role"] == "donna"]
    assert "(call) Your queue is moving." in said


def test_codex_refusing_reads_the_engine_state(root, monkeypatch):  # noqa: F811
    from donna import engine
    now = time.time()
    assert engine.codex_refusing(now) == ""
    with engine._Locked() as st:
        st["last_codex_ok"] = now - 3600
        st["last_codex_fail"] = now - 60
        st["last_codex_error"] = "codex: You’ve hit your usage limit. Try later."
    assert "usage limit" in engine.codex_refusing(now)
    assert engine.codex_refusing(now + 3600) == ""         # no date: 30 min
    with engine._Locked() as st:
        st["last_codex_ok"] = now                          # answered since
    assert engine.codex_refusing(now) == ""
    with engine._Locked() as st:
        st["last_codex_fail"] = now + 1
        st["last_codex_error"] = "codex exit 1: network unreachable"
    assert engine.codex_refusing(now + 2) == ""            # not a limit


def test_a_deaf_call_says_where_the_audio_stopped(donna, fake_llm, fake_sdk,
                                                  caplog):
    import logging
    caplog.set_level(logging.INFO, logger="donna.calls")
    fake_sdk([])
    audio = FakeAudio([])
    s, hung = _session(donna, audio, [])
    s.started -= 30                     # a 30 s call
    s.start()
    time.sleep(0.6)
    hung.set()
    s.join(20)
    msgs = [r.getMessage() for r in caplog.records if r.name == "donna.calls"]
    assert any("listening:" in m for m in msgs)
    assert any("heard nothing (only silence reached Donna)" in m for m in msgs)


def test_a_dead_listener_is_restarted(donna, fake_llm, fake_sdk, monkeypatch):
    """An exception in the listener used to kill it silently: the call
    stayed up and Donna heard nothing for the rest of it."""
    fake_sdk(["Sure. [[hangup]]"])
    real = calls.CallSession._listen
    runs = []

    async def flaky(self, audio, events):
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("vad blew up")
        await real(self, audio, events)
    monkeypatch.setattr(calls.CallSession, "_listen", flaky)
    audio = FakeAudio([(1.5, 0.8)])
    s, hung = _session(donna, audio, ["Can you hear me?"])
    s.start()
    s.join(30)
    assert len(runs) == 2 and hung.is_set()
    said = [r["text"] for r in donna.kb("alex").recent(10)]
    assert "(call) Can you hear me?" in said and "(call) Sure." in said


def test_outgoing_calls_greet_at_once_incoming_wait(donna, monkeypatch):
    made = []

    class Stub:
        def __init__(self, hub, pid, **kw):
            made.append(kw)

        def start(self):
            pass
    monkeypatch.setattr(calls, "CallSession", Stub)
    monkeypatch.setattr(facetime, "history_mark", lambda: 0)
    w = calls.CallWatcher(donna)
    prep = {"routing": None, "ear": None, "voice": None, "vad": None,
            "shield": None, "greeting": "hi", "greeting_audio": None}
    w.start_session("alex", prep, time.time())
    w.start_session("alex", prep, time.time(), placed_at=time.time())
    assert made[0]["greet_after"] == calls.GREET_AFTER_SECS
    assert made[1]["greet_after"] == 0.0
    assert made[0]["still_up"] is facetime.has_call_controls


def test_a_failed_leftover_hang_up_is_not_counted(donna, fake_llm, fake_sdk):
    fake_sdk([])
    audio = FakeAudio([])
    s = calls.CallSession(donna, "alex", audio_factory=lambda: audio,
                          alive=lambda: False, hang_up=lambda: False,
                          still_up=lambda: True, ear=FakeEar([]),
                          voice=FakeVoice(), vad=LoudVad(), greeting="Hi.")
    s.start()
    s.join(20)
    assert not s.hung_up
