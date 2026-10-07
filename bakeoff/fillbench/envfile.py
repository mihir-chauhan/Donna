"""Reading the key file. Apart from run.py, which re-points AJAP at a temp dir
the moment it is imported."""
from __future__ import annotations


def read_env(text: str) -> dict:
    """KEY=value lines, as a shell would read them: `export ` and one pair of
    quotes around the value are dropped, comments and blank lines skipped."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, eq, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if eq and key and value:
            out[key] = value
    return out
