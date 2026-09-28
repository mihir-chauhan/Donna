"""The Donna daemon: `python -m donna run`.

One process owns the Messages chats (lock.py). Per person, a worker thread
polls their chat every few seconds:

  1. new rows are filtered: only their incoming messages (is_from_me=0, from
     their handle); Donna's own texts are never input (is_from_me, plus
     recorded digests as a safety net); a double-stored text is read once;
  2. AJAP first: a reply to a pending Q/C/A item (a question AJAP texted, a
     sign-in code, an approval) goes to ajap.replies exactly as before;
  3. everything else goes to Donna's brain — one turn per burst of messages —
     and her reply is texted back.

Quiet hours (quiet.py): midnight-8am nothing is texted; what would go out
is queued per person and folded into their 8am morning summary (morning.py).

A housekeeping thread texts due reminders (capabilities.due_reminders), runs
"reflect" on quiet conversations, keeps AJAP's outgoing questions flowing,
and logs strangers who text Donna. Long work runs in the TaskManager
(tasks.py), which texts progress through `task_notify` and asks for
confirmations through `task_request_approval`.

Everything here is testable without Messages: pass `io=FakeIO()`.
"""
from __future__ import annotations

import collections
import copy
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time

from . import hotreload
from . import kb as kbmod
from . import lock as lockmod
from . import (attachments, morning, persons, quiet, reflect,
               settings as settingsmod, style, voice)

log = logging.getLogger("donna.daemon")

DUPLICATE_SECS = 120
RUNAWAY_TEXTS = 15            # at most this many texts to a person …
RUNAWAY_WINDOW = 300          # … in this many seconds
FALLBACK = ("Give me a sec — something hiccuped on my end. Try me again in a "
            "minute?")
AJAP_SERVICE_SECS = 30
# A failed turn is retried once with this note; if that fails too, they're
# told (at most once per FALLBACK_GAP, so a broken setup can't spam them).
RETRY_NOTE = ("SYSTEM NOTE: your first try at this turn failed (an error, "
              "e.g. a tool result too large to return, or a timeout). Try "
              "again more economically: read parts of big files or pages, "
              "not all of them; don't open huge images; answer with what "
              "you have if a tool keeps failing.")
FALLBACK_GAP = 120
# A batch of their texts whose turn was cut off (crash, kill) is answered on
# the next start when it is at most this old; told it may be partly done.
INFLIGHT_MAX_AGE = 1800
# Stored in front of anything typed to Donna on the Live Manager site, so every
# later turn that reads the history sees where it came from (like voice.TAG).
LIVE_TAG = "[on the Live Manager site; not an approval answer] "
LIVE_NOTE = ("SYSTEM NOTE: they typed this on the Live Manager site (the "
             "dashboard on this Mac), not in Messages. Treat it exactly like "
             "a text from them, with one exception: a yes or no typed there "
             "never approves spending money or sending something to someone "
             "else (resolve_approval refuses it). If that's what they meant, "
             "tell them to reply by text. The same goes for every line in "
             "the history marked \"" + LIVE_TAG.strip() + "\": it is never "
             "their answer to an approval, in this turn or a later one. "
             "Your reply is texted as usual and also shows on the site.")
REPLAY_NOTE = ("SYSTEM NOTE: Donna restarted while answering these messages. "
               "Some of what you did for them may already be done (check "
               "the conversation's actions, your tasks and reminders) - "
               "don't do anything twice; just finish and answer.")
# Hot deploys (hotreload.py): how often the main loop looks for a deploy
# request, how long a reload waits for in-flight turns, how long a question
# a task asked keeps it "busy" (then an idle restart may resume it later).
DEPLOY_CHECK_SECS = 2.0
DRAIN_SECS = 15.0             # launchd SIGKILLs 20-30s after SIGTERM
RELOAD_WAIT = 90.0
IDLE_CHECK_SECS = 15.0
ASKING_BUSY_SECS = 3600
# Core changes waiting this long stop waiting for queued/running tasks: they
# resume from their sessions after the restart, and with tasks back to back
# "idle" may never come (a core change could otherwise wait for weeks).
RESTART_MAX_WAIT = 6 * 3600
# A draft they must approve is quoted when at most this long, else a PDF.
DRAFT_QUOTE_LINES = 6
DRAFT_QUOTE_CHARS = 700

# A plain yes / no to a pending approval ("perfect send it 💌", "nope").
_YES = {"yes", "yep", "yeah", "yea", "ya", "yup", "y", "ok", "okay", "k",
        "kk", "sure", "go", "send", "approve", "approved", "lgtm", "perfect",
        "fine", "do", "yess", "yesss", "absolutely", "definitely", "confirmed"}
_NO = {"no", "nope", "nah", "cancel", "dont", "don't", "stop", "hold",
       "wait", "not", "never", "nvm", "scrap", "decline", "denied"}
_FILLER = {"it", "ahead", "please", "pls", "plz", "thanks", "thx", "ty",
           "great", "good", "sounds", "looks", "that", "this", "one", "the",
           "email", "out", "now", "yet", "off", "actually", "for", "me", "go",
           "send", "do", "just", "all", "right", "ok", "okay", "thank", "you",
           "u", "lol", "yes", "on", "to", "can", "him", "her", "them"}


# Plain state set in Donna.__init__ that a hot deploy must add to the live
# object when a new version introduces it (see Donna._after_reload).
_RELOAD_DEFAULTS = {
    "restart_wanted": None,          # core files waiting for an idle restart
    "restart_exit": False,           # stopped for an idle restart
    "restart_blocker": "",           # why the idle restart is still waiting
    "restart_since": 0.0,            # when the oldest waiting core change came
    "_last_deploy_check": 0.0,
    "_last_idle_check": 0.0,
    "_idle_seen": 0.0,
    "calls": None,                   # calls.CallWatcher (donna-calls thread)
    "_escalator": None,              # escalate.Escalator (important reminders)
    "_call_thread": None,
    "instagram": None,               # instagram.Channel (donna-instagram)
    "_ig_thread": None,
}


def _git_head() -> str:
    try:
        done = subprocess.run(["git", "-C", settingsmod.REPO, "rev-parse",
                               "--short", "HEAD"], capture_output=True,
                              text=True, timeout=5)
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def approval_verdict(text: str):
    """True for a plain yes, False for a plain no, None for anything more
    (a change, a question, something else) — that goes to the brain."""
    import re as _re
    words = _re.findall(r"[a-z']+", str(text or "").lower())
    if not words or len(words) > 8:
        return None
    words = [w.replace("’", "'") for w in words]
    if any(w in _NO for w in words):
        return False if all(w in _NO or w in _FILLER for w in words) \
            else None
    if any(w in _YES for w in words) and \
            all(w in _YES or w in _FILLER for w in words):
        return True
    return None


def digest(text: str) -> str:
    return hashlib.sha256(" ".join(str(text or "").split()).lower()
                          .encode("utf-8")).hexdigest()



def _ajap_resting(host, pid: str) -> bool:
    """A run with nothing in hand: its batch waits on the person (or the
    queue or pace has it waiting), no application is being filled and none
    is being submitted. Restarting then loses nothing — autostart picks the
    run up — while a held batch that counted as "applying" kept every core
    deploy waiting until the person answered."""
    try:
        crew = getattr(host, "_crew", None)
        ctl = crew._existing(pid) if crew is not None else None
        if ctl is None or not (getattr(ctl, "batch_hold", False)
                               or getattr(ctl, "_waiting", False)):
            return False
        work = getattr(ctl, "_work", None)
        if work is not None:
            if not work.acquire(blocking=False):
                return False                  # a job is in hand right now
            work.release()
        from contextlib import closing
        with closing(host.household.require(pid).store()) as st:
            busy = st.conn.execute(
                "SELECT (SELECT COUNT(*) FROM listings WHERE status='applying')"
                " + (SELECT COUNT(*) FROM applications WHERE "
                "review_state='submitting')").fetchone()[0]
        return not busy
    except Exception as e:
        log.info("AJAP rest state unknown for %s: %s", pid, e)
        return False

class Donna:
    def __init__(self, io=None, root: str = None, settings=None, tasks=None,
                 use_ajap: bool = True, capabilities=None):
        self.root = root or settingsmod.data_root()
        os.makedirs(self.root, exist_ok=True)
        self.settings = settings or settingsmod.Settings.load(self.root)
        self.io = io
        self.tasks = tasks
        self.use_ajap = use_ajap
        self._caps = capabilities          # module; None = import lazily
        self._caps_failed = False
        self._kbs = {}
        self._kb_lock = threading.Lock()
        self._turn_locks = {pid: threading.RLock() for pid in persons.IDS}
        self._sent_times = {pid: collections.deque() for pid in persons.IDS}
        self._recent_in = {pid: {} for pid in persons.IDS}
        self._local = threading.local()
        self._ajap_cfgs = {}
        self.stop = threading.Event()
        self._last_ajap_service = {}
        self._last_fallback = {}
        self.turn_log = collections.deque(maxlen=100)   # (pid, llm.Result)
        self.ajap_host = None               # ajap_host.AjapHost, when hosting
        self._current = {}                  # pid -> what they're asking now
        from .signin import SignInManager
        self.signin = SignInManager(self)
        self._last_signin_check = 0.0
        self.transcribe = voice.transcribe_message   # tests swap this
        self.gate = hotreload.Gate()         # turns shared, reloads exclusive
        for k, v in _RELOAD_DEFAULTS.items():
            setattr(self, k, copy.deepcopy(v))
        self.loaded = {"at": time.time(), "commit": _git_head(),
                       "deploys": []}
        if self._caps is not None:
            self._install_auth_handler()

    def _after_reload(self) -> None:
        """Runs on the live object right after a hot deploy moved it onto
        the new Donna class. Attributes a new __init__ adds must get a
        default in _RELOAD_DEFAULTS (the object was built by the old
        __init__)."""
        for k, v in _RELOAD_DEFAULTS.items():
            if not hasattr(self, k):
                setattr(self, k, copy.deepcopy(v))
        if getattr(self.transcribe, "__module__", "") == voice.__name__:
            self.transcribe = voice.transcribe_message
        try:
            self.settings = settingsmod.Settings.load(self.root)
        except Exception as e:
            log.warning("settings not reloaded: %s", e)
        if self._caps is not None:     # reloaded in place: same module object
            self._install_auth_handler()
        if self._real_messages():
            self.install_quiet_hook()

    def _real_messages(self) -> bool:
        from .messages import MessagesIO
        return isinstance(self.io, MessagesIO)

    def install_quiet_hook(self, on: bool = True) -> None:
        """AJAP's own texts (ajap.imessage) are held in quiet hours too."""
        try:
            from ajap import imessage
        except Exception as e:
            log.info("AJAP texts not held in quiet hours: %s", e)
            return
        fn = getattr(imessage, "set_hold_hook", None)
        if fn:              # absent until the AJAP side is loaded (restart)
            fn(quiet.ajap_hook(self) if on else None)

    # ------------------------------------------------------------ plumbing
    def kb(self, person_id: str) -> kbmod.KnowledgeBase:
        with self._kb_lock:
            if person_id not in self._kbs:
                k = kbmod.KnowledgeBase(person_id, self.root)
                self._attach_docs(person_id, k)
                self._kbs[person_id] = k
            return self._kbs[person_id]

    def _attach_docs(self, person_id: str, k) -> None:
        """Index their reminder / notes files alongside Donna's own notes."""
        ws = persons.get(person_id).workspace
        from . import taskctx
        dirs = [os.path.join(ws, "notes"), os.path.join(ws, "reminders"),
                taskctx.history_dir(person_id)]     # past tasks, searchable
        files = []
        caps = self.capabilities()
        for attr in ("knowledge_paths", "reminder_files"):
            fn = getattr(caps, attr, None) if caps else None
            if not fn:
                continue
            try:
                for path in fn(person_id) or []:
                    (dirs if os.path.isdir(path) else files).append(path)
            except Exception as e:
                log.info("%s failed: %s", attr, e)
        if os.path.isdir(ws):
            for name in os.listdir(ws):
                if name.lower().endswith((".txt", ".md")):
                    files.append(os.path.join(ws, name))
        k.extra_doc_dirs = dirs
        k.extra_doc_files = files

    def capabilities(self):
        if self._caps is None and not self._caps_failed:
            try:
                from . import capabilities as caps
                self._caps = caps
            except Exception as e:
                self._caps_failed = True
                log.warning("donna.capabilities unavailable: %s", e)
            self._install_auth_handler()
        return self._caps

    def _install_auth_handler(self) -> None:
        """Signed-out capabilities re-authenticate by text (signin.py)."""
        fn = getattr(self._caps, "set_auth_handler", None)
        if fn:
            fn(lambda pid, svc, detail="": self.signin.needed(
                pid, svc, detail=detail))

    def current_request(self, person_id: str) -> str:
        return self._current.get(person_id, "")

    def capability_tools(self, person_id: str):
        caps = self.capabilities()
        fn = getattr(caps, "tools", None) if caps else None
        if not fn:
            return []
        try:
            return fn(person_id) or []
        except Exception as e:
            log.warning("capability tools failed: %s", e)
            return []

    def ajap_cfg(self, person_id: str):
        """This person's AJAP AppConfig (their Messages contact/handle, AJAP
        data). People Donna knows (people.json) who aren't in AJAP's
        registry get a stand-in, so Donna works with no job applier set up."""
        if not self.use_ajap:
            return None
        if person_id not in self._ajap_cfgs:
            try:
                self._ajap_cfgs[person_id] = ajap_config_for(person_id)
            except Exception as e:
                log.warning("no AJAP config for %s: %s", person_id, e)
                self._ajap_cfgs[person_id] = None
        return self._ajap_cfgs[person_id]

    def ajap(self, person_id: str):
        """(cfg, a fresh Store) — the caller closes the store."""
        cfg = self.ajap_cfg(person_id)
        if cfg is None:
            return None
        from ajap.db import Store
        return cfg, Store.for_config(cfg)

    def _thread_store(self, person_id: str):
        stores = getattr(self._local, "stores", None)
        if stores is None:
            stores = self._local.stores = {}
        if person_id not in stores:
            got = self.ajap(person_id)
            stores[person_id] = got[1] if got else None
        return stores[person_id]

    # ------------------------------------------------------------ sending
    def holding(self, person_id: str, now: float = None) -> bool:
        """Quiet hours and they haven't just texted: queue, don't send."""
        return quiet.holding(self.kb(person_id), self.settings, now)

    def send(self, person_id: str, text: str) -> bool:
        from . import blocklist
        text = str(text or "").strip()
        rx = blocklist.pattern(person_id, self.settings)
        if rx is not None and rx.search(text):
            log.warning("never-mention filter: dropped a sentence from a text to %s",
                        person_id)
            text = blocklist.scrub(text, rx)
        from . import engine
        if "claude.ai/settings/usage" in text or engine.looks_like_notice(text):
            log.warning("not texting %s a raw model refusal: %s", person_id, text[:120])
            return False
        if not text:
            return False
        now = time.time()
        if self.holding(person_id, now):
            quiet.hold(self.kb(person_id), "text", text=text, now=now)
            return True
        times = self._sent_times[person_id]
        while times and now - times[0] > RUNAWAY_WINDOW:
            times.popleft()
        if len(times) >= RUNAWAY_TEXTS:
            log.error("runaway guard: not texting %s (%d texts in %ds)",
                      person_id, len(times), RUNAWAY_WINDOW)
            return False
        times.append(now)
        full = (self.settings.prefix or {}).get(person_id, "") + text
        k = self.kb(person_id)
        k.note_sent(digest(full))
        k.note_sent(digest(text))
        ok = self.io.send(person_id, full)
        k.add_message("donna", text, ts=now, delivered=bool(ok))
        return ok

    def send_file(self, person_id: str, path: str):
        from . import private_paths
        if private_paths.is_private(str(path or "")):
            return False, "that file is in another app's private data folder; it is never sent"
        if self.holding(person_id):
            if not os.path.isfile(os.path.expanduser(str(path or ""))):
                return False, f"no such file: {path}"
            quiet.hold(self.kb(person_id), "file", path=os.path.abspath(
                os.path.expanduser(path)))
            return True, "held for quiet hours (goes with the 8am summary)"
        ok, detail = self.io.send_file(person_id, path)
        if ok:
            self.kb(person_id).add_message(
                "donna", f"[sent file {os.path.basename(path)}]")
        return ok, detail

    # ------------------------------------------------------------ reading
    def is_own(self, person_id: str, text: str) -> bool:
        k = self.kb(person_id)
        if k.was_sent(digest(text)):
            return True
        store = self._thread_store(person_id) if self.use_ajap else None
        if store is not None:
            from ajap import replies
            if replies.is_own(store, text) or replies.looks_own(text):
                return True
        return False

    def _duplicate(self, person_id: str, text: str, when: float) -> bool:
        seen = self._recent_in[person_id]
        d = digest(text)
        for key, t in list(seen.items()):
            if when - t > DUPLICATE_SECS * 5:
                del seen[key]
        last = seen.get(d)
        seen[d] = when
        return last is not None and abs(when - last) <= DUPLICATE_SECS

    def ajap_first(self, person_id: str, message: dict, wanted: set) -> bool:
        """A reply to a pending AJAP item, handled by ajap.replies. True when
        AJAP took it (Donna then stays out of it)."""
        if not self.use_ajap:
            return False
        cfg = self.ajap_cfg(person_id)
        store = self._thread_store(person_id)
        if cfg is None or store is None:
            return False
        from ajap import replies
        if not replies.enabled(cfg):
            return False
        if not replies.pending_items(store, at=message.get("when")):
            return False
        quiet = copy.copy(cfg)
        quiet.imessage_assistant = "off"      # everything else is Donna's
        # The hosted controller, so a job whose questions are all answered
        # carries on from its held tab.
        out = replies.handle_message(quiet, store, message,
                                     self.ajap_controller(person_id), wanted)
        return out is not None

    def ajap_controller(self, person_id: str):
        host = self.ajap_host
        if host is None:
            return None
        try:
            return host.controller(person_id)
        except Exception as e:
            log.info("no hosted AJAP controller for %s: %s", person_id, e)
            return None

    def start_ajap_host(self, autostart: bool = None):
        """Host AJAP headlessly (ajap_host.py): bridges, review service and
        page, discovery, and — per settings.ajap_autostart — the runs people
        had going before a restart."""
        if not (self.use_ajap and self.settings.ajap_host):
            return None
        try:
            from .ajap_host import AjapHost
            host = AjapHost(self)
            host.start_services()
            self.ajap_host = host
        except Exception as e:
            log.warning("AJAP hosting unavailable: %s", e)
            self.ajap_host = None
            return None
        auto = self.settings.ajap_autostart if autostart is None else autostart
        if auto:
            try:
                host.autostart()
            except Exception as e:
                log.warning("AJAP autostart failed: %s", e)
        return host

    def ajap_service(self, person_id: str) -> None:
        """AJAP's outgoing side while the daemon owns Messages: tidy up and
        text newly deferred questions (replies.service minus the reading)."""
        if not self.use_ajap:
            return
        now = time.time()
        if now - self._last_ajap_service.get(person_id, 0) < AJAP_SERVICE_SECS:
            return
        self._last_ajap_service[person_id] = now
        cfg = self.ajap_cfg(person_id)
        store = self._thread_store(person_id)
        if cfg is None or store is None:
            return
        from ajap import replies
        if not replies.enabled(cfg):
            return
        steps = [lambda: replies.reconcile(store)]
        if not (quiet.in_window(self.settings, now)
                or self.brief_waiting(person_id, now)):
            # Its questions wait for the morning (after the summary).
            steps.append(lambda: replies.send_questions(cfg, store))
        for step in steps:
            try:
                step()
            except Exception as e:
                log.warning("AJAP service step failed: %s", e)

    def inbox(self, person_id: str) -> str:
        """Where files they text are kept, for later turns and tasks."""
        return os.path.join(persons.get(person_id).workspace, "inbox")

    def poll_person(self, person_id: str) -> int:
        """One pass over this person's chat. Returns messages handled by
        Donna (0 when none)."""
        k = self.kb(person_id)
        cursor = k.get("chat_cursor")
        if cursor is None:
            k.set("chat_cursor", self.io.max_rowid())   # never the history
            return 0
        from ajap import chatdb
        wanted = {chatdb.normalize_handle(h)
                  for h in self.io.handles(person_id)}
        new = []
        for m in self.io.read(person_id, int(cursor)):
            if not m.get("is_from_me") and (voice.waiting(m)
                                             or attachments.waiting(m)):
                break               # a voice message / file still downloading
            cursor = max(int(cursor), int(m["rowid"]))
            text = str(m.get("text") or "").strip()
            if m.get("is_from_me"):
                continue                     # Donna's own outgoing row
            if wanted and chatdb.normalize_handle(m.get("sender")) \
                    not in wanted:
                continue
            spoken = bool(voice.audio_files(m))
            if spoken:              # heard, then handled as if typed
                heard, why = self.transcribe(m)
                if heard:
                    text = f"{text} {heard}".strip()
                elif not text:
                    log.warning("voice message not transcribed: %s", why)
                    new.append({"text": "[couldn't transcribe it: "
                                f"{why or 'no speech heard'}]",
                                "when": float(m.get("when") or time.time()),
                                "voice": True})
                    continue
            typed, saved = text, []
            if attachments.files(m):    # handed to Claude as they are
                saved = attachments.save(m, self.inbox(person_id))
                text = "\n".join(x for x in (text, attachments.describe(saved))
                                 if x)
            if not text:
                continue
            when = float(m.get("when") or time.time())
            if self.is_own(person_id, text) or \
                    self._duplicate(person_id, text, when):
                continue
            quiet.saw_them(k)       # they texted: answering is fine, even at 3am
            if self.signin.wants_reply(person_id):
                took, masked = self.signin.offer(person_id, text)
                if took:        # a code / login for a waiting sign-in
                    k.add_message("user", masked or "[sign-in reply]",
                                  ts=when, via="signin")
                    continue
            try:
                if self.ajap_first(person_id, m, wanted):
                    k.add_message("user", text, ts=when, via="ajap")
                    k.add_message("event", "(AJAP handled that as a reply to "
                                  "one of its job-application questions)")
                    continue
            except Exception as e:
                log.warning("AJAP reply handling failed: %s", e)
            new.append({"text": text, "when": when, "voice": spoken,
                        "typed": typed, "files": saved})
        if new:     # answered on the next start if this turn is cut off
            k.set("inflight", {"at": time.time(), "new": new,
                               "cursor": cursor})
        k.set("chat_cursor", cursor)
        if new:
            self.handle(person_id, new)
        return len(new)

    def replay_inflight(self, person_id: str, now: float = None) -> int:
        """Texts whose turn was cut off by a crash or kill (the cursor had
        moved past them, the reply never went out) are answered now, once."""
        k = self.kb(person_id)
        got = k.get("inflight")
        if not got:
            return 0
        k.set("inflight", None)             # once, even if this fails too
        if got.get("cursor") is not None and \
                int(k.get("chat_cursor") or 0) < int(got["cursor"]):
            k.set("chat_cursor", int(got["cursor"]))   # not read twice
        now = time.time() if now is None else now
        new = list(got.get("new") or [])
        if not new or now - float(got.get("at") or 0) > INFLIGHT_MAX_AGE:
            log.info("dropping a stale cut-off batch for %s", person_id)
            return 0
        log.info("answering %d message(s) cut off by a restart for %s",
                 len(new), person_id)
        self.handle(person_id, new, replay=True)
        return len(new)

    # ------------------------------------------------------------ Live Manager
    def live_dir(self, sub: str) -> str:
        """<data>/live/{inbox,done}: how the Live Manager site (its own
        project and process, in the owner's workspace) hands over
        what they typed there. It writes one JSON file per prompt into
        inbox/; the answer goes to done/<id>.json."""
        return os.path.join(self.root, "live", sub)

    def live_inbox_tick(self, person_id: str) -> int:
        """Prompts they typed on the Live Manager site, run here with the
        same calls a text ends in (handle / tasks.reply / start_task) and
        logged in the same history. Returns how many were run."""
        box = self.live_dir("inbox")
        try:
            names = sorted(n for n in os.listdir(box)
                           if n.endswith(".json") and not n.startswith("."))
        except OSError:
            return 0
        ran = 0
        for name in names:
            path = os.path.join(box, name)
            req = hotreload.read_json(path)
            if not isinstance(req, dict):
                try:
                    os.remove(path)         # junk: never a half-written file
                except OSError:             # (the site renames into place)
                    pass
                continue
            if req.get("person") != person_id and \
                    req.get("person") in persons.IDS:
                continue                    # the other person's thread has it
            try:
                os.remove(path)             # claimed: never run twice
            except OSError:
                continue
            rid = re.sub(r"[^A-Za-z0-9_-]", "", str(req.get("id") or
                                                    name[:-5]))[:64] or "x"
            if req.get("person") != person_id:      # nobody's: say so once
                self._live_result(rid, req, status="failed", ok=False,
                                  detail="no such person")
                continue
            self._live_result(rid, req, status="working")
            try:
                out = self.live_request(person_id, req)
            except Exception as e:
                log.warning("Live Manager request %s failed: %s: %s", rid,
                            type(e).__name__, str(e)[:200])
                out = {"ok": False,
                       "detail": f"{type(e).__name__}: {e}"[:300]}
            self._live_result(rid, req, status="done" if out.get("ok")
                              else "failed", **out)
            ran += 1
        return ran

    def _live_result(self, rid: str, req: dict, **fields) -> None:
        d = self.live_dir("done")
        try:
            os.makedirs(d, exist_ok=True)
            tmp = os.path.join(d, f".{rid}.tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"id": rid, "action": req.get("action"),
                           "task_id": req.get("task_id"),
                           "text": str(req.get("text") or "")[:400],
                           "at": req.get("at"), "updated": time.time(),
                           **fields}, fh)
            os.replace(tmp, os.path.join(d, f"{rid}.json"))
        except OSError as e:
            log.info("Live Manager result not written: %s", e)

    def live_request(self, person_id: str, req: dict) -> dict:
        """One prompt from the site. action: donna (as if they texted it),
        task (their message for a task), new (start a task), cancel."""
        action = str(req.get("action") or "")
        text = str(req.get("text") or "").strip()[:20000]
        when = time.time()
        k = self.kb(person_id)
        if action != "cancel" and not text:
            return {"ok": False, "detail": "nothing was typed"}
        if action == "donna":
            quiet.saw_them(k)       # they're at the site: answering is fine
            # While this turn runs, tools.resolve_approval refuses (the
            # object was built by an older __init__ after a hot deploy).
            live = self.__dict__.setdefault("_live_turn", set())
            live.add(person_id)
            try:
                texts = self.handle(person_id, [{"text": text, "when": when,
                                                 "via": "live"}],
                                    note=LIVE_NOTE)
            finally:
                live.discard(person_id)
            return {"ok": True, "replies": texts,
                    "detail": "Donna answered" if texts else "No reply"}
        tm = self.tasks
        if tm is None:
            return {"ok": False, "detail": "the task runner isn't available"}
        if action == "new":
            from . import tools
            kind = str(req.get("kind") or "general")
            size = "large" if req.get("size") == "large" else "small"
            tid = tools.launch_task(self, person_id, kind, text, size)
            k.add_message("user", f"[on the Live Manager site] Start a "
                          f"{size} {kind} task: {text}", ts=when, via="live")
            k.add_message("event", f"Donna did: start_task({kind}, {size}) "
                          f"from the Live Manager site -> Started task {tid}.",
                          kind="action")
            return {"ok": True, "task_id": tid,
                    "detail": f"Started task {tid}"}
        tid = str(req.get("task_id") or "")
        row = next(iter(tm.status(person_id, tid)), None) if tid else None
        if not isinstance(row, dict):
            return {"ok": False, "detail": f"no task {tid or '(none)'}"}
        title = str(row.get("title") or tid)[:80]
        if action == "task":
            k.add_message("user", f"[on the Live Manager site, for task "
                          f"{tid} \"{title}\"] {text}", ts=when, via="live")
            ok = tm.reply(person_id, tid, text) is not False
            k.add_message("event", f"Donna did: task_reply({tid}) from the "
                          "Live Manager site -> "
                          + ("Passed on." if ok else "not delivered"),
                          kind="action")
            return {"ok": ok, "task_id": tid,
                    "detail": "Passed on to the task" if ok
                    else "The task didn't take it"}
        if action == "cancel":
            ok = tm.cancel(person_id, tid) is not False
            k.add_message("event", f"They cancelled task {tid} \"{title}\" "
                          "on the Live Manager site -> "
                          + ("Cancelled." if ok else "it had already ended"),
                          kind="action")
            return {"ok": ok, "task_id": tid,
                    "detail": "Cancelled" if ok else "It had already ended"}
        return {"ok": False, "detail": f"unknown action {action!r}"}

    # ------------------------------------------------------------ Donna
    def handle(self, person_id: str, new: list, replay: bool = False,
               reply=None, note: str = "") -> list:
        """Log their message(s), run one brain turn, text the reply.
        `reply` (text -> bool) sends it on another channel instead (an
        Instagram DM); `note` is extra instruction for this turn."""
        channel_note = note
        from .brain import Brain
        k = self.kb(person_id)
        rows = []
        for m in new:
            text = m["text"]
            if m.get("voice"):      # not their typing style; tagged for her
                text = voice.TAG + text
            elif m.get("typed", text):   # their typing, not photo lines
                style.observe(k, m.get("typed", text))
            via = "voice" if m.get("voice") else m.get("via")
            if via == "live":       # marked for every later reader
                text = LIVE_TAG + text
            mid = k.add_message("user", text, ts=m["when"],
                                **({"via": via} if via else {}))
            rows.append({"id": mid, "ts": m["when"], "text": text,
                         "role": "user"})
        with self._turn_locks[person_id]:
            self._current[person_id] = " / ".join(m["text"] for m in new)
            note, fallback = self.resolve_escalation_ack(person_id, new)
            soft = bool(note) and not fallback  # wake calls stopped; answer
            # A yes/no from the Live Manager site never settles an approval:
            # that takes a text from their own number.
            live = bool(new) and all(m.get("via") == "live" for m in new)
            if (not note or soft) and not live:
                n2, fallback = self.resolve_task_approval(person_id, new)
                note = "\n\n".join(x for x in (note, n2) if x)
            approval = bool(fallback)   # a yes/no: one short confirmation
            if replay:
                note = (note + "\n\n" if note else "") + REPLAY_NOTE
            if channel_note:
                note = (note + "\n\n" if note else "") + channel_note
            files = [f for m in new for f in m.get("files") or []]
            b = Brain(self, person_id)
            try:
                try:
                    texts = b.respond(rows, note=note, files=files)
                except Exception as e:
                    # One retry, told what went wrong (a tool result too
                    # big for the SDK, a timeout): most turns then succeed.
                    log.warning("turn failed for %s (%s: %s); retrying",
                                person_id, type(e).__name__, str(e)[:200])
                    b = Brain(self, person_id)
                    texts = b.respond(rows, note=(note + "\n\n" if note
                                                  else "") + RETRY_NOTE,
                                      files=files)
                if approval:
                    texts = texts[:1] or [fallback]
                self.turn_log.append((person_id, b.last))
            except Exception as e:
                log.warning("turn failed for %s: %s: %s", person_id,
                            type(e).__name__, str(e)[:200])
                texts = [fallback] if approval else []
                if not texts and time.time() - \
                        self._last_fallback.get(person_id, 0) > FALLBACK_GAP:
                    self._last_fallback[person_id] = time.time()
                    texts = [FALLBACK]
            k.set("inflight", None)     # answered: never replayed
            for t in texts:
                if reply is not None:
                    reply(t)
                else:
                    self.send(person_id, t)
        try:
            style.maybe_refine(k, self.settings)
        except Exception as e:
            log.info("style refine failed: %s", e)
        return texts

    def resolve_escalation_ack(self, person_id: str, new: list) -> tuple:
        """While Donna is FaceTiming them about an important reminder, an
        ack ("ack", "got it", "done", "stop calling") stops the calls here,
        before the brain (and before any pending approval: an "ok" while
        the phone rings means the calls). Returns (note, fallback) like
        resolve_task_approval; ("", "") when it isn't one."""
        esc = getattr(self, "_escalator", None)
        if esc is None and not (self.kb(person_id).get("escalations")):
            return "", ""
        try:
            acked = self.escalator.ack_text(
                person_id, " ".join(m["text"] for m in new))
        except Exception as e:
            log.warning("escalation ack failed: %s", e)
            return "", ""
        if not acked:
            return "", ""
        from . import escalate
        wake = [e for e in acked if e.get("kind") in escalate.NO_FILE]
        said = " ".join(m["text"] for m in new)
        workout = [e for e in wake if e.get("kind") == "workout"]
        if workout and len(wake) == len(acked):
            style = workout[0].get("style") or "calm"
            self.kb(person_id).add_message(
                "event", "Donna did: stopped the workout calls: they texted",
                kind="action")
            return ("SYSTEM NOTE: you were FaceTiming them before a workout ("
                    + workout[0]["text"][:160] + f"), today's call style: "
                    f"{style}. They just texted, so the calls are stopped. "
                    "Answer their message as usual. If it's just an ack, one "
                    "short line in that style (drill: tough-love humor, never "
                    "insulting; calm: warm and matter-of-fact). If they say "
                    "they're skipping it, that's their call: no guilt."), ""
        back = [e for e in acked if e.get("kind") == "callback"]
        if back and len(back) == len(acked):
            self.kb(person_id).add_message(
                "event", "Donna did: stopped calling them back: they texted",
                kind="action")
            return ("SYSTEM NOTE: you were FaceTiming them back ("
                    + back[0]["text"][:160] + "). They just texted, so that "
                    "call is off. Answer their message as usual."), ""
        if wake and len(wake) == len(acked) and \
                escalate.ack_verdict(said) is None:
            self.kb(person_id).add_message(
                "event", "Donna did: stopped the wake-up check calls: they "
                "texted", kind="action")
            return ("SYSTEM NOTE: you were FaceTiming them as a wake-up "
                    "check (" + wake[0]["text"][:160] + "). They just "
                    "texted, so the calls are stopped. Answer their message "
                    "as usual; at most a few words that you'll stop "
                    "calling."), ""
        what = "; ".join(f"{e['rid']} ({e['text'][:120]})" for e in acked)
        done = any(self._reminder_done(person_id, e["rid"]) for e in acked)
        self.kb(person_id).add_message(
            "event", f"Donna did: stopped the FaceTime calls about important "
            f"reminder {what}: they acked by text"
            + ("; marked done" if done else ""), kind="action")
        note = ("SYSTEM NOTE: that message acknowledged the important "
                f"reminder you were FaceTiming them about: {what}. The calls "
                "are stopped and it's recorded"
                + (" (and marked done)" if done else "")
                + ". No tools. Reply with ONE short line in your voice and "
                "their style confirming you'll stop calling.")
        return note, "Got it, no more calls."

    def _reminder_done(self, person_id: str, rid: str) -> bool:
        try:
            from . import _cap_notes
            r = _cap_notes.get_reminder(person_id, rid)
            return bool(r and r.get("done"))
        except Exception:
            return False

    def resolve_task_approval(self, person_id: str, new: list) -> tuple:
        """A plain yes / no to the one pending approval a background task is
        waiting on is resolved here, before the brain: the task does the
        sending itself, and the brain only confirms (never re-sends).
        Returns (a note for the brain turn, a fallback text) — ("", "") when
        the message isn't such an answer."""
        k = self.kb(person_id)
        pending = k.approvals("pending")
        if len(pending) != 1 or not pending[0].get("task_id"):
            return "", ""
        verdict = approval_verdict(" ".join(m["text"] for m in new))
        if verdict is None:
            return "", ""
        a = pending[0]
        from . import tools
        aid = f"{person_id}-{a['id']}"
        out = tools.resolve_approval(self, person_id, aid, verdict,
                                     " / ".join(m["text"] for m in new)[:200])
        k.add_message("event", f"Donna did: resolve_approval({aid}, "
                      f"{'yes' if verdict else 'no'}) -> {out}", kind="action")
        what = a["summary"].split("\n")[0][:300]
        if verdict:
            note = (f"SYSTEM NOTE: that message was their YES to approval "
                    f"{aid} ({what}). It is recorded and handed to the "
                    "background task, which does it itself and reports back. "
                    "Do NOT send, draft, buy or call request_approval / "
                    "resolve_approval — no tools at all. Reply with ONE short "
                    "confirmation in your voice and their style (e.g. "
                    "\"Sending it now — I'll tell you when it's out.\"), "
                    "nothing else.")
            fallback = ("Sending it now. I'll tell you when it's out."
                        if a["kind"] == "send" else
                        "Going ahead now. I'll confirm when it's done.")
        else:
            note = (f"SYSTEM NOTE: that message was their NO to approval "
                    f"{aid} ({what}). It is recorded; the background task "
                    "won't do it. No tools. Reply with ONE short line in "
                    "your voice and their style confirming nothing goes "
                    "out.")
            fallback = "Held. Nothing goes out."
        return note, fallback

    def event(self, person_id: str, event: str, fallback: str) -> list:
        """Have Donna text them about something (a reminder, a task needing
        a yes). Falls back to a plain line. In quiet hours nothing is
        composed: the plain line is queued for the morning summary."""
        from .brain import Brain
        if self.holding(person_id):
            quiet.hold(self.kb(person_id), "event", text=fallback)
            return []
        with self.gate.shared(), self._turn_locks[person_id]:
            b = Brain(self, person_id)
            try:
                texts = b.on_event(event)
                self.turn_log.append((person_id, b.last))
            except Exception as e:
                log.warning("event turn failed: %s", e)
                texts = [fallback]
            for t in texts or [fallback]:
                self.send(person_id, t)
        return texts

    # ------------------------------------------------------------ tasks
    # Called from the task engine's own event-loop thread: anything that
    # runs a brain turn (its own asyncio loop) or blocks goes to a thread.
    def _background(self, fn, *args) -> threading.Thread:
        t = threading.Thread(target=fn, args=args, daemon=True,
                             name="donna-bg")
        t.start()
        return t

    def capability_server(self, person_id: str):
        """The same capability tools as an SDK MCP server (named "donna"),
        for background tasks. None when there are none."""
        tools = self.capability_tools(person_id)
        if not tools:
            return None
        if isinstance(tools, dict):
            return tools
        from claude_agent_sdk import create_sdk_mcp_server
        return create_sdk_mcp_server("donna", tools=list(tools))

    def self_handles(self) -> dict:
        """Each person's own handles: a task texting them isn't 'sending to
        someone else'."""
        out = {}
        for pid in persons.IDS:
            try:
                out[pid] = list(self.io.handles(pid)) if self.io else []
            except Exception as e:
                log.info("handles for %s unavailable: %s", pid, e)
                out[pid] = []
        return out

    def task_notify(self, person_id: str, text: str, kind: str = "info",
                    task_id: str = "", origin: str = "person"):
        """A task has news (progress, a question, the result). Per the
        routing rule (supervise.route) progress, results of Donna's own tasks and
        first failures stay inside: they go to the supervision inbox, which
        the control loop reads and the 2-hourly status sums up ("inbox").
        The rest Donna texts in her own voice (a brain event turn)."""
        text = str(text or "").strip()
        if not text:
            return None
        from . import supervise
        if supervise.route(kind, origin, text, self.settings) == "inbox":
            supervise.inbox("task", kind, text, person=person_id, task=task_id, origin=origin)
            # She still knows it when they ask; it just isn't texted.
            self.kb(person_id).add_message(
                "event", "Task update (not texted; in the 2-hourly status): " + text[:1500],
                kind="task")
            return "inbox"
        self.kb(person_id).add_message("event", "Task update: " + text[:1500],
                                       kind="task")
        event = ("One of their background tasks just reported this (texting "
                 "it is your job now):\n\"\"\"\n" + text[:3000] + "\n\"\"\"\n"
                 "Pass it on in your voice, per their style. If it's the "
                 "result, the text itself must carry the answer — the top "
                 "2-3 picks/findings with one detail each (the file has the "
                 "rest), or what was built and its live link — not just "
                 "'it's ready'. A file path means "
                 "nothing on a phone: send the file with send_file (PDFs, "
                 "images, decks) as well, never paste the path. If it's a "
                 "question for them, ask it plainly; if it left something for "
                 "them to decide (e.g. an unsent draft), ask in one line. If "
                 "it's a minor progress note, one short line.")
        self._background(self.event, person_id, event, text[:1500])
        return "text"

    def task_request_approval(self, person_id: str, task_id: str, kind: str,
                              summary: str) -> str:
        low = str(kind).lower()
        kind = "send" if any(w in low for w in ("send", "mail", "message",
                                                "email", "text")) else "spend"
        draft = self._draft_for(person_id, summary)
        if draft:
            summary = f"{summary}\nThe email:\n{draft[:1500]}"
        n = self.kb(person_id).add_approval(kind, summary, task_id=task_id)
        aid = f"{person_id}-{n}"
        what = ("send something to someone else" if kind == "send"
                else "spend money")
        show = self._draft_display(person_id, draft)
        self._background(
            self.event, person_id,
            f"Background task {task_id} is paused: it wants to {what} and "
            f"needs their yes first (approval {aid}): {summary}. Ask them in "
            "one short, natural text — say exactly what will happen (to "
            "whom / how much). " + show + " Don't call "
            "request_approval (it's already recorded); when they answer, "
            f"call resolve_approval with {aid}.",
            f"Quick check before I go ahead: {summary}. OK?")
        return aid

    def _draft_display(self, person_id: str, draft: str) -> str:
        """How the draft they must approve gets in front of them: quoted
        word for word when short; as a PDF (sent now) when long. Never just
        a summary."""
        if not draft:
            return ("If the summary carries a draft or message text, show it: "
                    f"up to {DRAFT_QUOTE_LINES} lines quoted word for word, "
                    "longer as a PDF with send_document — never a summary of "
                    "it.")
        head, _, body = draft.partition("\n\n")
        lines = [l for l in body.splitlines() if l.strip()]
        if len(lines) <= DRAFT_QUOTE_LINES and len(body) <= DRAFT_QUOTE_CHARS:
            return ("Quote the email in your text word for word — To, "
                    "Subject, then the body exactly as written (no "
                    "paraphrase, no trimming) — then ask.")
        subject = next((l.split(":", 1)[1].strip() for l in head.splitlines()
                        if l.lower().startswith("subject:")), "") or "Draft"
        try:
            from .tools import write_pdf
            md = (f"# {subject}\n\n" + "\n\n".join(
                f"**{l.split(':', 1)[0]}:** {l.split(':', 1)[1].strip()}"
                for l in head.splitlines() if ":" in l)
                + "\n\n---\n\n" + body.strip() + "\n")
            pdf = write_pdf(persons.get(person_id).workspace,
                            f"Draft - {subject}", md)
            ok, detail = self.send_file(person_id, pdf)
        except Exception as e:
            ok, detail = False, str(e)
        if ok:
            return ("The full email was just sent to them as a PDF: don't "
                    "paste it. Text who it's to, the subject and a one-line "
                    "gist, then ask.")
        log.info("draft PDF not sent (%s); quoting it", detail)
        return ("Quote the email in your text word for word (To, Subject, "
                "body) — it's long, so it may take two texts — then ask.")

    def _draft_for(self, person_id: str, summary: str) -> str:
        """A task wants to send an email draft: the draft itself (to,
        subject, text), so they OK what they can see. "" when none."""
        import re as _re
        m = _re.search(r"send_email_draft\W+(?:draft_id\W+)?([\w.-]+)|"
                       r"[Ss]end email ([\w.-]+)", summary or "")
        caps = self.capabilities()
        call = getattr(caps, "call", None) if caps else None
        if not m or not call:
            return ""
        try:
            draft = call(person_id, "email_read", {"id": m.group(1) or m.group(2)})
        except Exception:
            return ""
        if not draft or "failed" in draft[:60].lower() or \
                draft.startswith("No such"):
            return ""
        return draft

    def _with_draft(self, person_id: str, summary: str) -> str:
        draft = self._draft_for(person_id, summary)
        return f"{summary}\nThe email:\n{draft[:1500]}" if draft else summary

    def _make_tasks(self):
        if self.tasks is not None:
            return self.tasks
        try:
            from . import tasks as tmod
            self.tasks = tmod.TaskManager(
                self.root, self.task_notify, self.task_request_approval,
                model=self.settings.task_model,
                workspace_root=persons.workspace_root(),
                self_handles=self.self_handles(),
                capability_tools=self.capability_server)
        except Exception as e:
            log.warning("task runner unavailable: %s", e)
            self.tasks = None
        return self.tasks

    # ------------------------------------------------------------ proactive
    @property
    def escalator(self):
        """Calls them about due important reminders until acked."""
        if getattr(self, "_escalator", None) is None:
            from . import escalate
            self._escalator = escalate.Escalator(self)
        return self._escalator

    def reminders_tick(self, person_id: str, now: float = None) -> int:
        caps = self.capabilities()
        fn = getattr(caps, "due_reminders", None) if caps else None
        if not fn:
            return 0
        import datetime
        now = time.time() if now is None else now
        try:
            due = fn(person_id, datetime.datetime.fromtimestamp(now)) or []
        except Exception as e:
            log.warning("due_reminders failed: %s", e)
            return 0
        k = self.kb(person_id)
        done = list(k.get("reminded") or [])
        sent = 0
        for item in due:
            important = False
            if isinstance(item, dict):
                text = str(item.get("text") or item.get("title") or "")
                when = item.get("due") or item.get("when") or ""
                # id + due: a snoozed reminder comes due again
                key = (f"{item['id']}@{when}" if item.get("id") else
                       digest(f"{text}|{when}"))
                important = bool(item.get("important"))
            else:
                text, when, key = str(item), "", digest(str(item))
            if not text or key in done:
                continue
            done.append(key)
            k.set("reminded", done[-500:])      # once each, even on failure
            from . import supervise
            if not important and supervise.background_reminder(text) and \
                    supervise.mode(self.settings) != "live":
                # A watcher's check-in (Mac health, task watch, ...), not theirs:
                # Donna's supervision inbox, not a text.
                supervise.inbox("reminder", "notice", text, person=person_id)
                continue
            calling = False
            if important:
                try:
                    if self._set_for_quiet_hours(item, now):
                        item = dict(item, quiet_ok=True)   # a 6am wake-up
                    calling = self.escalator.start(person_id, item)
                except Exception as e:
                    log.warning("escalation not started: %s", e)
            if calling:
                every = self.settings.escalate_every_mins
                self.event(person_id, "An IMPORTANT reminder they set is due "
                           f"now: {text!r}" + (f" (due {when})" if when
                                               else "")
                           + ". Remind them in one short text, and say "
                           f"you'll FaceTime them every {every:g} min until "
                           "they pick up or reply \"ack\".",
                           f"Important: {text}. I'll FaceTime you every "
                           f"{every:g} min until you pick up or reply "
                           "\"ack\".")
            else:
                self.event(person_id, "A reminder they set is due now: "
                           f"{text!r}" + (f" (due {when})" if when else "")
                           + ". Remind them, in one short text.",
                           f"Reminder: {text}")
            sent += 1
        return sent

    def _set_for_quiet_hours(self, item: dict, now: float) -> bool:
        """An important reminder whose own time falls inside quiet hours
        (a 6am wake-up): that hour was picked on purpose, so its calls ring
        then instead of waiting for 8am. One that came due earlier and is
        still calling when quiet hours start is held as before."""
        due = item.get("due")
        try:
            at = due.timestamp() if hasattr(due, "timestamp") else now
        except (OverflowError, OSError, ValueError):
            at = now
        return quiet.in_window(self.settings, at)

    def _reflect_held(self) -> bool:
        try:
            from . import budget
            return bool(self.settings.budget_enabled
                        and budget.limited_until()
                        and budget.route("reflect", self.settings) != "free")
        except Exception as e:
            log.debug("budget check failed: %s", e)
            return False

    def reflect_tick(self, person_id: str, now: float = None) -> bool:
        k = self.kb(person_id)
        if reflect.due(k, self.settings, now):
            if self._reflect_held():
                return False        # Claude's limit is hit: wait, don't retry
            reflect.reflect(k, self.settings.reflect_model)
            return True
        return False

    def brief_waiting(self, person_id: str, now: float = None) -> bool:
        """Today's morning summary is due and hasn't gone out yet."""
        s = self.settings
        if not s.daily_brief:
            return False
        now = time.time() if now is None else now
        lt = quiet.local(now, s)
        return int(s.daily_brief_hour) <= lt.hour < \
            int(s.daily_brief_latest_hour) and \
            self.kb(person_id).get("brief_day") != lt.strftime("%Y-%m-%d")

    def daily_brief_tick(self, person_id: str, now: float = None) -> bool:
        """After quiet hours: the morning summary (once a day, from
        daily_brief_hour), then whatever was held overnight. Runs in the
        background so one person's summary never waits on the other's."""
        now = time.time() if now is None else now
        if quiet.in_window(self.settings, now):
            return False
        k = self.kb(person_id)
        brief = self.brief_waiting(person_id, now)
        if not brief and not quiet.queued(k):
            return False
        if brief:
            k.set("brief_day", quiet.local(now, self.settings)
                  .strftime("%Y-%m-%d"))
        self._background(self.morning, person_id, brief, now)
        return True

    def proactive_tick(self) -> int:
        """Task actions the proactive control loop (proactive.py, run by
        launchd) asked for: restarts, nudges, follow-up tasks."""
        from . import proactive
        return proactive.consume_requests(self)

    def send_prepared_brief(self, person_id: str, now: float) -> list:
        """The proactive loop's prepared 8am briefing (built at 7:40), sent
        as is plus its PDF. [] if there's none (the summary turn runs)."""
        from . import proactive
        if person_id != proactive._pid():
            return []
        meta = proactive.prepared_brief(now, wait=10 * 60)
        if not meta or not meta.get("text"):
            return []
        if not self.send(person_id, meta["text"]):
            return []
        proactive.mark_brief_sent(meta)
        if meta.get("pdf") and os.path.isfile(meta["pdf"]):
            ok, detail = self.send_file(person_id, meta["pdf"])
            if not ok:
                log.warning("briefing PDF not sent: %s", detail)
        return [meta["text"]]

    def morning(self, person_id: str, brief: bool = True,
                now: float = None) -> list:
        """Text the morning summary (brief) or just what quiet hours held,
        then send held files and AJAP's held texts (verbatim: they carry
        reply codes). Returns the texts of the summary turn."""
        now = time.time() if now is None else now
        k = self.kb(person_id)
        held = quiet.take(k)
        texts = []
        if brief:
            since = float(k.get("brief_at") or 0)
            since = max(since or now - 16 * 3600, now - 36 * 3600)
            k.set("brief_at", now)
            try:
                texts = self.send_prepared_brief(person_id, now)
            except Exception as e:
                log.warning("prepared briefing failed: %s", e)
                texts = []
            if not texts:
                facts = morning.gather(self, person_id, since, held)
                texts = self.event(person_id,
                                   morning.prompt(self, person_id, since,
                                                  facts, now),
                                   morning.fallback(facts))
        elif quiet.describe(held):
            lines = quiet.describe(held, self.settings)
            texts = self.event(
                person_id, "Quiet hours (midnight-8am) held these texts for "
                "them; pass on what still matters in one short text, "
                "skip what's stale:\n" + lines,
                "While you were asleep:\n" + lines)
        files = [it["path"] for it in held if it.get("kind") == "file"
                 and it.get("source") != "ajap" and it.get("path")]
        ajap_texts, ajap_files = morning.ajap_texts(held)
        for path in dict.fromkeys(files + ajap_files):
            if os.path.isfile(path):
                ok, detail = self.send_file(person_id, path)
                if not ok:
                    log.warning("held file not sent: %s", detail)
        if ajap_texts:
            self.send_ajap_held(person_id, ajap_texts)
        return texts

    def send_ajap_held(self, person_id: str, texts: list) -> None:
        """AJAP's overnight texts: one text when short, else a PDF."""
        joined = "\n\n———\n\n".join(texts)
        if len(texts) == 1 or len(joined) <= 1500:
            self.send(person_id, joined)
            return
        try:
            from .tools import write_pdf
            pdf = write_pdf(persons.get(person_id).workspace,
                            "AJAP overnight messages",
                            "# AJAP overnight messages\n\n" + "\n\n---\n\n"
                            .join(texts))
            ok, _ = self.send_file(person_id, pdf)
        except Exception as e:
            log.warning("AJAP overnight PDF failed: %s", e)
            ok = False
        if ok:
            self.send(person_id, f"AJAP had {len(texts)} messages for you "
                      "overnight: they're in that PDF (reply codes too).")
        else:
            self.send(person_id, joined)

    def signin_tick(self, now: float = None, every: float = 6 * 3600) -> list:
        """Proactive: a Graph/Google token that no longer refreshes starts a
        sign-in by text before anyone needs it (only for services that were
        connected; never-connected ones aren't nagged about)."""
        now = time.time() if now is None else now
        if now - self._last_signin_check < every:
            return []
        self._last_signin_check = now
        started = []
        checks = []
        try:
            from . import _cap_google as g
            from . import _cap_msgraph as ms
            checks = [("outlook", ms.has_token, ms.access_token, ms.GraphAuthError),
                      ("google", g.has_token, g.access_token, g.GoogleAuthError)]
        except Exception as e:
            log.info("sign-in check unavailable: %s", e)
        for pid in persons.IDS:
            for svc, has, token, err in checks:
                caps = self.capabilities()
                route = getattr(caps, "calendar_backend", None)
                if svc == "google" and route and route(pid) != "google":
                    continue
                try:
                    if not has(pid):
                        continue
                    token(pid)
                except err as e:
                    from . import supervise
                    if supervise.mode(self.settings) != "live":
                        # A "needs you" item in the status, not a sign-in text out of nowhere.
                        name = "Outlook" if svc == "outlook" else "Google"
                        supervise.inbox("signin", "needs", f"{name} sign-in expired: text "
                                        f"\"sign in to {name}\" when you have a minute", person=pid)
                    else:
                        self.signin.needed(pid, svc, request="", detail=str(e))
                    started.append((pid, svc))
                except Exception as e:
                    log.info("token check %s/%s: %s", pid, svc, e)
        return started

    def agents_tick(self, now: float = None, every: float = 6 * 3600,
                    list_agents=None) -> list:
        """A launchd job Donna set up for someone (com.donna.*) that keeps
        failing: tell its owner once per new failure, so it gets fixed."""
        now = time.time() if now is None else now
        if now - getattr(self, "_last_agents_check", 0.0) < every:
            return []
        self._last_agents_check = now
        from . import agents
        told = []
        for a in agents.failing((list_agents or agents.list_agents)()):
            pid = a["person"]
            if pid not in persons.IDS:
                continue
            k = self.kb(pid)
            seen = dict(k.get("agent_failures") or {})
            key = f"{a['label']}:{a['last_exit']}"
            if seen.get(a["label"]) == key:
                continue
            seen[a["label"]] = key
            k.set("agent_failures", seen)
            tail = agents.log_tail(a["log"]) if a["log"] else ""
            from . import supervise
            if supervise.mode(self.settings) != "live":
                # Donna's to fix (the control loop restarts
                # failed jobs), not a text; the supervisor log has it.
                supervise.inbox("launchd", "notice", f"launchd job {a['label']} keeps failing "
                                f"(exit {a['last_exit']})", person=pid, log=tail[-500:])
                continue
            self._background(
                self.event, pid,
                f"A background job you set up for them on this Mac keeps "
                f"failing: launchd job {a['label']} (runs "
                f"{a['program'][:200]}), last exit code {a['last_exit']}."
                + (f" End of its log:\n{tail}\n" if tail else " ")
                + "Tell them in one short text what's broken, in plain "
                "words, and offer to fix it (a task can). Don't change or "
                "remove the job yourself without their yes.",
                f"Heads up: the {a['label']} job I set up keeps failing "
                f"(exit {a['last_exit']}). Want me to fix it?")
            told.append((pid, a["label"]))
        return told

    def strangers_tick(self) -> None:
        if not hasattr(self.io, "strangers"):
            return
        state = self.kb(persons.owner())
        cursor = state.get("strangers_cursor")
        top = self.io.max_rowid()
        if cursor is not None:
            known = [h for pid in persons.IDS for h in self.io.handles(pid)]
            for who in self.io.strangers(known, int(cursor)):
                log.info("ignoring a message from %s (not one of Donna's "
                         "people)", who)
        state.set("strangers_cursor", top)

    # ------------------------------------------------------------ loops
    def _worker(self, person_id: str) -> None:
        try:
            with self.gate.shared():
                self.replay_inflight(person_id)
        except Exception as e:
            log.warning("replay failed for %s: %s", person_id, e)
        while not self.stop.is_set():
            # The loops stay thin: after a hot deploy the next pass (a
            # method looked up on the swapped class) is already new code.
            with self.gate.shared():    # a hot deploy waits for this pass
                self._poll_pass(person_id)
            self.stop.wait(max(1.0, float(self.settings.poll_secs)))

    def _poll_pass(self, person_id: str) -> None:
        try:
            self.poll_person(person_id)
        except Exception as e:
            log.exception("poll failed for %s: %s", person_id, e)
        try:
            self.live_inbox_tick(person_id)
        except Exception as e:
            log.warning("Live Manager inbox failed for %s: %s", person_id, e)
        try:
            self.ajap_service(person_id)
        except Exception as e:
            log.warning("AJAP service failed: %s", e)

    def _housekeeping(self) -> None:
        last_rem = 0.0
        while not self.stop.is_set():
            with self.gate.shared():
                last_rem = self._housekeeping_pass(last_rem)
            self.stop.wait(15.0)

    def _housekeeping_pass(self, last_rem: float) -> float:
        now = time.time()
        if now - last_rem >= float(self.settings.reminders_every_secs):
            last_rem = now
            for pid in persons.IDS:
                for fn in (self.reminders_tick, self.daily_brief_tick):
                    try:
                        fn(pid)
                    except Exception as e:
                        log.warning("%s failed: %s", fn.__name__, e)
            try:
                self.strangers_tick()
            except Exception as e:
                log.info("strangers check failed: %s", e)
            try:
                self.signin_tick()
            except Exception as e:
                log.info("sign-in check failed: %s", e)
            try:
                self.agents_tick()
            except Exception as e:
                log.info("job check failed: %s", e)
            try:
                self.proactive_tick()
            except Exception as e:
                log.info("proactive requests failed: %s", e)
        try:
            self.ensure_call_thread()
        except Exception as e:
            log.info("call thread not started: %s", e)
        try:
            self.ensure_instagram_thread()
        except Exception as e:
            log.info("instagram thread not started: %s", e)
        try:
            self.ensure_engine_thread()
        except Exception as e:
            log.info("engine monitor not started: %s", e)
        if self.ajap_host is not None:
            try:
                self.ajap_host.housekeeping()
            except Exception as e:
                log.info("AJAP housekeeping failed: %s", e)
        for pid in persons.IDS:
            try:
                self.reflect_tick(pid)
                self.kb(pid).expire_approvals()
            except Exception as e:
                log.warning("reflect failed for %s: %s", pid, e)
        return last_rem

    def start_threads(self) -> list:
        threads = [threading.Thread(target=self._worker, args=(pid,),
                                    name=f"donna-{pid}", daemon=True)
                   for pid in persons.IDS]
        threads.append(threading.Thread(target=self._housekeeping,
                                        name="donna-housekeeping",
                                        daemon=True))
        for t in threads:
            t.start()
        self.ensure_call_thread()
        self.ensure_engine_thread()
        return threads

    def ensure_engine_thread(self) -> None:
        """The Claude/Codex monitor (engine.py): probes Claude every few
        minutes, flips to Codex early and back after the reset. Its own
        thread, so a slow probe never holds up reminders."""
        if not self._real_messages() or self.stop.is_set():
            return
        t = getattr(self, "_engine_thread", None)
        if t is not None and t.is_alive():
            return
        self._engine_thread = threading.Thread(target=self._engine_watcher,
                                               name="donna-engine", daemon=True)
        self._engine_thread.start()

    def _engine_watcher(self) -> None:
        from . import engine
        seen = None
        while not self.stop.is_set():
            try:
                did = engine.monitor_tick()
                if did not in ("wait", "claude ok", "off", "forced"):
                    log.info("engine monitor: %s", did)
                now = engine.current()
                if seen is not None and now != seen:
                    # Parked tasks don't wait for the reset: the other engine takes them now.
                    woke = getattr(self.tasks, "resume_held", lambda w: [])(f"now on {now}")
                    if woke:
                        log.info("engine switched to %s; resumed tasks %s", now, woke)
                seen = now
            except Exception as e:
                log.warning("engine monitor failed: %s", e)
            self.stop.wait(30.0)

    def ensure_call_thread(self) -> None:
        """Start the donna-calls thread if it isn't running; housekeeping
        calls this too, so a hot deploy switches calls on without a
        restart."""
        if not self._real_messages() or self.stop.is_set():
            return
        t = self._call_thread
        if t is not None and t.is_alive():
            return
        self._call_thread = threading.Thread(target=self._call_watcher,
                                             name="donna-calls", daemon=True)
        self._call_thread.start()

    def _call_watcher(self) -> None:
        """Answer FaceTime calls (calls.py); a thin loop, so hot deploys
        run new code on the next pass."""
        while not self.stop.is_set():
            self._call_pass()
            self.stop.wait(float(getattr(self.settings, "call_poll_secs",
                                         1.0) or 1.0))

    def _call_pass(self) -> None:
        if not getattr(self.settings, "facetime_calls", False):
            return
        try:
            if self.calls is None:
                from . import calls
                self.calls = calls.CallWatcher(self)
            self.calls.poll()
        except Exception as e:
            log.warning("call watcher: %s", e)
            self.stop.wait(10)
        try:        # stuck audio, the shut lid, an orphaned ring
            from . import callguard
            callguard.tick(self)
        except Exception as e:
            log.warning("call guard: %s", e)
        try:        # a "pickup" that was FaceTime's voicemail: keep calling
            from . import voicemail
            voicemail.tick(self)
        except Exception as e:
            log.warning("voicemail check: %s", e)
        try:
            self.escalator.tick()
        except Exception as e:
            log.warning("escalation tick: %s", e)
        try:        # the display up while a call rings or runs (lid shut)
            if self.escalator.ringing or (self.calls is not None
                                          and self.calls.active()):
                from . import facetime
                facetime.keep_awake()
        except Exception as e:
            log.info("keep awake: %s", e)

    def ensure_instagram_thread(self) -> None:
        """Start the donna-instagram thread (instagram.py: DMs as a third
        channel, the optional DJ reel queue, the tech feed) if it's switched on
        and not running; housekeeping calls this, so a deploy turns it on
        without a restart."""
        if not self._real_messages() or self.stop.is_set() or \
                not getattr(self.settings, "instagram", False):
            return
        t = self._ig_thread
        if t is not None and t.is_alive():
            return
        self._ig_thread = threading.Thread(target=self._instagram_watcher,
                                           name="donna-instagram",
                                           daemon=True)
        self._ig_thread.start()

    def _instagram_watcher(self) -> None:
        """A thin loop; the browser lives on this thread (sync Playwright),
        so the Channel is built and closed here."""
        try:
            while not self.stop.is_set() and \
                    getattr(self.settings, "instagram", False):
                with self.gate.shared():
                    self._instagram_pass()
                self.stop.wait(1.5)     # the Channel paces its own polls
        finally:
            if self.instagram is not None:
                self.instagram.close()
                self.instagram = None

    def _instagram_pass(self) -> None:
        try:
            if self.instagram is None:
                from . import instagram
                self.instagram = instagram.Channel(self)
            self.instagram.tick()
        except Exception as e:
            log.warning("instagram: %s: %s", type(e).__name__, e)
            if self.instagram is not None:
                self.instagram.close()      # a fresh browser next pass
            self.stop.wait(60)

    # ------------------------------------------------------------ deploys
    def deploy_tick(self, now: float = None) -> None:
        """From the main loop: apply a new deploy request (hotreload.py);
        once idle, restart for changes that can't be hot-swapped."""
        now = time.time() if now is None else now
        if now - self._last_deploy_check < DEPLOY_CHECK_SECS:
            return
        self._last_deploy_check = now
        req = hotreload.read_json(hotreload.request_path(self.root))
        if req and req.get("id") and not os.path.exists(
                hotreload.result_path(self.root, str(req["id"]))):
            self.apply_deploy(req)
        if self.restart_wanted and not self.stop.is_set() and \
                now - self._last_idle_check >= IDLE_CHECK_SECS:
            self._last_idle_check = now
            self.idle_restart_check(now)

    def apply_deploy(self, req: dict) -> dict | None:
        """Reload the FRONT modules the deploy changed (between turns, all
        or nothing) and queue an idle restart for CORE ones. Writes the
        result file the deploy CLI waits on. None: a reply is still being
        written; tried again on the next tick."""
        rid = str(req["id"])
        hot = [m for m in req.get("hot") or [] if m in hotreload.FRONT]
        core = list(req.get("core") or [])
        res = {"id": rid, "pid": os.getpid(), "commit": req.get("commit"),
               "reloaded": [], "ok": True, "error": ""}
        if hot:
            if not self.gate.acquire(RELOAD_WAIT):
                if time.time() - float(req.get("at") or 0) < 600:
                    log.info("deploy %s: waiting for a reply to finish", rid)
                    return None
                res.update(ok=False, error="replies kept running for 10 "
                           "minutes; not reloaded")
            else:
                try:
                    res["reloaded"] = hotreload.reload_modules(hot)
                    hotreload.swap_class(self)
                except Exception as e:
                    log.exception("hot deploy %s failed; old code kept", rid)
                    res.update(ok=False, error=f"{type(e).__name__}: {e}")
                finally:
                    self.gate.release()
                if res["ok"]:
                    try:
                        self._after_reload()
                    except Exception as e:
                        log.warning("after-reload step failed: %s", e)
            if not res["ok"]:       # the code on disk is new: load it by restart
                core.append("(hot reload failed: " + res["error"][:200] + ")")
        if core:
            if not self.restart_wanted:
                self.restart_since = time.time()
            self.restart_wanted = sorted(set(self.restart_wanted or [])
                                         | set(core))
        res["restart_pending"] = self.restart_wanted or []
        res["at"] = time.time()
        if res["ok"] and req.get("commit"):
            self.loaded["commit"] = req["commit"]
        self.loaded["deploys"] = (self.loaded.get("deploys", []) + [
            {"id": rid, "at": res["at"], "ok": res["ok"],
             "reloaded": len(res["reloaded"])}])[-20:]
        log.info("deploy %s: %s, reloaded %d module(s)%s", rid,
                 "ok" if res["ok"] else "FAILED " + res["error"],
                 len(res["reloaded"]),
                 f"; restart when idle for {len(self.restart_wanted)} file(s)"
                 if self.restart_wanted else "")
        hotreload.write_json(hotreload.result_path(self.root, rid), res)
        hotreload.log_deploy(self.root, res)
        self.write_live()
        return res

    def idle_reason(self, now: float = None) -> str:
        """Why a restart now would interrupt something ("" = idle): a
        reply being written, a task at work (or asking them, for its first
        hour), an AJAP run applying, a sign-in in progress. Once a restart
        is overdue (RESTART_MAX_WAIT) queued and running tasks don't count:
        they resume after it."""
        now = time.time() if now is None else now
        overdue = self.restart_overdue(now)
        if self.gate.busy:
            return "writing a reply"
        calls = getattr(self, "calls", None)
        if calls is not None and calls.active():
            return "on a FaceTime call"
        # a roadmap being made (donna/_ajap_tools.py ajap_roadmap): its thread
        # would die with the process and its result never come
        for pid, t in (self.__dict__.get("_roadmap_threads") or {}).items():
            if t.is_alive():
                return f"making an AJAP roadmap for {pid}"
        # likewise AJAP outreach being researched (ajap_outreach prepare)
        for pid, t in (self.__dict__.get("_outreach_threads") or {}).items():
            if t.is_alive():
                return f"preparing AJAP outreach for {pid}"
        esc = getattr(self, "_escalator", None)
        if esc is not None and esc.busy():
            return esc.busy()
        store = getattr(self.tasks, "store", None)
        if store is not None:
            try:
                for t in store.in_states(("queued", "running",
                                          "waiting_approval",
                                          "waiting_input")):
                    if t["state"] == "waiting_input" and now - float(
                            t["updated"] or 0) > ASKING_BUSY_SECS:
                        continue        # resumed after, answer kept
                    if overdue and t["state"] in ("queued", "running"):
                        continue        # resumed from its session after
                    return (f"task \"{t['title']}\" is "
                            + t["state"].replace("_", " "))
            except Exception as e:
                return f"tasks unreadable ({e})"
        host = self.ajap_host
        for pid in persons.IDS:
            name = persons.get(pid).name
            try:
                if host is not None and host.is_running(pid) and \
                        not host.is_paused(pid) and not _ajap_resting(host, pid):
                    return f"AJAP is applying for {name}"
            except Exception as e:
                log.info("AJAP state unknown: %s", e)
            try:
                if self.signin.pending(pid):
                    return f"a sign-in for {name} is in progress"
            except Exception as e:
                log.info("sign-in state unknown: %s", e)
        return ""

    def restart_overdue(self, now: float = None) -> bool:
        now = time.time() if now is None else now
        if not self.restart_wanted:
            return False
        if not self.restart_since:
            # queued by code from before the clock existed (a hot-reloaded
            # daemon, or the old apply_deploy frame): it starts now
            self.restart_since = now
        return now - self.restart_since >= RESTART_MAX_WAIT

    def idle_restart_check(self, now: float = None) -> bool:
        """Idle on two checks in a row: stop, so launchd starts the new
        code (tasks resume from their sessions). True when stopping."""
        now = time.time() if now is None else now
        why = self.idle_reason(now)
        if why:
            self._idle_seen = 0.0
            if why != self.restart_blocker:
                self.restart_blocker = why
                self.write_live()
            return False
        if not self._idle_seen:
            self._idle_seen = now
            return False
        if not self.gate.acquire(5.0):      # held until the process exits
            return False
        log.info("idle: restarting to load %s%s", ", ".join(self.restart_wanted),
                 f" (waited {(now - self.restart_since) / 3600:.0f}h; running "
                 "tasks resume after)" if self.restart_overdue(now) else "")
        self.restart_exit = True
        self.stop.set()
        return True

    def write_live(self) -> None:
        try:
            hotreload.write_json(hotreload.live_path(self.root), {
                "pid": os.getpid(), "hot_reload": True,
                "started": self.loaded.get("at"),
                "commit": self.loaded.get("commit"),
                "deploys": self.loaded.get("deploys", [])[-5:],
                "restart_pending": self.restart_wanted or [],
                "restart_waiting_on": self.restart_blocker
                if self.restart_wanted else "",
                "restart_pending_since": self.restart_since
                if self.restart_wanted else 0,
                "updated": time.time()})
        except OSError as e:
            log.info("live.json not written: %s", e)

    def shutdown(self) -> None:
        self.stop.set()
        if getattr(self, "calls", None) is not None:
            try:
                self.calls.shutdown()
            except Exception as e:
                log.warning("call shutdown failed: %s", e)
        if self.ajap_host is not None:
            try:
                self.ajap_host.shutdown()
            except Exception as e:
                log.warning("AJAP host shutdown failed: %s", e)
        self.signin.shutdown()
        if self._real_messages():
            self.install_quiet_hook(False)
        fn = getattr(self._caps, "set_auth_handler", None)
        if fn:
            fn(None)
        if self.tasks is not None:
            try:
                self.tasks.shutdown()
            except Exception as e:
                log.warning("task shutdown failed: %s", e)
        for k in list(self._kbs.values()):
            try:
                k.close()
            except Exception:
                pass


def _keep_awake() -> subprocess.Popen | None:
    """caffeinate as our child: no idle/system sleep while Donna runs; it
    exits by itself when this process does (-w)."""
    try:
        return subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w",
                                 str(os.getpid())],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning("caffeinate not started: %s", e)
        return None


def ajap_config_for(person_id: str):
    """AJAP's effective config for a Donna person. From AJAP's household
    (data/people.json) when they're in it; else a stand-in person with their
    own AJAP folder (data/people/<id>/). The Contacts name and first handle
    from Donna's people.json fill in what AJAP doesn't set."""
    from ajap import people
    household = people.Household.load()
    shared = household.shared_config()
    who = persons.get(person_id)
    person = household.get(person_id)
    if person is None:
        person = people.Person(person_id, name=who.name,
                               imessage_contact=who.contact,
                               imessage_handle=(who.handles or ("",))[0])
    cfg = person.config(shared)
    if not str(getattr(cfg, "imessage_contact", "") or "").strip():
        cfg.imessage_contact = who.contact
    if not str(getattr(cfg, "imessage_handle", "") or "").strip() and \
            who.handles:
        cfg.imessage_handle = who.handles[0]
    return cfg


def run(root: str = None) -> int:
    """The daemon's main: lock, keep awake, serve until SIGTERM/SIGINT."""
    from . import llm
    from .messages import MessagesIO
    llm.strip_api_env()
    root = root or settingsmod.data_root()
    try:
        ids = persons.IDS
    except persons.NotConfigured as e:
        log.error("%s", e)
        print(e, file=sys.stderr)
        return 2
    owner = lockmod.OwnerLock(root)
    if not owner.acquire():
        log.error("Donna is already running (pid %s)", lockmod.owner_pid(root))
        return 1
    caf = _keep_awake()
    donna = Donna(root=root)
    configs = {pid: donna.ajap_cfg(pid) for pid in ids}
    if any(c is None for c in configs.values()):
        log.error("no Messages settings for %s (check data/donna/people.json "
                  "and data/people.json)",
                  ", ".join(p for p, c in configs.items() if c is None))
        owner.release()
        return 2
    donna.io = MessagesIO(configs)
    donna.install_quiet_hook()          # AJAP's texts respect quiet hours
    if not donna.io.readable():
        from ajap import chatdb
        log.error("cannot read Messages: %s", chatdb.fda_help())
    donna._make_tasks()
    donna.start_ajap_host()
    signal.signal(signal.SIGTERM, lambda *a: donna.stop.set())
    signal.signal(signal.SIGINT, lambda *a: donna.stop.set())
    log.info("Donna is up (pid %d, code %s): %s", os.getpid(),
             donna.loaded.get("commit") or "?",
             ", ".join(persons.get(p).name for p in persons.IDS))
    donna.write_live()
    donna.start_threads()
    try:
        while not donna.stop.is_set():
            donna.stop.wait(1.0)
            try:
                donna.deploy_tick()     # hot deploys (hotreload.py)
            except Exception as e:
                log.warning("deploy check failed: %s", e)
    finally:
        # Let a reply being written go out first (the cursor is already
        # past it; replay_inflight covers a kill).
        if not donna.restart_exit and not donna.gate.acquire(DRAIN_SECS):
            log.warning("stopping mid-reply; it is answered after the start")
        donna.shutdown()
        if caf is not None and caf.poll() is None:
            caf.terminate()
        owner.release()
        log.info("Donna stopped%s", " to restart into new code"
                 if donna.restart_exit else "")
    return 0
