"""Reading the resume, so the agent answers from it instead of deferring.

The resume was uploaded from the start but only ever attached as a file — the
agent had no idea what was in it, which is why questions the resume answers
outright ("have you completed any internships?") were being deferred to the
operator.
"""
from ajap import resume


def test_text_resume_is_read(tmp_path):
    path = tmp_path / "cv.txt"
    path.write_text("Jane Doe\nB.S. Computer Science\nIntern at Acme")
    assert "B.S. Computer Science" in resume.extract_text(str(path))


def test_missing_file_is_not_an_error(tmp_path):
    assert resume.extract_text(str(tmp_path / "nope.pdf")) == ""
    assert resume.extract_text("") == ""


def test_unreadable_pdf_degrades_quietly(tmp_path):
    """A broken upload must not take down an application run."""
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"not really a pdf")
    assert resume.extract_text(str(path)) == ""


def test_whitespace_from_pdf_extraction_is_collapsed(tmp_path):
    path = tmp_path / "cv.txt"
    path.write_text("Name\n\n\n\nSkills:    Python,    Java\n\n")
    text = resume.extract_text(str(path))
    assert "\n\n\n" not in text
    assert "Skills: Python, Java" in text


def test_resume_path_is_picked_out_of_the_documents(tmp_path):
    docs = [{"kind": "letter", "path": "/tmp/letter.pdf"},
            {"kind": "resume", "path": "/tmp/cv.pdf"}]
    assert resume.resume_path(docs) == "/tmp/cv.pdf"
    assert resume.resume_path([]) == ""


def test_render_says_so_when_there_is_no_resume():
    text = resume.render([])
    assert "no readable resume" in text
    assert "profile above" in text


def test_long_documents_are_capped(tmp_path):
    path = tmp_path / "cv.txt"
    path.write_text("x" * 50000)
    assert len(resume.extract_text(str(path))) <= resume.MAX_CHARS
