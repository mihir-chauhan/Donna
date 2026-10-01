"""callguard: stuck audio behind a permission pop-up, the shut lid, a ring
left behind by an escalation that ended mid-dial. Nothing real is touched:
no IOKit, no AX, no audio, no FaceTime."""
import types

import pytest

from donna import callguard, escalate, facetime

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401
from tests.test_donna_escalate import (T0, FakeCalls,  # noqa: F401
                                       FakeDialer, clock, donna, esc, run)


@pytest.fixture(autouse=True)
def _live_texts(monkeypatch):
    """These tests cover the texting path (task_updates = "live"); the
    default quiet routing to Donna's inbox is in test_donna_supervise.py."""
    from donna import supervise
    monkeypatch.setattr(supervise, "mode", lambda s=None: "live")


REAL_AUDIO_STUCK = callguard.audio_stuck     # conftest stubs it per test
REAL_ON_AC = callguard.on_ac


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch):
    monkeypatch.setattr(callguard.time, "sleep", lambda s: None)


# ------------------------------------------------------------ the shut lid
class Mac:
    """A lid-shut Mac as powerd runs it: clearing the bit while awake with
    the bit set puts it to sleep (and powerd sets the bit again); a wake
    with the bit still set is followed by powerd's clear, i.e. sleep."""

    def __init__(self, lid=True, dark=False, bit=True):
        self.lid, self.is_dark, self.bit = lid, dark, bit
        self.calls = []

    def set_bit(self, disable):
        self.calls.append(("bit", disable, "dark" if self.is_dark else "awake"))
        if not disable and self.bit and not self.is_dark:
            self.is_dark = True         # the kernel looks at the lid: sleep
            return True                 # (powerd sets the bit on the way)
        self.bit = disable
        return True

    def wake(self, *a):
        self.calls.append(("wake",))
        self.is_dark = False

    def stays_awake(self):
        """powerd's clear ~10 s after a wake: a no-op if already clear."""
        if self.bit:
            self.bit, self.is_dark = True, True
        return not self.is_dark


@pytest.fixture
def mac(monkeypatch):
    m = Mac()
    monkeypatch.setattr(facetime, "lid_closed", lambda: m.lid)
    monkeypatch.setattr(facetime, "dark", lambda caps=None: m.is_dark)
    monkeypatch.setattr(facetime, "_declare_activity", m.wake)
    monkeypatch.setattr(callguard, "_clamshell_bit", m.set_bit)
    monkeypatch.setattr(callguard, "on_ac", lambda: True)
    return m


def test_lid_open_touches_nothing(mac):
    mac.lid = False
    assert callguard.hold_lid_awake() is True
    assert mac.calls == []


def test_dark_mac_is_woken_with_the_bit_cleared_first(mac):
    mac.is_dark = True
    assert callguard.hold_lid_awake() is True
    assert mac.calls == [("bit", False, "dark"), ("wake",)]
    assert mac.stays_awake()            # powerd's clear is now a no-op


def test_awake_mac_about_to_sleep_is_settled_before_the_call(mac):
    assert callguard.hold_lid_awake() is True
    assert mac.calls == [("bit", False, "awake"), ("bit", False, "dark"),
                         ("wake",)]
    assert mac.stays_awake()


def test_plain_wake_would_have_slept_again(mac):
    mac.is_dark = True
    mac.wake()                          # what caffeinate -u alone did
    assert not mac.stays_awake()


def test_already_held_mac_is_left_alone(mac):
    mac.bit = False
    assert callguard.hold_lid_awake() is True
    assert ("wake",) not in mac.calls and not mac.is_dark


def test_a_mac_that_stays_dark_reports_it(mac, monkeypatch):
    mac.is_dark = True
    monkeypatch.setattr(facetime, "_declare_activity", lambda *a: None)
    ticks = iter(range(1000))
    monkeypatch.setattr(callguard.time, "monotonic", lambda: next(ticks))
    assert callguard.hold_lid_awake() is False


# ------------------------------------------------------------ stuck audio
class Prompt:
    def __init__(self, text):
        self.text, self.pressed = text, []


@pytest.fixture
def screen(monkeypatch):
    """Pop-ups on the screen, and audio that hangs while one is up."""
    sc = types.SimpleNamespace(prompts=[], probes=0, hung=None, waits=[])
    monkeypatch.setattr(callguard, "prompts",
                        lambda: [(p.text, p) for p in sc.prompts])
    monkeypatch.setattr(facetime, "find_control",
                        lambda win, labels: (win, "AXPress"))

    def press(win, act):
        win.pressed.append(act)
        sc.prompts.remove(win)
        return True
    monkeypatch.setattr(facetime, "perform", press)

    def stuck(device, timeout=12.0):
        sc.probes += 1
        sc.waits.append(timeout)
        if callable(sc.hung):
            return sc.hung(timeout)
        return bool(sc.prompts) if sc.hung is None else sc.hung
    monkeypatch.setattr(callguard, "audio_stuck", stuck)
    return sc


NOW = T0 + 3600                 # late morning: no quiet hours
CHROME = ("alert “Google Chrome” would like to access the microphone. Once "
          "Chrome has access, websites will be able to ask you for access.")


def test_another_apps_mic_prompt_is_denied_and_audio_comes_back(screen):
    p = Prompt(CHROME)
    screen.prompts.append(p)
    assert callguard.unblock_audio("BlackHole 16ch") == ""
    assert p.pressed == ["AXPress"] and screen.prompts == []


@pytest.mark.parametrize("app", ["Donna Ears", "python3.12"])
def test_donnas_own_prompts_are_left_for_a_person(screen, app):
    p = Prompt(f"alert “{app}” would like to access the microphone.")
    screen.prompts.append(p)
    why = callguard.unblock_audio("BlackHole 16ch")
    assert p.pressed == [] and "audio is stuck" in why and app in why


def test_other_pop_ups_are_never_pressed(screen):
    p = Prompt("alert “Terminal” would like to control this computer.")
    screen.prompts.append(p)
    assert callguard.dismiss_mic_prompt() == "" and p.pressed == []


def test_working_audio_presses_nothing(screen):
    assert callguard.unblock_audio("BlackHole 16ch") == ""
    assert screen.probes == 1


def test_audio_probe_times_out_as_stuck(monkeypatch):
    def hang(cmd, timeout, capture_output):
        raise callguard.subprocess.TimeoutExpired(cmd, timeout)
    monkeypatch.setattr(callguard.subprocess, "run", hang)
    assert REAL_AUDIO_STUCK("BlackHole 16ch") is True
    monkeypatch.setattr(callguard.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=1))
    assert REAL_AUDIO_STUCK("No Such Device") is False


def test_on_ac_reads_the_power_source(monkeypatch):
    def batt(text):
        monkeypatch.setattr(
            callguard.subprocess, "run",
            lambda *a, **k: types.SimpleNamespace(stdout=text))
    batt("Now drawing from 'AC Power'\n -InternalBattery-0\t100%; charged")
    assert REAL_ON_AC() is True
    batt("Now drawing from 'Battery Power'\n -InternalBattery-0\t80%")
    assert REAL_ON_AC() is False

    def broken(*a, **k):
        raise OSError("no pmset")
    monkeypatch.setattr(callguard.subprocess, "run", broken)
    assert REAL_ON_AC() is False                 # unknown: don't hold


# ------------------------------------------------------------ before a call
def test_a_mac_that_isnt_ready_means_no_dial_and_a_text_saying_why(
        donna, esc, clock):
    esc.dialer.ready = lambda s: "my Mac's lid is closed, so it's half asleep"
    esc.call_now("alex", "they asked")
    run(donna, esc, clock, 5)
    assert esc.dialer.placed == [] and esc.ringing is None
    wont = [t for t in donna.io.texts("alex") if "wouldn't go through" in t]
    assert len(wont) == 1 and "lid is closed" in wont[0]


def test_stuck_audio_never_stops_the_dial(mac, screen, donna):
    """A 6am wake-up that rings and drops on pickup still wakes him."""
    mac.lid = False
    screen.hung = True
    assert callguard.ready(donna.settings) == ""
    assert screen.probes >= 1


def test_ready_on_battery_leaves_the_lid_alone_and_skips_a_dark_probe(
        mac, screen, donna, monkeypatch):
    """Lid shut, on battery (in a bag): the call gets the plain wake it
    always got and the Mac sleeps again; nothing holds it awake."""
    monkeypatch.setattr(callguard, "on_ac", lambda: False)
    mac.is_dark = True
    assert callguard.ready(donna.settings) == ""
    assert mac.calls == [] and mac.is_dark and screen.probes == 0


def test_an_ack_while_getting_ready_sends_no_failure_text(donna, esc, clock):
    def ready(settings):
        esc.ack_text("alex", "never mind")
        return "my Mac's audio is stuck"
    esc.dialer.ready = ready
    esc.call_now("alex", "they asked")
    run(donna, esc, clock, 5)
    assert esc.dialer.placed == [] and esc.ringing is None
    assert not [t for t in donna.io.texts("alex") if "wouldn't go" in t]


def test_ready_says_the_lid_when_the_mac_stays_dark(mac, screen, donna,
                                                    monkeypatch):
    mac.is_dark = True
    monkeypatch.setattr(facetime, "_declare_activity", lambda *a: None)
    monkeypatch.setattr(facetime, "trusted", lambda: True)
    ticks = iter(range(1000))
    monkeypatch.setattr(callguard.time, "monotonic", lambda: next(ticks))
    assert "lid is closed" in callguard.ready(donna.settings)
    assert screen.probes == 0                    # no audio probe while dark


def test_ready_holds_the_lid_then_checks_audio(mac, screen, donna):
    mac.is_dark = True
    assert callguard.ready(donna.settings) == ""
    assert ("wake",) in mac.calls and screen.probes == 1
    donna.settings.lid_shut_awake = False
    mac.calls.clear()
    mac.is_dark = True
    callguard.ready(donna.settings)
    assert mac.calls == []


# ------------------------------------------------------------ orphaned ring
def test_ack_while_dialing_hangs_up_and_frees_the_line(donna, esc, clock):
    """Oct 1, 4:20am: his text acked the call-back while its call was being
    placed; the ring stayed "in flight" and nothing dialed for six hours."""
    place = esc.dialer.place

    def place_then_acked(handle):
        ok = place(handle)
        esc.ack_text("alex", "Still got no call")
        return ok
    esc.dialer.place = place_then_acked
    esc.call_now("alex", "missed his call")
    run(donna, esc, clock, 4)
    assert len(esc.dialer.placed) == 1 and esc.dialer.hung_up == 1
    assert esc.ringing is None and esc.busy() == ""
    assert donna.calls.released                  # the call audio was freed
    esc.dialer.place = place
    clock.t += 1
    assert esc.call_now("alex", "he says he got no call") == "calling"
    run(donna, esc, clock, 4)
    assert len(esc.dialer.placed) == 2 and esc.ringing is not None


def test_ack_while_the_voice_warms_up_never_dials(donna, esc, clock,
                                                  monkeypatch):
    def prepare(pid, greeting):
        esc.ack_text("alex", "never mind")
        return {"greeting": greeting}
    monkeypatch.setattr(esc, "_prepare", prepare)
    esc.dialer.dry = False
    esc.call_now("alex", "missed his call")
    run(donna, esc, clock, 4)
    assert esc.dialer.placed == [] and esc.ringing is None
    assert donna.calls.released


def test_unstick_clears_a_ring_whose_escalation_ended(donna, esc, clock):
    esc.call_now("alex", "missed his call")
    run(donna, esc, clock, 4)
    rid = esc.ringing[1]
    stale = esc._load("alex")
    stale[rid]["status"] = "acked"               # what the old race left
    esc._save("alex", stale)
    esc.prep = {"greeting": "hi"}
    assert callguard.unstick(esc) is False       # seen once: wait a pass
    assert callguard.unstick(esc) is True
    assert esc.ringing is None and esc.dialer.hung_up == 1
    assert donna.calls.released == [{"greeting": "hi"}]
    assert callguard.unstick(esc) is False


def test_unstick_leaves_a_live_ring_and_a_live_call_alone(donna, esc, clock):
    esc.call_now("alex", "missed his call")
    run(donna, esc, clock, 4)
    ring = esc.ringing
    assert not callguard.unstick(esc) and not callguard.unstick(esc)
    assert esc.ringing == ring and esc.dialer.hung_up == 0
    stale = esc._load("alex")
    stale[ring[1]]["status"] = "acked"
    esc._save("alex", stale)
    esc.prep = {"greeting": "hi"}
    for _ in range(3):                           # Donna is on a call: wait
        assert callguard.unstick(esc, on_call=True) is False
    assert esc.ringing == ring and esc.dialer.hung_up == 0
    assert donna.calls.released == []            # its audio is the call's
    callguard.unstick(esc)
    assert callguard.unstick(esc) is True        # the call is over


# ------------------------------------------------------------ every pass
def stuck_texts(donna, n=0):
    return [t for t in donna.io.texts("alex")[n:] if "audio is stuck" in t]


def test_tick_checks_audio_on_its_interval_and_texts_once(donna, esc, mac,
                                                          screen):
    mac.lid = False
    screen.hung = True                           # stuck, nothing to press
    n = len(donna.io.texts("alex"))
    callguard.tick(donna, now=NOW)
    callguard.tick(donna, now=NOW + 30)            # inside the minute
    assert screen.probes == 1 and stuck_texts(donna, n) == []
    callguard.tick(donna, now=NOW + 61)            # the second look: stuck
    callguard.tick(donna, now=NOW + 90)            # inside the 10 minutes
    assert screen.probes == 2
    callguard.tick(donna, now=NOW + 662)           # still stuck: told once
    told = stuck_texts(donna, n)
    assert screen.probes == 3
    assert len(told) == 1 and "someone at the Mac" in told[0]


def test_a_stream_that_is_only_slow_to_start_is_not_stuck(donna, esc, mac,
                                                          screen):
    """Oct 1, 2:47pm: under load a stream took 14 s to start, the 12 s
    probe called it stuck and Alex was told his calls would drop."""
    mac.lid = False
    screen.hung = lambda timeout: timeout < 14     # starts after 14 s
    n = len(donna.io.texts("alex"))
    callguard.tick(donna, now=NOW)                 # missed in 12 s
    assert stuck_texts(donna, n) == []
    callguard.tick(donna, now=NOW + 59)            # not yet
    assert screen.waits == [callguard.AUDIO_QUICK]
    callguard.tick(donna, now=NOW + 61)            # given 45 s: it starts
    assert screen.waits == [callguard.AUDIO_QUICK, callguard.AUDIO_SLOW]
    callguard.tick(donna, now=NOW + 120)           # back on the interval
    callguard.tick(donna, now=NOW + 662)           # ... and a first look
    assert screen.waits[2:] == [callguard.AUDIO_QUICK]
    callguard.tick(donna, now=NOW + 723)           # slow again, not stuck
    assert screen.waits[3:] == [callguard.AUDIO_SLOW]
    assert stuck_texts(donna, n) == []
    assert donna.kb("alex").get("audio_stuck_told") is None


def test_audio_that_stays_stuck_is_probed_briefly_after_the_text(
        donna, esc, mac, screen):
    """Once it's known to be stuck the long wait isn't repeated: the calls
    thread is held 12 s per check, not 45."""
    mac.lid = False
    screen.hung = True
    callguard.tick(donna, now=NOW)
    callguard.tick(donna, now=NOW + 61)
    assert len(stuck_texts(donna)) == 1
    callguard.tick(donna, now=NOW + 662)
    callguard.tick(donna, now=NOW + 1263)
    assert screen.waits == [callguard.AUDIO_QUICK, callguard.AUDIO_SLOW,
                            callguard.AUDIO_QUICK, callguard.AUDIO_QUICK]
    assert len(stuck_texts(donna)) == 1            # and told only once
    screen.hung = False                            # someone cleared it
    callguard.tick(donna, now=NOW + 1864)
    screen.hung = True                             # a new episode starts
    callguard.tick(donna, now=NOW + 2465)          # ... with a first miss
    callguard.tick(donna, now=NOW + 2526)
    assert screen.waits[-2:] == [callguard.AUDIO_QUICK, callguard.AUDIO_SLOW]


def test_a_prompt_that_cant_be_pressed_is_told_on_the_second_miss(
        donna, esc, mac, screen):
    mac.lid = False
    screen.prompts.append(Prompt("alert “Donna Ears” would like to access "
                                 "the microphone."))
    callguard.tick(donna, now=NOW)
    assert stuck_texts(donna) == []
    callguard.tick(donna, now=NOW + 61)
    told = stuck_texts(donna)
    assert len(told) == 1 and "Donna Ears" in told[0]


def test_tick_notes_a_dismissed_prompt_and_stays_quiet(donna, esc, mac,
                                                       screen):
    mac.lid = False
    screen.prompts.append(Prompt(CHROME))
    n = len(donna.io.texts("alex"))
    callguard.tick(donna, now=NOW)
    assert screen.prompts == [] and donna.io.texts("alex")[n:] == []

    def events():
        return [m["text"] for m in donna.kb("alex").recent(20)
                if m["role"] == "event" and "Don't Allow" in m["text"]]
    assert len(events()) == 1 and "Google Chrome" in events()[0]
    callguard.tick(donna, now=NOW + 1)
    assert len(events()) == 1                    # recorded once


def test_a_prompt_denied_before_a_call_is_recorded_on_the_next_pass(
        donna, esc, mac, screen):
    mac.lid = False
    screen.prompts.append(Prompt(CHROME))
    assert callguard.ready(donna.settings) == ""
    donna.settings.call_audio_check_mins = 0
    callguard.tick(donna, now=NOW)
    assert any("Don't Allow" in m["text"] and "Google Chrome" in m["text"]
               for m in donna.kb("alex").recent(20))


def test_a_failed_heads_up_text_is_tried_again(donna, esc, mac, screen,
                                               monkeypatch):
    mac.lid = False
    screen.hung = True
    sent = []
    monkeypatch.setattr(donna, "send",
                        lambda pid, text: bool(sent.append(text)))  # False
    callguard.tick(donna, now=NOW)                 # first miss: no text
    callguard.tick(donna, now=NOW + 61)
    callguard.tick(donna, now=NOW + 662)
    assert len(sent) == 2


def test_tick_holds_a_dark_lid_shut_mac_and_skips_audio_mid_ring(
        donna, esc, clock, mac, screen):
    mac.is_dark = True
    esc.call_now("alex", "missed his call")
    run(donna, esc, clock, 4)
    callguard.tick(donna, now=NOW)
    assert not mac.is_dark and mac.stays_awake()
    assert screen.probes == 0                    # a call is ringing
    mac.is_dark = True
    callguard.tick(donna, now=NOW + 2)            # lid looked at every 5 s
    assert mac.is_dark


def test_tick_leaves_a_lid_shut_mac_on_battery_asleep(donna, esc, mac,
                                                      screen, monkeypatch):
    monkeypatch.setattr(callguard, "on_ac", lambda: False)
    donna.settings.call_audio_check_mins = 0
    mac.is_dark = True
    callguard.tick(donna, now=NOW)
    assert mac.is_dark and mac.calls == []       # in a bag: let it sleep


def test_tick_backs_off_while_the_mac_stays_dark(donna, esc, mac, screen,
                                                 monkeypatch):
    donna.settings.call_audio_check_mins = 0
    mac.is_dark = True
    tries = []
    monkeypatch.setattr(callguard, "hold_lid_awake",
                        lambda settle=True, wait=6.0: tries.append(1) and False)
    for dt in range(0, 60):
        callguard.tick(donna, now=NOW + dt)
    assert len(tries) == 3                       # at 0, 10 and 30 s, not 12x
    monkeypatch.setattr(callguard, "hold_lid_awake",
                        lambda settle=True, wait=6.0: tries.append(1) or True)
    callguard.tick(donna, now=NOW + 70)
    assert callguard._state["lid_wait"] == callguard.LID_EVERY


def test_tick_never_probes_audio_on_a_dark_mac(donna, esc, mac, screen,
                                               monkeypatch):
    """Dark is the lid's doing, not stuck audio: no probe, no wrong text."""
    monkeypatch.setattr(callguard, "on_ac", lambda: False)    # no hold
    mac.is_dark = True
    n = len(donna.io.texts("alex"))
    callguard.tick(donna, now=NOW)
    assert screen.probes == 0 and donna.io.texts("alex")[n:] == []
    mac.is_dark = False
    callguard.tick(donna, now=NOW + 1)           # awake again: checked now
    assert screen.probes == 1


def test_tick_off_switches(donna, esc, mac, screen):
    donna.settings.lid_shut_awake = False
    donna.settings.call_audio_check_mins = 0
    mac.is_dark = True
    callguard.tick(donna, now=NOW)
    assert mac.is_dark and screen.probes == 0


def test_call_pass_runs_the_guard(donna, esc, monkeypatch):
    seen = []
    monkeypatch.setattr(callguard, "tick", lambda d, now=None: seen.append(d))
    donna.calls = types.SimpleNamespace(poll=lambda: None,
                                        active=lambda: False)
    donna._call_pass()
    assert seen == [donna]
