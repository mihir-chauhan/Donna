"""Entry point for the AJAP window; the GUI itself lives in ajap.gui.

Kept as a module so `python -m ajap.ui` and `from ajap.ui import main` keep
working. Importing it never needs tkinter or a display: both are only touched
inside main().
"""
from __future__ import annotations

try:  # tkinter may be missing from minimal Python builds
    import tkinter  # noqa: F401
    TK_AVAILABLE = True
except ImportError:  # pragma: no cover - headless CI
    TK_AVAILABLE = False


def main():
    if not TK_AVAILABLE:
        print("The AJAP window needs tkinter, which this Python lacks. Install "
              "a Python with Tk support (python.org installer, or `brew "
              "install python-tk`).")
        return
    from .gui.app import main as run
    run()


if __name__ == "__main__":
    main()
