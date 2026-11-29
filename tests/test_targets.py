"""Target companies (ajap/targets.py): name or board URL -> a polled board."""
import subprocess
import sys

from ajap import sources, targets


def fake_pollers(live: dict):
    """Pollers that answer only for the (platform, token) boards in `live`."""
    def poller(platform):
        def poll(token, company=""):
            if (platform, token) not in live:
                raise RuntimeError("404")
            return [{"id": i} for i in range(live[(platform, token)])]
        return poll
    return {p: poller(p) for p in sources.ATS_POLLERS}


def test_parse_board_reads_urls_and_platform_tokens():
    assert targets.parse_board("https://job-boards.greenhouse.io/acmerobotics") == \
        ("greenhouse", "acmerobotics")
    assert targets.parse_board("https://jobs.ashbyhq.com/initechlabs/abc") == ("ashby", "initechlabs")
    assert targets.parse_board("Lever:acme") == ("lever", "acme")
    assert targets.parse_board("Acme") is None
    assert targets.parse_board("workday:acme") is None


def test_name_guesses_every_platform_and_keeps_only_live_boards():
    pollers = fake_pollers({("ashby", "zeta-robotics"): 63, ("greenhouse", "zetarobotics"): 0})
    assert targets.find_boards("Zeta Robotics", pollers) == [("ashby", "zeta-robotics", 63)]


def test_add_upserts_new_boards_and_reports_known_and_missing(store):
    store.upsert_board("ashby", "initechlabs", matched=True)
    pollers = fake_pollers({("greenhouse", "acmerobotics"): 317, ("ashby", "initechlabs"): 58})
    results = targets.add(store, ["https://job-boards.greenhouse.io/acmerobotics",
                                  "Initech Labs", "Acme"], pollers)
    assert results[0]["boards"] == [("greenhouse", "acmerobotics", 317, True)]
    assert results[1]["boards"] == [("ashby", "initechlabs", 58, False)]
    assert results[2]["boards"] == []  # "acme" is not Acme's token
    keys = {(b["platform"], b["token"]) for b in store.boards()}
    assert ("greenhouse", "acmerobotics") in keys
    text = targets.report(results)
    assert "greenhouse:acmerobotics (317 postings) added" in text
    assert "already polled" in text and "Acme: no Greenhouse/Lever/Ashby board found" in text
    # Adding the same board again changes nothing.
    again = targets.add(store, ["greenhouse:acmerobotics"], pollers)
    assert again[0]["boards"] == [("greenhouse", "acmerobotics", 317, False)]
    assert len(store.boards()) == 2


def test_cli_without_add_prints_usage():
    out = subprocess.run([sys.executable, "main.py", "targets"], capture_output=True, text=True)
    assert out.returncode == 1 and "targets add" in out.stdout
