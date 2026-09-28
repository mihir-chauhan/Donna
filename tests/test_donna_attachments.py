"""Files texted to Donna reach Claude as they are: photos as image blocks,
PDFs as document blocks, text files as text documents. Nothing is parsed,
and a photo is only converted (HEIC) or shrunk (over API limits) when Claude
couldn't take it otherwise. The photo tests run the real `sips` (macOS).
The blocks go in with the turn's prompt, not through a tool result, so
they never pass the SDK's 1 MB stdout buffer that lost Alex's homework."""
import base64
import datetime as dt
import os
import random
import shutil
import subprocess
import time
import types

import pytest

from donna import _cap_msgraph as ms
from donna import attachments, daemon, llm, persons
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401

sips = pytest.mark.skipif(not shutil.which("sips"), reason="needs macOS sips")

# the smallest valid one-page PDF
PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
       b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
       b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
       b"trailer<</Root 1 0 R>>\n%%EOF\n")


def _att(path, mime="", uti=""):
    return {"path": str(path), "mime": mime, "uti": uti,
            "name": os.path.basename(str(path))}


def _heic(tmp_path, name="IMG_1175.heic", w=4032, h=3024, noise=False):
    """A phone photo as HEIC."""
    from PIL import Image
    if noise:
        im = Image.frombytes("RGB", (w, h),
                             random.Random(7).randbytes(w * h * 3))
    else:
        im = Image.new("RGB", (w, h), "white")
    png = tmp_path / (name + ".png")
    im.save(png)
    out = tmp_path / name
    subprocess.run(["sips", "-s", "format", "heic", str(png), "--out",
                    str(out)], capture_output=True, check=True)
    return out


@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d.transcribe = lambda m: ("", "not a voice message")
    for pid in persons.IDS:
        d.poll_person(pid)
    yield d
    d.shutdown()


def test_kinds():
    k = lambda p, mime="", uti="": attachments.kind(_att(p, mime, uti))
    assert k("a/IMG_1.heic", "image/heic", "public.heic") == "image"
    assert k("a/shot.PNG") == "image"
    assert k("a/hw.pdf", "application/pdf") == "pdf"
    assert k("a/notes.txt", "text/plain") == "text"
    assert k("a/data.csv") == "text" and k("a/README.md") == "text"
    assert k("a/essay.docx") == "other"
    assert k("a/Audio Message.caf", "", "com.apple.coreaudio-format") \
        == "audio"
    assert k("a/B1.pluginPayloadAttachment", "", "dyn.x") == "skip"


@sips
def test_a_txt_a_pdf_and_a_photo_go_to_claude_natively(
        donna, fake_llm, tmp_path):
    txt = tmp_path / "list.txt"
    txt.write_text("Grocery list:\n- oat milk\n- 12 eggs\n")
    pdf = tmp_path / "syllabus.pdf"
    pdf.write_bytes(PDF)
    photo = _heic(tmp_path)
    donna.io.say("alex", "Ok so this is the hw I have for the week. "
                          "Put them in my calendar",
                 attachments=[_att(photo, "image/heic", "public.heic")])
    donna.io.say("alex", "", attachments=[_att(txt, "text/plain")])
    donna.io.say("alex", "", attachments=[_att(pdf, "application/pdf")])
    assert donna.poll_person("alex") == 3
    assert len(fake_llm.runs) == 1                        # one turn, all
    run = fake_llm.runs[-1]
    blocks = run["attachments"]
    docs = [b for b in blocks if b["type"] == "document"]
    [img] = [b for b in blocks if b["type"] == "image"]
    # the photo: HEIC -> JPEG, full size (no shrinking under the limits)
    assert img["source"]["media_type"] == "image/jpeg"
    jpg = base64.b64decode(img["source"]["data"])
    assert jpg[:3] == b"\xff\xd8\xff"
    inbox = donna.inbox("alex")
    [saved] = [f for f in os.listdir(inbox) if f.endswith(".jpg")]
    assert attachments._pixels(os.path.join(inbox, saved)) == 4032
    # the PDF, byte for byte
    [p] = [d for d in docs if d["title"] == "syllabus.pdf"]
    assert p["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(p["source"]["data"]) == PDF
    # the text file, as text
    [t] = [d for d in docs if d["title"] == "list.txt"]
    assert t["source"] == {"type": "text", "media_type": "text/plain",
                           "data": "Grocery list:\n- oat milk\n- 12 eggs\n"}
    # the message text marks each file with a path; no inline data there
    prompt = run["prompt"]
    assert "Put them in my calendar" in prompt
    for name in ("IMG_1175.heic", "list.txt", "syllabus.pdf"):
        assert f" {name}, saved at {inbox}" in prompt
    assert len(prompt) < 100_000
    assert "[attached … saved at <path>]" in run["system"]
    assert donna.io.texts("alex") == ["on it"]
    assert donna.poll_person("alex") == 0                # handled once


@sips
def test_a_photo_is_shrunk_only_when_over_the_api_limit(tmp_path):
    small = _heic(tmp_path, "small.heic", 1200, 900)
    [f] = attachments.save({"rowid": 1, "attachments": [
        _att(small, "image/heic")]}, str(tmp_path / "in"))
    assert attachments._pixels(f["path"]) == 1200         # untouched size
    big = _heic(tmp_path, "noisy.heic", 4032, 3024, noise=True)
    [f] = attachments.save({"rowid": 2, "attachments": [
        _att(big, "image/heic")]}, str(tmp_path / "in"))
    size = os.path.getsize(f["path"])
    assert (size * 4 + 2) // 3 <= attachments.IMAGE_MAX_B64
    assert 1000 < attachments._pixels(f["path"]) < 4032   # shrunk, not tiny


def test_other_types_are_left_to_her_tools(donna, fake_llm, tmp_path):
    doc = tmp_path / "essay.docx"
    doc.write_bytes(b"PK\x03\x04 not really a docx")
    donna.io.say("alex", "can you look at this", attachments=[_att(doc)])
    assert donna.poll_person("alex") == 1
    run = fake_llm.runs[-1]
    assert not run["attachments"]
    assert "essay.docx, saved at" in run["prompt"]
    assert "open it with your tools" in run["prompt"]


def test_a_file_still_downloading_is_waited_for(donna, fake_llm, tmp_path):
    late = tmp_path / "late.txt"
    donna.io.say("alex", "", attachments=[_att(late, "text/plain")])
    assert donna.poll_person("alex") == 0 and not fake_llm.runs
    late.write_text("arrived")
    assert donna.poll_person("alex") == 1
    assert fake_llm.runs[-1]["attachments"][0]["source"]["data"] == "arrived"


def test_a_file_that_never_downloads_is_said_so(donna, fake_llm, tmp_path):
    donna.io.say("alex", "", attachments=[_att(tmp_path / "gone.pdf",
                                                "application/pdf")],
                 when=time.time() - attachments.WAIT_SECS - 5)
    assert donna.poll_person("alex") == 1
    assert "[attached PDF gone.pdf couldn't be opened: it never finished " \
           "downloading]" in fake_llm.runs[-1]["prompt"]


def test_a_turn_rejected_with_attachments_is_retried_with_paths(
        donna, fake_llm, tmp_path):
    pdf = tmp_path / "huge.pdf"
    pdf.write_bytes(PDF)
    calls = []

    def run(prompt, system, **kw):
        calls.append(kw.get("attachments"))
        if kw.get("attachments"):
            return llm.Result(error="invalid_request: too many pages")
        return llm.Result(text="got it")
    fake_llm.run = run
    import donna.llm as L
    L.run = run
    donna.io.say("alex", "", attachments=[_att(pdf, "application/pdf")])
    donna.poll_person("alex")
    assert calls[0] and calls[1] is None
    assert donna.io.texts("alex") == ["got it"]


def test_the_sdk_buffer_is_big_enough_for_an_image_read():
    assert llm.MAX_BUFFER >= 16 * 1024 * 1024


def test_all_day_outlook_events_start_and_end_at_midnight():
    sent = {}

    class HTTP:
        def request(self, method, url, json=None, **kw):
            sent.update(json)
            return types.SimpleNamespace(status_code=201, json=lambda: {},
                                         content=b"", text="")
    g = ms.Graph("alex", http=HTTP(), token="t")
    start = dt.datetime(2026, 10, 2, 9, 0)
    g.create_event("Due: MATH 450 HW4", start, start + dt.timedelta(hours=1),
                   all_day=True)
    assert sent["isAllDay"] is True
    assert sent["start"]["dateTime"] == "2026-10-02T00:00:00"
    assert sent["end"]["dateTime"] == "2026-10-03T00:00:00"
