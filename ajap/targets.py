"""Target companies: put a company's own job board on AJAP's polling list.

AJAP only polls the Greenhouse / Lever / Ashby boards it has seen a link to in
the repo listings. A company the owner names ("pass Acme to AJAP") may never
show up that way: Acme's listings arrive through an aggregator as acme.com
links, so its board (greenhouse:acmerobotics) was never polled and its
internships posted there were missed.

`python3 main.py targets add <company | board URL | platform:token> ...`
finds the board (from a URL or platform:token as given, else by guessing tokens
from the name, as the JobFinder resolver does), checks it answers with
postings, and adds it to the boards table, where the next discovery cycle
(the listener or the poller) picks it up.
"""
from __future__ import annotations

from . import jobfinder_source, sources


def parse_board(text: str) -> tuple[str, str] | None:
    """(platform, token) from a board URL or "platform:token", else None."""
    text = (text or "").strip()
    platform, sep, token = text.partition(":")
    if sep and platform.lower() in sources.ATS_POLLERS and token and "/" not in token:
        return platform.lower(), token
    return sources.discover_board({"url": text})


def candidates(text: str, pollers: dict = None) -> list[tuple[str, str]]:
    """The boards to try for one argument: the one it names, else guesses."""
    pollers = sources.ATS_POLLERS if pollers is None else pollers
    board = parse_board(text)
    if board:
        return [board]
    return [(p, t) for t in jobfinder_source.guess_tokens(text) for p in pollers]


def find_boards(text: str, pollers: dict = None) -> list[tuple[str, str, int]]:
    """[(platform, token, postings)] for the boards that answer with postings.
    A board that 404s or is empty is not one: an empty board is how a wrong
    guess usually looks, and polling it would only cost requests."""
    pollers = sources.ATS_POLLERS if pollers is None else pollers
    found = []
    for platform, token in candidates(text, pollers):
        try:
            jobs = pollers[platform](token)
        except Exception:  # a 404 / dead board: not this company's board
            continue
        if jobs:
            found.append((platform, token, len(jobs)))
    return found


def add(store, names: list[str], pollers: dict = None) -> list[dict]:
    """Add each name's live boards to `store`; one result per name:
    {"name", "boards": [(platform, token, postings, was_new)]}."""
    known = {(b["platform"], b["token"]) for b in store.boards()}
    results = []
    for name in names:
        boards = []
        for platform, token, n in find_boards(name, pollers):
            was_new = (platform, token) not in known
            store.upsert_board(platform, token)
            known.add((platform, token))
            boards.append((platform, token, n, was_new))
        results.append({"name": name, "boards": boards})
    return results


def report(results: list[dict]) -> str:
    lines = []
    for r in results:
        if not r["boards"]:
            lines.append(f"{r['name']}: no Greenhouse/Lever/Ashby board found; "
                         "pass its board URL (e.g. https://job-boards.greenhouse.io/<token>)")
        for platform, token, n, was_new in r["boards"]:
            state = "added" if was_new else "already polled"
            lines.append(f"{r['name']}: {platform}:{token} ({n} postings) {state}")
    return "\n".join(lines)
