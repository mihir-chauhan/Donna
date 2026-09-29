"""One-time setup and checks for FaceTime calls (python -m donna ...):

call-setup   installs the two BlackHole virtual audio devices (asks for the
             Mac's admin password), installs the Donna Ears helper and shows
             its microphone prompt (click Allow), then prints call-status.
             Run it at the Mac, in Terminal.
call-status  what's still missing before Donna can take a call.
call-test    loopback test of the whole audio path without a call: Donna's
             voice goes out on BlackHole 16ch and Donna Ears listens to the
             same device; the words must come back through Whisper.
"""
from __future__ import annotations

import glob
import json
import os
import shlex
import subprocess
import time

from . import callaudio, ears, settings as settingsmod

CASKS = ("blackhole-2ch", "blackhole-16ch")


def call_status() -> int:
    s = settingsmod.Settings.load()
    st = ears.status()
    print(f"FaceTime calls: {'on' if s.facetime_calls else 'off'} "
          f"(answers: {', '.join(s.call_people) or 'nobody'})")
    print(f"Donna Ears helper: {st if st.get('ok') else st.get('error')}")
    missing = callaudio.readiness(s.call_listen_device, s.call_speak_device,
                                  st)
    if missing:
        print("Not ready yet. Missing:\n  - " + "\n  - ".join(missing))
        return 1
    print("Ready: Donna will pick up FaceTime Audio calls.")
    return 0


def _pkg(cask: str) -> str:
    """The cask's installer package, downloaded into Homebrew's cache."""
    subprocess.run(["brew", "fetch", "-q", "--cask", cask],
                   capture_output=True, timeout=300)
    cache = subprocess.run(["brew", "--cache"], capture_output=True,
                           text=True).stdout.strip()
    tag = cask.replace("blackhole-", "BlackHole").replace("ch", "ch-")
    found = sorted(glob.glob(os.path.join(cache, "downloads",
                                          f"*{tag}*.pkg")))
    return found[-1] if found else ""


def install_blackhole(casks=CASKS) -> str:
    """Install the BlackHole packages as root through macOS's own admin
    password dialog (works without a Terminal; someone at the Mac types
    the password), then restart Core Audio so the devices appear."""
    pkgs = [_pkg(c) for c in casks]
    if not all(pkgs):
        return "couldn't download " + ", ".join(
            c for c, p in zip(casks, pkgs) if not p)
    cmd = " && ".join(f"/usr/sbin/installer -pkg {shlex.quote(p)} -target /"
                      for p in pkgs)
    cmd += " && (/bin/launchctl kickstart -k system/com.apple.audio." \
           "coreaudiod || /usr/bin/killall coreaudiod); true"
    script = ('do shell script ' + json.dumps(cmd) + ' with prompt '
              + json.dumps("Donna needs to install BlackHole (virtual audio "
                           "cables) for FaceTime calls.")
              + ' with administrator privileges')
    done = subprocess.run(["osascript", "-e", script], capture_output=True,
                          text=True, timeout=600)
    time.sleep(3)
    if done.returncode != 0:
        return "not installed: " + (done.stderr.strip() or "cancelled")
    return "installed " + ", ".join(casks)


def call_setup() -> int:
    s = settingsmod.Settings.load()
    need = [c for c, dev in zip(CASKS, (s.call_listen_device,
                                        s.call_speak_device))
            if callaudio.find_device(dev, "input") is None]
    if need:
        print("Installing " + ", ".join(need) + " (macOS asks for this "
              "Mac's password in a system dialog)...")
        print(install_blackhole(need))
    try:
        print("Installing the Donna Ears helper: " + ears.install())
    except RuntimeError as e:
        print(f"Donna Ears helper not installed: {e}")
        return 1
    st = ears.status()
    if st.get("ok") and st.get("mic") != "authorized":
        print("A macOS prompt asks to let \"Donna Ears\" use the microphone: "
              "click Allow. (It only hears FaceTime's audio, through "
              "BlackHole.)")
        print("Microphone: " + ears.request_permission())
    return call_status()


def call_test() -> int:
    s = settingsmod.Settings.load()
    dev = callaudio.find_device(s.call_speak_device, "output")
    if dev is None:
        print(f"{s.call_speak_device} isn't installed; run call-setup")
        return 1
    phrase = "Testing one two three. This is Donna on the line."
    voice = callaudio.Voice(s.call_voice, s.call_voice_speed)
    samples, sr = voice.synth(phrase)
    ear = callaudio.Ear()
    ear.start()
    stream = ears.Stream(s.call_speak_device, callaudio.SR)
    mouth = callaudio.Mouth(dev)
    got = []
    try:
        time.sleep(0.3)
        mouth.play(samples, sr)
        end = time.monotonic() + len(samples) / sr + 1.0
        while time.monotonic() < end:
            c = stream.read(0.3)
            if c is not None:
                got.append(c)
    finally:
        mouth.close()
        stream.close()
    import numpy as np
    heard = np.concatenate(got) if got else np.zeros(0, np.float32)
    text = ear.transcribe(heard) if len(heard) else ""
    ear.stop()
    level = float(np.abs(heard).max()) if len(heard) else 0.0
    print(f"played: {phrase}\nheard:  {text or '(nothing)'}  "
          f"(peak level {level:.2f})")
    ok = "donna" in text.lower() or "testing" in text.lower()
    print("PASS" if ok else "FAIL (is the microphone allowed for Donna Ears?)")
    return 0 if ok else 1
