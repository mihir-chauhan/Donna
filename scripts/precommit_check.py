#!/usr/bin/env python3
"""Refuse a commit that would carry secrets.

data/ (AJAP's and Donna's databases, config, secrets) is git-ignored, but a
forced add or a fixture can still carry one, and those files can hold
secrets: portal passwords AJAP created (credentials table), review-page
session tokens, an SMTP password, OAuth tokens.
Before every commit this checks what is STAGED — the blobs in the index, not
the working tree — and blocks the commit if any of them carries:

  * a SQLite database with a non-empty credentials.password, any
    web_sessions row, or a non-empty value in a column / meta key named like
    a token, secret, password or API key (applications.review_token is an
    id behind the review page's password login and boards.token a job
    board's public slug — both allowed);
  * a JSON file with a non-empty value under such a key (…_hash is allowed);
  * a file under a secrets/ or tokens/ folder, or a .env file.

Enable it once per clone:

    git config core.hooksPath .githooks

Run it by hand over every tracked file: python scripts/precommit_check.py --all
Deliberately commit anyway (you checked it): git commit --no-verify
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile

SECRET_NAME = re.compile(r"(pass(word)?|passwd|secret|token|api_?key|"
                         r"private_?key|credential|cookie)", re.I)
# Named like secrets, but are not: a review page id behind its password
# login, and a job board's public slug (boards.greenhouse.io/<token>).
ALLOWED_COLUMNS = {("applications", "review_token"), ("boards", "token")}
ALLOWED_KEY_SUFFIXES = ("_hash",)
DB_EXT = (".db", ".sqlite", ".sqlite3")
SECRET_PATHS = re.compile(r"(^|/)(secrets|tokens)/|(^|/)\.env$")


def _git(*args, binary=False):
    out = subprocess.run(["git", *args], capture_output=True, check=True)
    return out.stdout if binary else out.stdout.decode("utf-8", "replace")


def staged_paths() -> list:
    return [p for p in _git("diff", "--cached", "--name-only",
                            "--diff-filter=ACMR", "-z").split("\0") if p]


def tracked_paths() -> list:
    return [p for p in _git("ls-files", "-z").split("\0") if p]


def blob(path: str, staged: bool) -> bytes:
    if staged:
        return _git("show", f":{path}", binary=True)
    with open(path, "rb") as fh:
        return fh.read()


def check_db(data: bytes, path: str) -> list:
    """Problems in one SQLite database (given as bytes)."""
    problems = []
    fd, tmp = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
        except sqlite3.DatabaseError:
            return []                    # not SQLite after all
        for table in tables:
            q = table.replace('"', '""')
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{q}")')]
            if table == "web_sessions":
                n = conn.execute(f'SELECT COUNT(*) FROM "{q}"').fetchone()[0]
                if n:
                    problems.append(f"{path}: {n} review-page session "
                                    "token(s) in web_sessions")
                continue
            if table == "meta" and {"key", "value"} <= set(cols):
                for key, in conn.execute(
                        "SELECT key FROM meta WHERE COALESCE(value,'') != ''"):
                    if SECRET_NAME.search(str(key)):
                        problems.append(f"{path}: meta key {key!r} is set")
            for col in cols:
                if (table, col) in ALLOWED_COLUMNS or \
                        not SECRET_NAME.search(col):
                    continue
                c = col.replace('"', '""')
                n = conn.execute(
                    f'SELECT COUNT(*) FROM "{q}" WHERE "{c}" IS NOT NULL '
                    f"AND CAST(\"{c}\" AS TEXT) != ''").fetchone()[0]
                if n:
                    problems.append(f"{path}: {n} row(s) with a non-empty "
                                    f"{table}.{col}")
        conn.close()
    finally:
        os.remove(tmp)
    return problems


def _walk_json(node, trail=""):
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{trail}.{k}" if trail else str(k)
            if isinstance(v, (dict, list)):
                yield from _walk_json(v, here)
            elif SECRET_NAME.search(str(k)) and \
                    not str(k).endswith(ALLOWED_KEY_SUFFIXES) and \
                    v not in (None, "", False, 0):
                yield here
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk_json(v, f"{trail}[{i}]")


def check_json(data: bytes, path: str) -> list:
    try:
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return []
    return [f"{path}: {key} is set" for key in _walk_json(doc)]


def check(paths: list, staged: bool) -> list:
    problems = []
    for path in paths:
        if SECRET_PATHS.search(path):
            problems.append(f"{path}: a secrets/tokens file")
            continue
        low = path.lower()
        if low.endswith(DB_EXT):
            problems += check_db(blob(path, staged), path)
        elif low.endswith(".json"):
            problems += check_json(blob(path, staged), path)
    return problems


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    every = "--all" in argv
    try:
        paths = tracked_paths() if every else staged_paths()
        problems = check(paths, staged=not every)
    except subprocess.CalledProcessError as e:
        print(f"precommit_check: git failed: {e}", file=sys.stderr)
        return 1
    if not problems:
        return 0
    print("Commit blocked: these files would carry secrets:", file=sys.stderr)
    for p in problems:
        print(f"  - {p}", file=sys.stderr)
    print("Remove them (or unstage the file: git restore --staged <file>). "
          "If you are sure, commit with --no-verify.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
