"""AJAP's desktop window (Tk).

Layout: app.py (window, services, the run), theme.py (palette and ttk
styles), widgets.py (shared building blocks), util.py and readiness.py (pure
logic, no Tk), and one module per screen under screens/.

Nothing Tk-dependent is imported here, so `import ajap.gui` works headless.
"""
