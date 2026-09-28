"""python -m donna <command>

Setup:   onboard [--non-interactive --from answers.json] [--dry-run] | doctor [--json] |
         agents <install|uninstall|status|print> [...] | login <outlook|google|brightspace|status> [--person <id>]
Run:     run | install [--dry-run] [--plist PATH] | uninstall | status
Ship:    deploy [--pull-only | --status | --skip-gate REASON] | gate <record|check|pin|unpin|human>
Tools:   findmy [--person <id>] [--dump] | call-setup | call-status | call-test |
         proactive <tick|brief [--dry-run]|anticipate|install|status> | budget [...] |
         digest <preview|send|install|uninstall|status> | supervise <tick|log|install|status> |
         sim [...] | e2e [...] | reflect <id>
Moving:  export [--out FILE] [--workspace light|full|none] [--no-secrets] [--dry-run] |
         import FILE [--inspect] [--force] [--no-load]   (docs/MIGRATION.md)"""
from __future__ import annotations

import logging
import os
import sys


def _logging():
    from . import settings
    logs = os.path.join(settings.data_root(), "logs")
    os.makedirs(logs, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(os.path.join(logs, "donna.log"))])


def _details() -> None:
    """Paths, each person's last turn and connected accounts (best effort:
    status must work even when nothing is set up yet)."""
    import time
    from . import launchd, persons, settings
    root = settings.data_root()
    print(f"data: {root}")
    print(f"logs: {os.path.join(root, 'logs')}")
    print(f"plist: {launchd.plist_path()}")
    try:
        ids = persons.IDS
    except persons.NotConfigured as e:
        print(e)
        return
    for pid in ids:
        name = persons.get(pid).name
        db = os.path.join(settings.person_dir(pid, root), "donna.db")
        line = f"{name}: "
        if os.path.exists(db):
            try:
                from .kb import KnowledgeBase
                k = KnowledgeBase(pid, root)
                last = k.get("last_turn") or {}
                run = k.get("ajap_run") or {}
                k.close()
                if last:
                    line += (f"last turn {time.strftime('%b %-d %-I:%M %p', time.localtime(last.get('at', 0)))}"
                             f", usage≈${last.get('cost', 0):.3f} (plan, not billed), {last.get('secs', 0)}s"
                             + (f", error: {last['error']}" if last.get("error") else ""))
                else:
                    line += "no turns yet"
                if run.get("want"):
                    line += (f"; AJAP asked: {run['want']}"
                             + (f" (target {run['target']})"
                                if run.get("target") else "")
                             + (" (batch list out)" if (run.get("batch") or {})
                                .get("state") == "reviewing" else ""))
            except Exception as e:
                line += f"unreadable ({e})"
        else:
            line += "no conversation yet"
        print(line)
        try:
            from .capabilities import h_connections
            for c in h_connections(pid).splitlines():
                print("   " + c)
        except Exception as e:
            print(f"   connections unavailable: {e}")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    try:                    # <repo>/.env: free-model keys, overrides
        from ajap import config as _ajap_config
        _ajap_config.load_env()
    except Exception:
        pass
    if cmd in ("export", "import"):
        # Moving Donna between Macs (donna/migrate.py, docs/MIGRATION.md).
        try:
            from . import migrate
        except ImportError:
            print(f"`python -m donna {cmd}` isn't in this build yet; see "
                  "docs/MIGRATION.md.")
            return 2
        return migrate.main(argv)
    if cmd == "onboard":
        from . import onboard
        return onboard.main(argv[1:])
    if cmd == "doctor":
        from . import doctor
        return doctor.main(argv[1:])
    if cmd == "agents":
        from . import launchagents
        return launchagents.main(argv[1:])
    if cmd == "digest":
        from . import supervise
        return supervise.main(argv[1:])
    if cmd == "supervise":
        from . import supervise
        return supervise.supervise_main(argv[1:])
    if cmd == "proactive":
        from . import proactive
        return proactive.main(argv[1:])
    if cmd == "run":
        _logging()
        from . import daemon
        return daemon.run()
    if cmd == "install":
        import argparse
        from . import launchd
        ap = argparse.ArgumentParser(prog="python -m donna install")
        ap.add_argument("--dry-run", action="store_true",
                        help="write the plist only; don't load it")
        ap.add_argument("--plist", default="",
                        help="where to write it (default ~/Library/"
                             "LaunchAgents/<label>.plist)")
        a = ap.parse_args(argv[1:])
        path = launchd.install(load=not a.dry_run, path=a.plist or None)
        print(("written (not loaded): " if a.dry_run else "installed: ")
              + path)
        return 0
    if cmd == "login":
        from . import _cap_login
        return _cap_login.main(argv[1:])
    if cmd == "uninstall":
        from . import launchd
        print("removed" if launchd.uninstall() else "was not installed")
        return 0
    if cmd == "status":
        from . import launchd
        for k, v in launchd.status().items():
            print(f"{k}: {v}")
        _details()
        try:
            from . import agents
            made = agents.list_agents()
            print("jobs Donna set up (com.donna.*): "
                  + ("none" if not made else ""))
            for a in made:
                print("   " + agents.describe(a))
        except Exception as e:
            print(f"jobs Donna set up: unavailable ({e})")
        return 0
    if cmd == "deploy":
        from . import deploy
        return deploy.main(argv[1:])
    if cmd == "budget":
        from . import budget
        return budget.main(argv[1:])
    if cmd == "claude-auth":
        from . import claude_auth
        return claude_auth.main(argv[1:])
    if cmd == "engine":
        from . import engine
        return engine.main(argv[1:])
    if cmd == "gate":
        from . import shipgate
        return shipgate.main(argv[1:])
    if cmd in ("call-setup", "call-status", "call-test"):
        from . import callsetup
        return getattr(callsetup, cmd.replace("-", "_"))()
    if cmd == "findmy":
        from . import _cap_findmy, persons
        try:
            return _cap_findmy.main(argv[1:])
        except persons.NotConfigured as e:
            print(e)
            return 2
    if cmd == "sim":
        from . import sim
        return sim.main(argv[1:])
    if cmd == "e2e":
        from . import sim_e2e
        return sim_e2e.main(argv[1:])
    if cmd == "reflect" and len(argv) > 1:
        _logging()
        from . import kb, reflect, settings
        print(reflect.reflect(kb.KnowledgeBase(argv[1]),
                              settings.Settings.load().reflect_model,
                              force=True))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
