"""Keeping the Mac awake while AJAP has work in flight.

A Mac that sleeps mid-run stops everything: the worker, the review page an
approval arrives through, and — worst — the held tabs, whose filled forms many
sites cannot resume. So while a run is going, or any application waits on an
open tab, AJAP holds a `caffeinate` assertion. The display may still sleep;
only system sleep is prevented.

`caffeinate -w <pid>` ends by itself when AJAP's process does, so a crash can
never leave the Mac unable to sleep.
"""
from __future__ import annotations


import logging
import os
import shutil
import subprocess

log = logging.getLogger("ajap.keepawake")

# -i idle sleep, -m disk idle sleep, -s system sleep (on AC power). No -d: the
# screen is free to go dark.
FLAGS = ("-i", "-m", "-s")


class KeepAwake:
    """One managed `caffeinate`, switched with want(on)."""

    def __init__(self, popen=None, which=None, pid: int = None):
        self._popen = popen or subprocess.Popen
        self._which = which or shutil.which
        self._pid = pid or os.getpid()
        self._proc = None

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def want(self, on: bool) -> None:
        if on and not self.active:
            self._start()
        elif not on and self._proc is not None:
            self.stop()

    def _start(self) -> None:
        binary = self._which("caffeinate")
        if not binary:
            return                 # not macOS: nothing to hold
        try:
            self._proc = self._popen([binary, *FLAGS, "-w", str(self._pid)],
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            log.info("keeping the Mac awake while AJAP works")
        except OSError as e:
            log.warning("could not start caffeinate: %s", e)
            self._proc = None

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.info("the Mac may sleep again")
