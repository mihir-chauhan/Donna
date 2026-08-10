#!/usr/bin/env python3
"""AJAP entrypoint.

  python3 main.py            # open the AJAP window (default)
  python3 main.py gui
  python3 main.py profile    # load asset/profile.json into the database
  python3 main.py poll       # one discovery cycle for everyone, print a summary
  python3 main.py e2e        # run the end-to-end verification harness
  python3 main.py status     # print queue counts (per person)
  python3 main.py doctor     # check every runtime dependency and report

  python3 main.py people list            # who AJAP applies for
  python3 main.py people add <name>      # add a person (their own data folder)
  python3 main.py people browser <id>    # make that person's Chromium copy

  python3 main.py context add <file>     # saved writing (PDF/.txt/.md/.docx)
  python3 main.py context list           # what is there, pages and words
  python3 main.py context remove <id|name>
  python3 main.py context search "<question>"   # what Claude would be shown

  python3 main.py targets add <company|board URL|platform:token> ...
                             # poll these companies' own Greenhouse/Lever/Ashby boards

  python3 main.py outreach list|prepare|show|draft|skip ...
                             # after a submission: the team's manager + a short
                             # note for Outlook (ajap/outreach.py)

  python3 main.py donna run|install|uninstall|status|sim   # Donna (iMessage agent)

profile, context, status and doctor take --person <id> (profile defaults to person 1;
status and doctor without it cover everyone).
"""
from __future__ import annotations

import logging
import sys


def _poll_once():
    """One discovery cycle for everyone: each source fetched once, then filed
    into every person's queue."""
    from ajap import people, sources
    logging.basicConfig(level=logging.INFO)
    household = people.Household.load()
    poller = sources.Poller(cfg=household.shared_config(), household=household)
    results = poller.poll_household(household)
    first = next(iter(results.values()))
    print(f"poll finished in {first['duration_secs']}s")
    for person in household.people:
        summary = results[person.id]
        if len(results) > 1:
            print(f"\n== {person.name or person.id} ({person.id})")
        _print_summary(summary)
    if first["errors"]:
        print(f"errors ({len(first['errors'])}):")
        for err in first["errors"]:
            print("  ", err)


def _print_summary(summary: dict):
    print("new queued:", summary["new_queued"],
          " filtered:", summary["new_filtered"],
          " apply-manually:", summary["new_review"],
          " already applied:", summary["already_applied"],
          " duplicates folded:", summary["deduped"])
    print("queued by job type:", summary["by_job_type"])
    print("by source:")
    for source, row in sorted(summary["by_source"].items()):
        print(f"  {source:44} fetched {row['fetched']:>6}  queued {row['queued']:>5}"
              f"  filtered {row['filtered']:>6}  review {row['review']:>3}")
    print("counts:", summary["counts"])


def _person_config(person_id):
    """(person, effective config) for --person <id>; person 1 by default."""
    from ajap import people
    household = people.Household.load()
    try:
        person = household.require(person_id) if person_id else household.primary
    except KeyError as e:
        print(e.args[0])
        sys.exit(2)
    return person, person.config(household.shared_config())


def _status(person_id=None):
    """Queue counts for one person (--person), or for everyone."""
    from ajap import people
    household = people.Household.load()
    if person_id:
        chosen = [_person_config(person_id)[0]]
    else:
        chosen = household.people
    for person in chosen:
        if len(household.people) > 1:
            print(f"== {person.name or person.id} ({person.id})")
        store = person.store()
        try:
            print(store.counts())
            for row in store.source_counts():
                print(f"  {row['source']:44} total {row['total']:>6}  "
                      f"queued {row['queued']:>5}  applied {row['applied']:>4}")
        finally:
            store.close()


def _load_profile(person_id=None):
    from ajap import profile_file
    person, _ = _person_config(person_id)
    store = person.store()
    try:
        result = profile_file.apply_to_store(store, asset_dir=person.asset_dir)
    except (OSError, ValueError) as e:
        print(f"could not load the profile: {e}")
        sys.exit(1)
    finally:
        store.close()
    print(f"loaded {result['count']} field(s) from {result['path']}")
    for key in sorted(result["fields"]):
        print(f"  {key:26} {result['fields'][key][:60]}")
    for path in result["documents"]:
        print(f"  resume registered: {path}")
    for warning in result["warnings"]:
        print(f"  [!] {warning}")


def _people(args):
    from ajap import people
    household = people.Household.load()
    sub = args[0] if args else "list"
    if sub == "list":
        for p in household.people:
            print(f"{p.id:12} {p.name or '-':20} port {p.bridge_port:<6} "
                  f"{p.browser_app:20} {p.data_dir}")
        if not household.explicit:
            print("(single person; data/people.json is written when you add one)")
    elif sub == "add" and len(args) > 1:
        person = household.add(" ".join(args[1:]))
        print(f"added {person.id!r}: data in {person.data_dir}, bridge port "
              f"{person.bridge_port}, browser {person.browser_app!r}")
        print(f"next: python3 main.py people browser {person.id}")
        print(f"then put profile.json and the resume in {person.asset_dir} and "
              f"run: python3 main.py profile --person {person.id}")
    elif sub == "browser" and len(args) > 1:
        try:
            person = household.require(args[1])
        except KeyError as e:
            print(e.args[0])
            sys.exit(2)
        if person.is_primary:
            print("person 1 uses Chromium itself; copies are for the others")
            sys.exit(1)
        try:
            path = people.make_browser_app(person.browser_app, slug=person.id)
        except RuntimeError as e:
            print(e)
            sys.exit(1)
        print(f"{path} ready ({people.app_bundle_id(path)}). In the Dock, "
              f"right-click it > Options > Assign To to pin it to a desktop.")
    else:
        print(__doc__)
        sys.exit(1)


def _context(args, person_id=None):
    """Extra context: a person's saved writing (see ajap/knowledge.py)."""
    from ajap import knowledge
    person, cfg = _person_config(person_id)
    who = person.name or person.id
    sub = args[0] if args else "list"
    store = person.store()
    try:
        if sub == "add" and len(args) > 1:
            for path in args[1:]:
                try:
                    doc = knowledge.add(cfg, store, path)
                except (OSError, ValueError) as e:
                    print(f"could not add {path}: {e}")
                    sys.exit(1)
                pages = f"{doc['pages']} page(s), " if doc["pages"] else ""
                print(f"added for {who}: {doc['label']} ({pages}"
                      f"{doc['words']} words) -> {doc['path']}")
                if doc["warning"]:
                    print(f"  [!] {doc['warning']}")
        elif sub == "list":
            docs = knowledge.documents(store)
            if not docs:
                print(f"no extra context for {who} yet — add some with: "
                      f"python3 main.py context add <file>"
                      + ("" if person.is_primary else f" --person {person.id}"))
            for doc in docs:
                pages = f"{doc['pages']:>4} pp" if doc["pages"] else "   -   "
                print(f"{doc['id']:>3}  {doc['label'][:40]:40} {pages} "
                      f"{doc['words']:>7} words")
                if doc["warning"]:
                    print(f"     [!] {doc['warning']}")
            if docs:
                library = knowledge.load(cfg, store, check=False)
                print(f"{len(docs)} document(s), {len(library)} passage(s) "
                      f"for {who}")
        elif sub == "remove" and len(args) > 1:
            doc = knowledge.remove(cfg, store, " ".join(args[1:]))
            if doc is None:
                print(f"no context document {' '.join(args[1:])!r} for {who} "
                      f"(see: python3 main.py context list)")
                sys.exit(1)
            print(f"removed {doc['label']} for {who}")
        elif sub == "search" and len(args) > 1:
            text = knowledge.context_for(cfg, store, " ".join(args[1:]))
            print(text or "(nothing in the saved writing matches)")
        else:
            print(__doc__)
            sys.exit(1)
    finally:
        store.close()


def _targets(args, person_id=None):
    """Add target companies' own job boards to the polling list (ajap/targets.py)."""
    from ajap import targets
    if len(args) < 2 or args[0] != "add":
        print(__doc__)
        sys.exit(1)
    person, _cfg = _person_config(person_id)
    store = person.store()
    try:
        results = targets.add(store, args[1:])
    finally:
        store.close()
    print(targets.report(results))
    if not all(r["boards"] for r in results):
        sys.exit(1)


def _pop_person(argv: list):
    """Remove `--person <id>` from argv; the id or None."""
    if "--person" in argv:
        i = argv.index("--person")
        if i + 1 >= len(argv):
            print("--person needs an id (see: python3 main.py people list)")
            sys.exit(2)
        person_id = argv[i + 1]
        del argv[i:i + 2]
        return person_id
    return None


def main():
    from ajap import config
    config.load_env()  # pick up ANTHROPIC_API_KEY from a local .env if present
    person_id = _pop_person(sys.argv)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "gui"
    if cmd == "gui":
        from ajap.ui import main as gui_main
        gui_main()
    elif cmd == "poll":
        _poll_once()
    elif cmd == "status":
        _status(person_id)
    elif cmd == "doctor":
        from ajap import doctor
        if person_id:
            sys.exit(doctor.run(_person_config(person_id)[1]))
        sys.exit(doctor.run_all())
    elif cmd == "profile":
        _load_profile(person_id)
    elif cmd == "people":
        _people(sys.argv[2:])
    elif cmd == "context":
        _context(sys.argv[2:], person_id)
    elif cmd == "targets":
        _targets(sys.argv[2:], person_id)
    elif cmd == "outreach":
        from ajap import outreach
        logging.basicConfig(level=logging.WARNING)
        sys.exit(outreach.cli(sys.argv[2:],
                              _person_config(person_id)[1] if person_id else None))
    elif cmd == "donna":
        from donna.__main__ import main as donna_main
        sys.exit(donna_main(sys.argv[2:]))
    elif cmd == "e2e":
        import runpy
        sys.argv = ["e2e", *sys.argv[2:]]
        runpy.run_path("scripts/e2e.py", run_name="__main__")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
