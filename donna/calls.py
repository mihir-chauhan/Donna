"""FaceTime audio calls with Donna.

CallWatcher (polled by the daemon's donna-calls thread) spots a ringing
FaceTime call, answers it when it's from someone in settings.call_people
(default: the owner in people.json) and the audio setup is ready, and declines everyone else.

CallSession is one call: listen (Donna Ears -> VAD -> whisper-server), think
(one warm Claude session with Donna's own system prompt, context and tools,
streamed), speak (Kokoro, sentence by sentence, cut off when they talk over
her). Every turn goes into the same history the texts use, as
"(call) ..." rows, and at hang-up a short summary lands in the history and
in the "calls" note, so a later text about the call makes sense to her.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import threading
import time
import uuid

from . import callaudio, facetime, persons

log = logging.getLogger("donna.calls")

TAG = "(call) "
HANGUP = "[[hangup]]"
GREETINGS = ["Hey {name}. What do you need?", "Hi {name}, it's Donna.",
             "Donna here. Go ahead, {name}.", "Hey {name}. I'm listening."]
FILLER = ["One sec.", "Give me a second.", "Hang on, checking."]
STILL = ["Still on it.", "Almost there.", "Bear with me, still checking."]
STILL_AFTER_SECS = 9.0
EARLY_MS = 250          # quiet before whisper starts on a tentative end
# FaceTime's audio starts ~0.9 s after Accept is pressed (log: answered
# 16:46:01.66, avconferenced running 16:46:02.51); a greeting
# played at once loses its first words.
GREET_AFTER_SECS = 1.2
NOISE = {"", "you", "thank you.", "thanks.", "bye.", ".", "uh", "um", "hmm"}
# Turn merging: a pause mid-thought ends an utterance (0.55 s), so
# "the server already has the token, looks like" ... "the other one."
# got two answers. When they start talking
# again within MERGE_SECS of stopping, or before she has said anything,
# her reply is dropped and the combined words get one fresh answer.
MERGE_SECS = 3.0
MERGE_VOICED_SECS = 0.3     # of new speech while she's quiet before it counts
MERGED = ("kept talking after a short pause; this is their whole message. "
          "Your reply to the first part was cut off and they didn't hear "
          "the rest of it: answer the whole message fresh, don't continue "
          "or repeat the cut-off reply. If it already ran a tool, check "
          "before repeating any action")
REASK = ("your reply was cut off by a noise before they heard it; answer "
         "it again. If it already ran a tool, check before repeating any "
         "action")

CALL_NOTE = """

RIGHT NOW: A LIVE FACETIME AUDIO CALL
{name} called you on FaceTime Audio and you picked up. Everything you write
is spoken aloud to them immediately, in your voice, so this overrides the
texting rules above:
- Talk like Donna on the phone: short, warm, quick, confident. Usually one
  to three sentences, and put the answer in the first few words. No lists, markdown, links, emoji or file paths; say
  numbers, dates and times the way a person says them.
- What they say reaches you as speech-to-text: guess through small
  transcription errors instead of asking about them.
- Your tools work as usual. Before a tool call, say a few words first
  ("Let me check.") so there's no dead air. Anything that takes more than a
  few seconds (a big search, a document, an application): start it as a
  background task and tell them you'll text when it's done.
- If something is better read than heard (a link, an address, a list),
  text it to them with text_now and say you did.
- You CAN play audio into this call. When they want to hear something (a
  song, a mix, a recording, a project's clips), find the file (ls the
  project's folder) and call play_on_call with its path: say one short
  line first ("Here's the DJ's version."), then play it. Several files
  play one after another; talking over a clip stops it. Never say you
  can't play audio on a call.
- When they ask how something's going (a project, a site, a task), check
  it with your tools right now (WHAT YOUR TASKS ARE DOING, task_log,
  task_status, its folder, ps, logs, git) and give specifics; never ask
  them for details you can look up. Technical, under-the-hood talk is
  welcome: name the real commands, files, errors and numbers, just said
  the way an engineer would say them out loud. Task activity refreshes
  on every turn of the call.
- Never reply with {silent} on a call; always say something.
- When they say goodbye (or clearly want to end the call), say a short
  goodbye and end your reply with {hangup} to hang up.
- This call is being written into your chat history with them, so later
  texts can refer back to it."""

SUMMARY_SYSTEM = ("You write Donna's memory notes. Summarize a phone call "
                  "between Donna (an assistant) and {name} in 1-3 plain "
                  "sentences: what was discussed, anything decided, "
                  "promised or to follow up. No preamble.")


# person_id -> the CallSession that's live right now (for play_on_call).
LIVE = {}


def live_session(person_id: str):
    sess = LIVE.get(person_id)
    return sess if sess is not None and sess.is_alive() and \
        not sess.ended else None


_END = re.compile(r"[.!?…]+[\"')\]]*\s+|\n+")


_CLAUSE = re.compile(r"[,;:]\s+|\s+[—–-]\s+")
FIRST_MAX = 48          # chars: a longer first piece is split at a clause


def _clause_cut(text: str, lo: int = 12, hi: int = FIRST_MAX):
    """Index just after the first clause break between lo and hi, else 0."""
    for m in _CLAUSE.finditer(text):
        if m.start() >= hi:
            break
        if m.start() >= lo:
            return m.end()
    return 0


def _speech_pieces(buf: str, first: bool) -> tuple:
    """Split finished sentences off streamed text: (pieces, rest). A
    sentence is done once whitespace follows its end mark. The first piece
    of a reply also breaks at its first clause (a comma, colon, dash) once
    it's long: Kokoro takes ~25 ms a character on this Mac, so a short
    first piece starts her talking sooner (1.9 s to voice an
    80-character first sentence)."""
    pieces = []
    while True:
        m = _END.search(buf)
        if not m:
            break
        piece, buf = buf[:m.end()].strip(), buf[m.end():]
        if piece:
            pieces.append(piece)
    if first and pieces and len(pieces[0]) > FIRST_MAX:
        i = _clause_cut(pieces[0])
        if i:
            pieces[0:1] = [pieces[0][:i].strip(), pieces[0][i:].strip()]
    elif first and not pieces and len(buf) > 24:
        i = _clause_cut(buf)
        if not i and len(buf) > 60:
            j = buf.rfind(", ", 0, 120)
            i = j + 2 if j > 20 else 0
        if i:
            pieces.append(buf[:i].strip())
            buf = buf[i:]
    return pieces, buf


def _fmt_secs(secs: float) -> str:
    secs = int(max(0, secs))
    m, s = divmod(secs, 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


# ------------------------------------------------------------ audio I/O
class LiveAudio:
    """The real call: system audio routed to the BlackHole devices, Donna
    Ears streaming what FaceTime plays, Mouth playing into FaceTime's mic."""

    def __init__(self, settings, state_path: str = None, routing=None):
        from . import ears
        self.state_path = state_path
        self.routing = routing or route(settings, state_path)
        try:
            self.ears = ears.Stream(settings.call_listen_device,
                                    callaudio.SR)
            self.mouth = callaudio.Mouth(callaudio.find_device(
                settings.call_speak_device, "output"))
        except Exception:
            self.close()
            raise

    def read(self, timeout: float = 0.5):
        return self.ears.read(timeout)

    def close(self) -> None:
        for part in ("ears", "mouth"):
            obj = getattr(self, part, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception as e:
                    log.info("closing %s: %s", part, e)
        unroute(self.routing, self.state_path)


def route(settings, state_path: str = None):
    """Point the system audio at the call devices (before answering, so
    FaceTime opens them); remember the old ones in state_path in case
    Donna dies mid-call."""
    r = callaudio.Routing(settings.call_listen_device,
                          settings.call_speak_device)
    r.__enter__()
    if state_path:
        try:
            with open(state_path, "w") as fh:
                json.dump(r.saved, fh)
        except OSError:
            pass
    return r


def unroute(r, state_path: str = None) -> None:
    r.__exit__(None, None, None)
    if state_path:
        try:
            os.remove(state_path)
        except OSError:
            pass


def restore_routing(state_path: str) -> bool:
    """After a crash mid-call: put the system audio devices back."""
    try:
        with open(state_path) as fh:
            saved = json.load(fh) or {}
    except (OSError, ValueError):
        return False
    r = callaudio.Routing()
    for kind, name in saved.items():
        if name:
            r.set(kind, name)
    try:
        os.remove(state_path)
    except OSError:
        pass
    log.info("restored audio routing left by an interrupted call: %s", saved)
    return True


# ------------------------------------------------------------ one call
class BargeIn:
    """Talking over Donna stops her. Only speech that overlaps her playing
    counts, timed from when the overlap began: the old timer ran
    from when the caller started (or a noise blip, lifted by the call gain,
    started) during her ~2.5 s of thinking, so her reply was cut off 20 ms
    in. It must still be voiced at the moment it fires."""
    VOICED_MS = 100                     # a voiced frame this recently (QA:
    # at 300 a 0.2 s "mhm" over her still stopped her; audio comes in 32 ms)

    def __init__(self, secs: float):
        self.secs = secs
        self.since = 0.0

    def update(self, now: float, playing: bool, talking: bool,
               voiced: bool) -> bool:
        if not (playing and talking):
            self.since = 0.0
            return False
        if not self.since:
            self.since = now
        if now - self.since > self.secs and voiced:
            self.since = 0.0
            return True
        return False


class CallSession(threading.Thread):
    """One call, start to finish, on its own thread and event loop.

    `audio` has read(timeout) -> 16 kHz float32 chunk | None, a `mouth`
    (play/stop/busy/remaining) and close(). `alive()` says whether the call
    is still up; `hang_up()` ends it from this side. Tests pass fakes."""

    def __init__(self, hub, person_id: str, audio_factory, alive=None,
                 hang_up=None, ear=None, voice=None, vad=None,
                 greeting: str = None, shield=None, greeting_audio=None,
                 reason: str = "", still_up=None, greet_after: float = 0.0):
        super().__init__(name=f"donna-call-{person_id}", daemon=True)
        self.hub = hub
        self.person_id = person_id
        self.person = persons.get(person_id)
        self.audio_factory = audio_factory
        self._alive = alive or (lambda: True)
        self._hang_up = hang_up or (lambda: False)
        self._still_up = still_up or (lambda: False)
        self.greet_after = greet_after
        self.ear, self.voice, self.vad = ear, voice, vad
        self.greeting = greeting
        self.shield = shield
        self.greeting_audio = greeting_audio
        self.reason = reason        # Donna called them (why), not they her
        self.heard_at = 0.0            # when their last utterance ended
        self.stt_secs = 0.0            # whisper time for it
        self.call_id = uuid.uuid4().hex[:8]
        self.stop_event = threading.Event()
        self.started = time.time()
        self.ended = 0.0
        self.transcript = []            # [(ts, who, text)]
        self.error = ""
        self.summary = ""
        self.barged = False
        self.last_heard = time.time()
        self.last_voice = time.monotonic()
        self.end_secs = hub.settings.call_end_silence_ms / 1000.0
        self.want_hangup = False
        self.hung_up = False
        self.activity = ""              # task digest she last saw
        self.client_opts = None
        self.turn_tools = 0             # tool calls started this turn
        self.turn_said = ""             # what the current/last turn answers
        self.turn_live = False
        self.turn_spoken = []           # its pieces spoken so far
        self.utt_end = 0.0              # audio clock: their last words ended
        self.merge_base = ""            # they kept going: their words so far
        self.merge_at = 0.0
        self.merge_reask = False        # dropped before she said anything
        # What the listener got (logged at the end: where a call went deaf).
        self.ear_stats = {"secs": 0.0, "peak": 0.0, "vad": 0.0,
                          "utterances": 0, "noise": 0, "empty": 0}

    # ---- plumbing
    @property
    def kb(self):
        return self.hub.kb(self.person_id)

    def _log(self, role: str, text: str, ts: float = None) -> None:
        ts = ts or time.time()
        who = "Donna" if role == "donna" else self.person.name
        self.transcript.append((ts, who, text))
        try:
            self.kb.add_message(role, TAG + text, ts=ts, via="call",
                                call=self.call_id)
        except Exception as e:
            log.warning("call turn not logged: %s", e)

    def _event(self, text: str) -> None:
        try:
            self.kb.add_message("event", text, via="call", call=self.call_id)
        except Exception as e:
            log.warning("call event not logged: %s", e)

    # ---- thread
    def run(self) -> None:
        s = self.hub.settings
        self._event(f"(call) Donna called {self.person.name} on FaceTime "
                    f"Audio ({self.reason}); they picked up." if self.reason
                    else f"(call) {self.person.name} called on FaceTime "
                    "Audio; Donna picked up.")
        log.info("call %s with %s: started", self.call_id, self.person_id)
        audio = None
        try:
            if self.ear is None:
                self.ear = callaudio.Ear()
                self.ear.start()
            if self.voice is None:
                self.voice = callaudio.Voice(s.call_voice, s.call_voice_speed)
            if self.vad is None:
                self.vad = callaudio.Vad()
            audio = self.audio_factory()
            LIVE[self.person_id] = self
            asyncio.run(self._main(audio))
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.exception("call %s failed", self.call_id)
        finally:
            self.ended = time.time()
            if LIVE.get(self.person_id) is self:
                del LIVE[self.person_id]
            self._end_leftover()
            self._log_ear_stats()
            if audio is not None:
                try:
                    audio.close()
                except Exception as e:
                    log.warning("audio close failed: %s", e)
            try:
                self.ear.stop()
            except Exception:
                pass
            close = getattr(self.voice, "close", None)
            if close is not None:
                close()
            if self.shield is not None:
                self.shield.restore()
            self._wrap_up()

    def stop(self) -> None:
        self.stop_event.set()

    def _hangup_now(self) -> bool:
        self.hung_up = bool(self._hang_up())
        return self.hung_up

    def _end_leftover(self) -> None:
        """Nobody listens once the session is over, so a FaceTime call still
        up then is dead air for them (seconds of silence until the
        caller gives up): hang it up."""
        if self.hung_up:
            return
        try:
            if self._still_up():
                log.warning("call %s: still connected on FaceTime after the "
                            "session ended; hanging up", self.call_id)
                self._hangup_now()
        except Exception as e:
            log.warning("call %s: leftover check failed: %s", self.call_id, e)

    def _log_ear_stats(self) -> None:
        e = self.ear_stats
        log.info("call %s listening: %.1fs of audio, peak %.3f, loudest "
                 "speech prob %.2f, %d utterances (%d noise, %d empty)",
                 self.call_id, e["secs"], e["peak"], e["vad"],
                 e["utterances"], e["noise"], e["empty"])
        if (self.ended or time.time()) - self.started > 15 and \
                e["utterances"] == 0:
            why = ("no audio reached Donna" if e["secs"] < 1 else
                   "only silence reached Donna" if e["peak"] < 1e-4 else
                   "sound but no speech" if e["vad"] < 0.5 else
                   "speech heard but nothing transcribed")
            log.warning("call %s: heard nothing (%s)", self.call_id, why)

    # ---- the conversation
    def _options(self):
        from claude_agent_sdk import ClaudeAgentOptions
        from . import brain, llm
        s = self.hub.settings
        b = brain.Brain(self.hub, self.person_id)
        self.brain = b
        servers, hooks = b._options()
        system = brain.system_prompt(self.person_id, self.kb) + \
            CALL_NOTE.format(name=self.person.name, silent=brain.SILENT,
                             hangup=HANGUP)
        os.makedirs(self.person.workspace, exist_ok=True)
        llm.strip_api_env()
        from . import claude_auth
        auth = claude_auth.env(claude_auth.PERSON)      # the API key while the plan's limit is hit
        opts = ClaudeAgentOptions(
            env=auth, settings=claude_auth.settings(auth),
            system_prompt=system, model=s.call_model or s.chat_model,
            tools=["WebSearch", "WebFetch", "Bash", "Read", "Write", "Edit",
                   "Glob", "Grep"],
            mcp_servers=servers, strict_mcp_config=True,
            permission_mode="bypassPermissions", setting_sources=[],
            cwd=self.person.workspace, max_turns=s.chat_max_turns,
            hooks=hooks, include_partial_messages=True,
            max_buffer_size=llm.MAX_BUFFER)
        if s.call_effort:
            opts.effort = s.call_effort
        from claude_agent_sdk import HookMatcher
        opts.hooks = dict(opts.hooks or {})
        opts.hooks["PreToolUse"] = list(opts.hooks.get("PreToolUse") or []) \
            + [HookMatcher(matcher=None, hooks=[self._tool_started])]
        return opts

    async def _tool_started(self, inp, tool_use_id, context):
        """PreToolUse: count a tool the moment it starts. The stream event
        for it can lag while Kokoro renders a line, and a turn whose tool
        already ran must not be merged (and so asked again)."""
        self.turn_tools += 1
        return {}

    def _client(self):
        """Claude, or Codex with the same tools while Claude is out (engine.py)."""
        from claude_agent_sdk import ClaudeSDKClient
        opts = self.client_opts = self._options()
        try:
            from . import codex_engine, engine
            if engine.current() == engine.CODEX and codex_engine.available():
                why = engine.codex_refusing()
                if why:     # Codex at its limit: Donna would be mute on calls
                    log.warning("call %s: Codex refuses (%s); using Claude",
                                self.call_id, why[:120])
                else:
                    log.info("call %s: on Codex (Claude is out)", self.call_id)
                    return codex_engine.CodexClient.from_options(opts,
                                                                 kind="call")
        except Exception as e:
            log.warning("call engine check failed (%s); using Claude", e)
        return ClaudeSDKClient(options=opts)

    @staticmethod
    def _codex_refused(client) -> str:
        """Codex's own refusal (usage limit, login) on the last query, else
        "". Claude clients never count."""
        from . import codex_engine
        if not isinstance(client, codex_engine.CodexClient):
            return ""
        err = getattr(client, "error", "") or ""
        if not err or getattr(client, "last_text", ""):
            return ""
        return err if codex_engine.codex_out(err) else ""

    async def _to_claude(self, stack, why: str):
        """Move the call off a refusing Codex onto Claude, warmed up."""
        from claude_agent_sdk import ClaudeSDKClient
        from . import engine
        log.warning("call %s: Codex refused (%s); switching the call to "
                    "Claude", self.call_id, why[:120])
        await self._speak_line(random.choice(FILLER))     # no dead air
        try:
            engine.note_codex(False, why)
        except Exception:
            pass
        client = await stack.enter_async_context(
            ClaudeSDKClient(options=self.client_opts or self._options()))
        await self._drain(client, self._context_prompt())
        return client

    @staticmethod
    def _steady(activity: str) -> str:
        return re.sub(r", last activity [^.]*? ago", "", activity or "")

    def _fresh_activity(self) -> str:
        """The task digest, when it changed since she last saw it."""
        from . import brain
        act = brain.task_activity(self.hub, self.person_id)
        if not act or self._steady(act) == self._steady(self.activity):
            return ""
        self.activity = act
        return ("\n\n<task activity, updated just now>\n"
                + brain.TASK_ACTIVITY_HEAD + act + "\n</task activity>")

    def _context_prompt(self) -> str:
        from . import brain
        self.activity = brain.task_activity(self.hub, self.person_id)
        ctx = brain.build_context(self.hub, self.person_id, [])
        if self.reason:
            return (f"<context>\n{ctx}\n</context>\n\n"
                    f"You called {self.person.name} on FaceTime Audio "
                    f"({self.reason}) and they picked up; you already said "
                    f"hello and told them: {self.greeting!r}. Their picking "
                    "up counts as acknowledging it (it's already marked "
                    "acked; no more calls). If they say it's done, mark it "
                    "done with complete_reminder. Wait for what they say "
                    "next. For now reply with just: ok")
        return (f"<context>\n{ctx}\n</context>\n\n"
                f"{self.person.name} just called you on FaceTime Audio and "
                "you picked up (you already said hello). Wait for what they "
                "say next. For now reply with just: ok")

    async def _main(self, audio) -> None:
        self.audio = audio
        self.mouth = audio.mouth
        s = self.hub.settings
        events: asyncio.Queue = asyncio.Queue()
        listener = asyncio.create_task(self._listen(audio, events))
        greeting = self.greeting or random.choice(GREETINGS).format(
            name=self.person.name)
        if self.greet_after > 0:
            await asyncio.sleep(self.greet_after)
        if self.greeting_audio is not None:      # rendered while it rang
            self.mouth.play(*self.greeting_audio)
            self.last_voice = time.monotonic()
        else:
            await self._speak_line(greeting)
        self._log("donna", greeting)
        async with contextlib.AsyncExitStack() as stack:
            client = await stack.enter_async_context(self._client())
            self.client = client
            # Warm the session (context + prompt cache) while they talk.
            primer = asyncio.create_task(self._drain(client,
                                                     self._context_prompt()))
            pending = []
            last_scan = time.monotonic()
            restarts = 0
            try:
                while not self.stop_event.is_set():
                    if listener.done():   # a dead listener = a deaf call
                        exc = None if listener.cancelled() else \
                            listener.exception()
                        restarts += 1
                        log.error("call %s: listener stopped (%r)%s",
                                  self.call_id, exc, "; restarting it"
                                  if restarts <= 3 else "; giving up")
                        if restarts > 3:
                            break
                        listener = asyncio.create_task(
                            self._listen(audio, events))
                    if not await asyncio.to_thread(self._alive):
                        log.info("call %s: the other side hung up",
                                 self.call_id)
                        break
                    if time.time() - self.started > s.call_max_minutes * 60:
                        await self._say_bye("We've been on a while, I'll let "
                                            "you go. Text me if you need "
                                            "anything.")
                        break
                    if time.time() - self.last_heard > s.call_idle_secs and \
                            not self.mouth.busy:
                        await self._say_bye("I'll let you go. Text me if you "
                                            "need anything.")
                        break
                    if self.shield is not None and \
                            time.monotonic() - last_scan > 15:
                        last_scan = time.monotonic()
                        await asyncio.to_thread(self.shield.scan)
                    try:
                        ev = await asyncio.wait_for(events.get(), 1.0)
                    except asyncio.TimeoutError:
                        continue
                    note = ""
                    if ev[0] == "nothing":      # a merge that was just noise
                        base, self.merge_base = self.merge_base, ""
                        if not (base and self.merge_reask):
                            continue
                        said, note = base, REASK
                    elif ev[0] != "text":
                        continue
                    else:
                        pending.append(ev[1])
                        while not events.empty():     # said more meanwhile
                            more = events.get_nowait()
                            if more[0] == "text":
                                pending.append(more[1])
                        said = " ".join(pending)
                        pending = []
                        if self.merge_base:
                            if time.monotonic() - self.merge_at < 60:
                                said = f"{self.merge_base} {said}"
                                note = MERGED
                            self.merge_base = ""
                    if not primer.done():
                        await primer
                    why = self._codex_refused(client)
                    if why:                 # refused the primer already
                        client = self.client = await self._to_claude(stack,
                                                                     why)
                    self.turn_tools = 0
                    await self._turn(client, said, note)
                    why = self._codex_refused(client)
                    if why:                 # ... or this turn: say it again
                        client = self.client = await self._to_claude(stack,
                                                                     why)
                        if self.turn_tools:     # its tools ran: don't redo
                            said += (" [Your previous attempt at this "
                                     "already ran some tools before it was "
                                     "cut off; check before repeating any "
                                     "action.]")
                        await self._turn(client, said, note)
                    if self.want_hangup:
                        await self._finish_speaking()
                        await asyncio.to_thread(self._hangup_now)
                        break
            finally:
                listener.cancel()
                if not primer.done():
                    primer.cancel()

    async def _drain(self, client, prompt: str) -> str:
        from claude_agent_sdk import AssistantMessage, TextBlock
        out = []
        t0 = time.monotonic()
        await client.query(prompt)
        async for m in client.receive_response():
            if isinstance(m, AssistantMessage):
                out += [b.text for b in m.content if isinstance(b, TextBlock)]
        log.info("call %s: session warm in %.1fs", self.call_id,
                 time.monotonic() - t0)
        return "".join(out)

    async def _listen(self, audio, events: asyncio.Queue) -> None:
        """Mic -> VAD -> transcripts on `events`; stops Donna mid-sentence
        when they talk over her."""
        s = self.hub.settings
        # Whisper starts on a tentative end (EARLY_MS of quiet) and its text
        # is used if they said nothing more: ~0.2 s off every reply.
        seg = callaudio.Segmenter(self.vad, end_ms=s.call_end_silence_ms,
                                  gain=True, early_ms=EARLY_MS)
        barge = BargeIn(s.call_barge_in_secs)
        early, early_len = None, 0
        # Merge timing runs on the audio clock (seconds heard): real time on
        # a call, and exact in tests that feed audio faster.
        began = 0.0                     # when their current speech began
        while True:
            chunk = await asyncio.to_thread(audio.read, 0.3)
            if chunk is None:
                continue
            st = self.ear_stats
            st["secs"] += len(chunk) / callaudio.SR
            if len(chunk):
                st["peak"] = max(st["peak"], float(abs(chunk).max()))
            found = seg.feed(chunk)
            st["vad"] = max(st["vad"], getattr(seg, "max_p", 0.0))
            for kind, samples in found:
                if kind == "start":
                    began = st["secs"] - 0.064
                if kind == "noise" and self.merge_base:
                    await events.put(("nothing", None))
                if kind == "tentative" and (early is None or early.done()):
                    early = asyncio.create_task(asyncio.to_thread(
                        self.ear.transcribe, samples))
                    early_len = len(samples)
                if kind == "utterance":
                    self.heard_at = time.monotonic()
                    self.last_heard = time.time()
                    ts = time.time()
                    guess, early = early, None
                    try:
                        text = None
                        if guess is not None and seg.tentative_holds and \
                                early_len == seg.tentative_len:
                            try:
                                text = await guess
                            except Exception as e:
                                log.info("early transcription failed: %s", e)
                        if text is None:
                            text = await asyncio.to_thread(
                                self.ear.transcribe, samples)
                        self.stt_secs = time.monotonic() - self.heard_at
                    except Exception as e:
                        log.warning("transcription failed: %s", e)
                        self.heard_at = 0.0
                        if self.merge_base:
                            await events.put(("nothing", None))
                        continue
                    if text.strip().lower() in NOISE and len(samples) < \
                            callaudio.SR * 1.2:
                        st["noise"] += 1
                        if self.merge_base:
                            await events.put(("nothing", None))
                        continue
                    if not text.strip():
                        st["empty"] += 1
                        if self.merge_base:
                            await events.put(("nothing", None))
                        continue
                    st["utterances"] += 1
                    self.utt_end = st["secs"] - self.end_secs
                    self._log("user", text, ts)
                    await events.put(("text", text))
            now = time.monotonic()
            voiced = seg.silent_ms < BargeIn.VOICED_MS
            playing = self.mouth.busy       # before a barge-in stops her
            barged = barge.update(now, playing, seg.talking, voiced)
            if seg.talking and not self.merge_base and events.empty() and \
                    self._merge_ok(began, playing) \
                    and (barged or (not playing and voiced and
                                    st["secs"] - began >= MERGE_VOICED_SECS)):
                self._merge(began)
            elif barged:
                log.info("call %s: barge-in", self.call_id)
                self.mouth.stop()
                self.barged = True

    def _merge_ok(self, began: float, playing: bool) -> bool:
        """Is the speech that began at `began` more of their last message?
        Only while she is still answering it (thinking or talking: once
        she's done, what they say is a reply to her), without tools (a
        half-run tool is not redone), and soon after they stopped or before
        she has said anything."""
        if not self.turn_said or self.turn_tools or not began or \
                not (self.turn_live or playing):
            return False
        if began - self.utt_end <= MERGE_SECS:
            return True
        return self.turn_live and not any(self.turn_spoken)

    def _merge(self, began: float) -> None:
        """They kept going: stop her, drop the reply, and answer their
        last message and what they're saying now as one."""
        self.merge_reask = self.turn_live and not any(self.turn_spoken)
        log.info("call %s: they kept going %.1fs after stopping; dropping "
                 "her reply to answer it all at once", self.call_id,
                 began - self.utt_end)
        self.merge_base, self.merge_at = self.turn_said, time.monotonic()
        self.turn_said = ""
        self.barged = True
        self.mouth.stop()

    async def _turn(self, client, said: str, note: str = "") -> None:
        self.barged = False
        spoken = []
        self.turn_said, self.turn_spoken, self.turn_live = said, spoken, True
        t0 = time.monotonic()
        self.last_voice = time.monotonic()
        nudger = asyncio.create_task(self._nudge())
        try:
            await self._stream_turn(client, said, spoken, t0, note)
        finally:
            nudger.cancel()
            self.turn_live = False
        text = " ".join(p for p in spoken if p)
        if text:
            self._log("donna", text + (" [cut off]" if self.barged else ""))
        log.info("call %s turn: %.1fs to done, %d pieces%s", self.call_id,
                 time.monotonic() - t0, len(spoken),
                 ", barged in" if self.barged else "")

    async def _nudge(self, most: int = 2) -> None:
        """No dead air while tools run: a short "still on it" when nothing
        has been said for a while (not logged)."""
        for _ in range(most):
            while self.mouth.busy or \
                    time.monotonic() - self.last_voice < STILL_AFTER_SECS:
                await asyncio.sleep(0.5)
            if self.barged:
                return
            await self._speak_line(random.choice(STILL))

    async def _stream_turn(self, client, said: str, spoken: list,
                           t0: float, note: str = "") -> None:
        from claude_agent_sdk import ResultMessage
        from claude_agent_sdk.types import StreamEvent
        buf, first = "", True
        filler_said = False
        interrupted = False
        with self.hub.gate.shared():       # hot deploys wait for this turn
            try:
                fresh = await asyncio.to_thread(self._fresh_activity)
            except Exception as e:
                log.info("task activity refresh failed: %s", e)
                fresh = ""
            how = f"on the call, {note}" if note else "on the call"
            await client.query(f"{self.person.name} ({how}): {said}" + fresh)
            async for m in client.receive_response():
                if self.barged and not interrupted:
                    interrupted = True
                    try:
                        await client.interrupt()
                    except Exception as e:
                        log.info("interrupt failed: %s", e)
                if interrupted:
                    if isinstance(m, ResultMessage):
                        break
                    continue
                if isinstance(m, StreamEvent):
                    ev = m.event or {}
                    typ = ev.get("type")
                    if typ == "content_block_delta" and \
                            ev.get("delta", {}).get("type") == "text_delta":
                        buf += ev["delta"].get("text", "")
                        pieces, buf = _speech_pieces(buf, first)
                        for p in pieces:
                            first = False
                            spoken.append(await self._speak_line(p))
                    elif typ == "content_block_start" and \
                            (ev.get("content_block") or {}).get("type") == \
                            "tool_use":
                        self.turn_tools = getattr(self, "turn_tools", 0) + 1
                        if buf.strip():
                            spoken.append(await self._speak_line(buf))
                            buf, first = "", False
                        if not spoken and not filler_said and \
                                time.monotonic() - t0 > 0.5:
                            filler_said = True
                            await self._speak_line(random.choice(FILLER))
                    elif typ == "message_stop" and buf.strip():
                        spoken.append(await self._speak_line(buf))
                        buf, first = "", False
                elif isinstance(m, ResultMessage):
                    break
        if buf.strip() and not interrupted:
            spoken.append(await self._speak_line(buf))

    async def _speak_line(self, text: str) -> str:
        """Synthesize and queue one piece; the text as spoken."""
        if HANGUP in text:
            self.want_hangup = True
            text = text.replace(HANGUP, "")
        try:
            from . import blocklist
            rx = blocklist.pattern(self.person_id, self.hub.settings)
            text = blocklist.scrub(text, rx) if rx is not None else text
        except Exception as e:
            log.info("never-mention filter failed on a call line: %s", e)
        text = callaudio.speakable(text)
        if not text or self.barged:
            return ""
        t0 = time.monotonic()
        samples, sr = await asyncio.to_thread(self.voice.synth, text)
        if samples is not None and not self.barged:
            self.mouth.play(samples, sr)
            self.last_voice = time.monotonic()
            if self.heard_at:
                tts = self.last_voice - t0
                total = self.last_voice - self.heard_at + self.end_secs
                log.info("call %s: talking %.2fs after they stopped (end "
                         "wait %.2f, whisper %.2f, thinking %.2f, voice "
                         "%.2f)", self.call_id, total, self.end_secs,
                         self.stt_secs, max(0.0, total - self.end_secs
                                            - self.stt_secs - tts), tts)
                self.heard_at = 0.0
        return text

    def play_file(self, path: str, start: float = 0.0,
                  seconds: float = None) -> float:
        """Play an audio/video file into the call, after whatever she's
        already saying; seconds queued. Talking over it stops it (barge-in).
        Raises ValueError (no call audio yet, bad file)."""
        mouth = getattr(self, "mouth", None)
        if mouth is None:
            raise ValueError("the call audio isn't up yet")
        rate = int(getattr(mouth, "rate", 0) or 48000)
        x = callaudio.decode_audio(path, rate, start, seconds)
        ahead = mouth.remaining() if hasattr(mouth, "remaining") else 0.0
        mouth.play(x, rate)
        secs = len(x) / rate
        now = time.time()
        # Listening to a clip isn't going quiet: idle counts from its end.
        self.last_heard = max(self.last_heard, now + ahead + secs)
        self.last_voice = time.monotonic() + ahead + secs
        self._log("donna", f"[played {os.path.basename(path)} into the call, "
                           f"{_fmt_secs(secs)}]")
        log.info("call %s: playing %s (%.1fs)", self.call_id, path, secs)
        return secs

    async def _finish_speaking(self, cap: float = 30.0) -> None:
        end = time.monotonic() + cap
        while self.mouth.busy and time.monotonic() < end:
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)

    async def _say_bye(self, line: str) -> None:
        self._log("donna", await self._speak_line(line))
        await self._finish_speaking()
        await asyncio.to_thread(self._hangup_now)

    # ---- after the call
    def _wrap_up(self) -> None:
        from . import llm
        s = self.hub.settings
        dur = _fmt_secs((self.ended or time.time()) - self.started)
        said = [t for t in self.transcript if t[1] != "Donna"]
        if not said:
            self._event(f"(call) FaceTime call with {self.person.name} "
                        f"ended after {dur}; nothing was said."
                        + (f" Error: {self.error}" if self.error else ""))
            return
        lines = "\n".join(
            f"[{time.strftime('%-I:%M:%S %p', time.localtime(ts))}] "
            f"{who}: {text}" for ts, who, text in self.transcript)
        try:
            self.summary = llm.text(
                f"Call transcript ({dur}):\n{lines}",
                SUMMARY_SYSTEM.format(name=self.person.name),
                model=s.reflect_model, timeout=120,
                effort=llm.effort_for("call_summary", s),
                job="call_summary").strip()
        except Exception as e:
            log.warning("call summary failed: %s", e)
            self.summary = "Talked about: " + "; ".join(
                t[2] for t in said)[:400]
        when = time.strftime("%a %b %-d %-I:%M %p",
                             time.localtime(self.started))
        self._event(f"(call summary) FaceTime call with {self.person.name}, "
                    f"{when}, {dur}: {self.summary}")
        try:
            self.kb.append_note("calls", f"FaceTime call {when} ({dur}): "
                                f"{self.summary}", ts=self.started)
        except Exception as e:
            log.warning("call note not written: %s", e)
        log.info("call %s ended after %s", self.call_id, dur)


# ------------------------------------------------------------ the watcher
LID_ALERT_AFTER = 300.0          # lid shut this long before the heads-up
LID_ALERT_GAP = 12 * 3600.0      # at most one heads-up per this
LID_TEXT = ("Heads up: my Mac's lid is closed, so it's half asleep and "
            "FaceTime barely works: I can't pick up your calls (I'll call "
            "back), and calls drop after a few seconds. Open the lid and "
            "turn the brightness all the way down to fix it. Or run "
            "\"sudo pmset -a disablesleep 1\" once in Terminal and the lid "
            "can stay shut.")
class CallWatcher:
    """Polled from the donna-calls thread: answers / declines calls."""

    def __init__(self, hub):
        self.hub = hub
        self.session = None
        self.last_card = ""
        self.last_card_at = 0.0
        self.told = {}                   # pid -> last "can't pick up" text
        self.rang = {}                   # pid -> when a ring of theirs was seen
        self.missed_seen = set()         # CallHistory rows already handled
        self.missed_from = time.time()   # misses before this are old news
        self.missed_checked = 0.0
        self.dump_path = os.path.join(hub.root, "logs", "facetime-ax.txt") \
            if getattr(hub, "root", None) else None
        self.state_path = os.path.join(hub.root, "call-routing.json") \
            if getattr(hub, "root", None) else None
        if self.state_path and os.path.exists(self.state_path):
            restore_routing(self.state_path)

    def active(self) -> bool:
        return bool(self.session is not None and self.session.is_alive())

    def who(self, text: str):
        s = self.hub.settings
        for pid in s.call_people or []:
            try:
                p = persons.get(pid)
            except KeyError:
                continue
            try:
                handles = self.hub.io.handles(pid)
            except Exception:
                handles = []
            if facetime.caller_matches(text, [p.contact], handles):
                return pid
        return None

    def poll(self) -> None:
        s = self.hub.settings
        if not s.facetime_calls or self.active():
            return
        call = facetime.incoming(self.dump_path)
        if call is None:
            self.check_missed()
            self.check_lid()
            return
        now = time.time()
        if call.text == self.last_card and now - self.last_card_at < 5:
            return                       # already handled this ring
        self.last_card, self.last_card_at = call.text, now
        pid = self.who(call.text)
        if pid is not None and hasattr(self, "rang"):
            self.rang[pid] = now
        if pid is None:
            log.info("FaceTime call from someone else: %s", call.text[:120])
            if s.call_decline_others:
                facetime.decline(call)
            return
        if not call.audio:
            facetime.decline(call)
            self._tell(pid, "I only pick up FaceTime Audio calls. Call me "
                            "back on audio?", now)
            return
        from . import ears
        missing = callaudio.readiness(s.call_listen_device,
                                      s.call_speak_device, ears.status())
        if missing:
            log.warning("can't take %s's call: %s", pid, missing)
            facetime.decline(call)
            self._tell(pid, "Saw your call but couldn't pick up: still "
                            "missing " + ", ".join(missing) + ".", now)
            return
        # Everything slow happens while it rings: whisper-server, Kokoro,
        # VAD, audio routing. Then pick up and talk right away.
        name = persons.get(pid).name
        greeting = random.choice(GREETINGS).format(name=name)
        live = self._escalations(pid)
        if live:        # they call back while Donna keeps calling them
            greeting = (f"Hey {name}. First, the important reminder I've "
                        "been calling about: " + "; ".join(
                            e["text"] for e in live) + ". What do you need?")
        prep = self.prepare(pid, greeting)
        ok = False
        if prep is not None:
            try:
                ok = facetime.accept(call)
            except Exception as e:
                log.warning("couldn't pick up %s's call: %s", pid, e)
        if not ok:
            log.warning("didn't pick up %s's call", pid)
            self.release(prep)
            return
        log.info("answered %s's FaceTime call", pid)
        if live:
            try:
                self.hub.escalator.ack(pid, how="their call")
            except Exception as e:
                log.warning("escalation not acked: %s", e)
        self.start_session(pid, prep, time.time())

    def check_missed(self, every: float = 3.0) -> list:
        """Their FaceTime rang but no card ever showed (the Mac was dark:
        lid shut) so it went unanswered: call them back. Returns the pids
        called back."""
        now = time.time()
        if not hasattr(self, "missed_seen"):     # a watcher from before a
            self.rang, self.missed_seen = {}, set()   # hot deploy
            self.missed_from, self.missed_checked = now, 0.0
        if now - self.missed_checked < every:
            return []
        self.missed_checked = now
        out = []
        for m in facetime.missed_since(max(self.missed_from, now - 1800)):
            if m["id"] in self.missed_seen:
                continue
            self.missed_seen.add(m["id"])
            pid = self.who(m["handle"])
            if pid is None:
                continue
            if abs(self.rang.get(pid, 0) - m["at"]) < 120:
                continue                 # seen ringing and dealt with
            why = facetime.blocker()
            log.info("missed %s's FaceTime call%s: calling back", pid,
                     f" ({why})" if why else "")
            esc = getattr(self.hub, "escalator", None)
            if esc is None:
                continue
            name = persons.get(pid).name
            got = esc.call_now(
                pid, "they FaceTimed Donna and she couldn't pick up"
                + (f" ({why})" if why else ""),
                greeting=f"Hey {name}, it's Donna. Sorry I missed your "
                         "call, I'm here now. What's up?")
            self.hub.kb(pid).add_message(
                "event", f"Donna did: missed {name}'s FaceTime call"
                + (f" ({why})" if why else "") + f"; calling back: {got}",
                kind="action")
            out.append(pid)
        return out

    def check_lid(self, every: float = 60.0) -> list:
        """The lid shut (dark wake) for LID_ALERT_AFTER outside quiet hours:
        text the call people once (again after LID_ALERT_GAP) that FaceTime
        won't work until it's opened. Returns who was told."""
        now = time.time()
        if now - getattr(self, "lid_checked", 0.0) < every:
            return []
        self.lid_checked = now
        if not (facetime.dark() and facetime.lid_closed()):
            self.lid_shut_since = 0.0
            return []
        since = getattr(self, "lid_shut_since", 0.0) or now
        self.lid_shut_since = since
        s = self.hub.settings
        from . import quiet
        if now - since < LID_ALERT_AFTER or quiet.in_window(s, now):
            return []
        out = []
        for pid in s.call_people or []:
            k = self.hub.kb(pid)
            if now - float(k.get("lid_told") or 0) < LID_ALERT_GAP:
                continue
            k.set("lid_told", now)
            self.hub.send(pid, LID_TEXT)
            out.append(pid)
        return out

    def _escalations(self, pid: str) -> list:
        """Important reminders Donna is calling them about right now."""
        esc = getattr(self.hub, "_escalator", None)
        try:
            return esc.live(pid) if esc is not None else []
        except Exception:
            return []

    def prepare(self, pid: str, greeting: str):
        """Get a call's audio ready before it connects (an incoming ring, or
        a call Donna places): whisper-server, Kokoro with the greeting
        rendered, VAD, audio routing. None if something failed (all undone).
        """
        s = self.hub.settings
        prep = {"ear": None, "routing": None, "greeting": greeting,
                "shield": callaudio.CpuShield() if s.call_cpu_shield
                else None}
        try:
            if prep["shield"] is not None:
                prep["shield"].scan()
            prep["ear"] = callaudio.Ear()
            prep["ear"].start()
            prep["voice"] = callaudio.Voice(s.call_voice, s.call_voice_speed)
            prep["greeting_audio"] = prep["voice"].synth(greeting)
            prep["vad"] = callaudio.Vad()
            prep["routing"] = route(s, self.state_path)
            return prep
        except Exception as e:
            log.warning("couldn't get ready for a call with %s: %s", pid, e)
            self.release(prep)
            return None

    def release(self, prep) -> None:
        """Undo prepare() for a call that never connected."""
        if not prep:
            return
        if prep.get("ear") is not None:
            try:
                prep["ear"].stop()
            except Exception:
                pass
        if prep.get("routing") is not None:
            unroute(prep["routing"], self.state_path)
        if prep.get("shield") is not None:
            prep["shield"].restore()

    def start_session(self, pid: str, prep: dict, answered: float,
                      reason: str = "", placed_at: float = None):
        """Talk on a connected call. placed_at: Donna placed it (outgoing)."""
        s = self.hub.settings
        routing = prep["routing"]
        self.session = CallSession(
            self.hub, pid,
            audio_factory=lambda: LiveAudio(s, self.state_path, routing),
            alive=CallAlive(answered, placed_at=placed_at),
            hang_up=facetime.hang_up, ear=prep["ear"], voice=prep["voice"], vad=prep["vad"],
            shield=prep["shield"], greeting=prep["greeting"],
            greeting_audio=prep["greeting_audio"], reason=reason,
            still_up=facetime.has_call_controls,
            # outgoing: pickup is seen once FaceTime's timer runs (audio up)
            greet_after=0.0 if placed_at else GREET_AFTER_SECS)
        self.session.start()
        return self.session

    def _tell(self, pid: str, text: str, now: float) -> None:
        if now - self.told.get(pid, 0) < 3600:
            return
        self.told[pid] = now
        try:
            self.hub.send(pid, text)
        except Exception as e:
            log.warning("couldn't text %s: %s", pid, e)

    def shutdown(self) -> None:
        if self.active():
            self.session.stop()
            self.session.join(20)


class CallAlive:
    """Is the answered call still up? Ended once CallHistory has its row,
    or once its End control, after being seen, is gone for a few checks."""

    def __init__(self, answered: float, every: float = 2.0,
                 placed_at: float = None, mark: int = None):
        self.answered = answered
        self.placed_at = placed_at      # an outgoing call Donna placed
        # CallHistory rows that already exist belong to earlier calls.
        self.mark = facetime.history_mark() if mark is None else mark
        self.every = every
        self.seen_controls = False
        self.missing = 0
        self.last = 0.0
        self.up = True

    def __call__(self) -> bool:
        now = time.time()
        if now - self.last < self.every:
            return self.up
        self.last = now
        if (facetime.last_outgoing(self.placed_at) is not None
                if self.placed_at else
                facetime.ended_since(self.answered, after_pk=self.mark)):
            self.up = False
            return False
        if facetime.has_call_controls():
            self.seen_controls, self.missing = True, 0
        elif self.seen_controls:
            self.missing += 1
            if self.missing >= 3:
                self.up = False
        return self.up
