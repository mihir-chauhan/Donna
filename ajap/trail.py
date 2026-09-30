"""What the walk did, step by step, with a picture of each page.

"Walk stopped" on its own told nobody anything. Every application now keeps
a trail next to its review packet (review_packets/<job>/trail/): one line per
step — the page, what AJAP did there and why — and a screenshot of the page
when Chrome will give one. A stuck job's packet shows the steps and the last
picture, so you can see where it stopped without opening the Mac, and the
log has the same lines for debugging.

The trail is rewritten from scratch on each pass over a job, and trails of
jobs untouched for TRAIL_KEEP_DAYS are pruned.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time

log = logging.getLogger("ajap.trail")

TRAIL_FILE = "trail.json"
MAX_SHOTS = 20
TRAIL_KEEP_DAYS = 14


def trail_dir(listing_id: str, data_dir: str = None) -> str:
    from .packet import packet_dir
    return os.path.join(packet_dir(listing_id, data_dir), "trail")


class Trail:
    """One pass's steps. Never raises: a trail that cannot be written must
    not be the thing that fails an application."""

    def __init__(self, listing_id: str, data_dir: str = None, fresh: bool = True):
        """fresh: a new pass over the job starts a new trail; carrying on
        from a held tab (after a code you sent) adds to the last one."""
        self.listing_id = listing_id
        self.folder = trail_dir(listing_id, data_dir)
        self.steps: list = []
        self.shots = 0
        if not fresh:
            self.steps = [{k: v for k, v in step.items() if k != "shot_path"}
                          for step in load(listing_id, data_dir)]
            self.shots = sum(1 for step in self.steps if step.get("shot"))
        try:
            if fresh and os.path.isdir(self.folder):
                shutil.rmtree(self.folder, ignore_errors=True)
            os.makedirs(self.folder, exist_ok=True)
            _prune(os.path.dirname(os.path.dirname(self.folder)))
        except OSError as e:
            log.info("trail folder for %s: %s", listing_id, e)

    def add(self, action: str, why: str = "", url: str = "", title: str = "",
            page: int = 0, image: bytes = None, kind: str = "step") -> dict:
        entry = {"n": len(self.steps) + 1, "at": time.time(), "kind": kind,
                 "page": page, "url": url or "", "title": (title or "")[:120],
                 "action": (action or "")[:200], "why": (why or "")[:300],
                 "shot": ""}
        if image and self.shots < MAX_SHOTS:
            name = f"step{entry['n']:02d}.jpg"
            try:
                with open(os.path.join(self.folder, name), "wb") as fh:
                    fh.write(image)
                entry["shot"] = name
                self.shots += 1
            except OSError:
                pass
        self.steps.append(entry)
        self._save()
        log.info("%s step %d: %s%s", self.listing_id, entry["n"], entry["action"],
                 f" — {entry['why']}" if entry["why"] else "")
        return entry

    def _save(self):
        try:
            tmp = os.path.join(self.folder, TRAIL_FILE + ".tmp")
            with open(tmp, "w") as fh:
                json.dump({"listing_id": self.listing_id, "steps": self.steps},
                          fh, indent=1)
            os.replace(tmp, os.path.join(self.folder, TRAIL_FILE))
        except OSError:
            pass


def load(listing_id: str, data_dir: str = None) -> list:
    """The last pass's steps, each with `shot_path` ("" when no picture)."""
    folder = trail_dir(listing_id, data_dir)
    try:
        with open(os.path.join(folder, TRAIL_FILE)) as fh:
            steps = json.load(fh).get("steps") or []
    except (OSError, ValueError):
        return []
    for step in steps:
        shot = step.get("shot") or ""
        path = os.path.join(folder, shot) if shot else ""
        step["shot_path"] = path if path and os.path.exists(path) else ""
    return steps


def last_shot(listing_id: str, data_dir: str = None) -> str:
    """The newest screenshot of the job's page, or ""."""
    for step in reversed(load(listing_id, data_dir)):
        if step.get("shot_path"):
            return step["shot_path"]
    return ""


def _prune(packets_root: str):
    """Drop trails nobody has touched for TRAIL_KEEP_DAYS."""
    cutoff = time.time() - TRAIL_KEEP_DAYS * 86400
    try:
        for name in os.listdir(packets_root):
            folder = os.path.join(packets_root, name, "trail")
            if os.path.isdir(folder) and os.path.getmtime(folder) < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass
