"""Tests for the pure module-level helpers in ajap.agent."""
from types import SimpleNamespace

from ajap import agent


def test_render_profile_empty():
    assert agent._render_profile({}) == "  (no profile set)"


def test_render_profile_sorted():
    out = agent._render_profile({"name": "Alex", "email": "a@b.c"})
    assert out == "  email: a@b.c\n  name: Alex"


def test_render_docs_empty():
    assert agent._render_docs([]) == "  (no documents uploaded)"


def test_render_docs():
    docs = [{"kind": "resume", "label": "Resume 2026", "path": "/d/resume.pdf"}]
    assert agent._render_docs(docs) == "  resume: Resume 2026 -> /d/resume.pdf"


def test_text_result_shape():
    block = agent._text_result("toolu_1", "hello")
    assert block == {"type": "tool_result", "tool_use_id": "toolu_1",
                     "content": [{"type": "text", "text": "hello"}]}
    assert "is_error" not in block


def test_text_result_error_flag():
    block = agent._text_result("toolu_2", "boom", is_error=True)
    assert block["is_error"] is True


def test_domain():
    assert agent._domain("https://boards.greenhouse.io/acme/jobs/1") == \
        "boards.greenhouse.io"
    assert agent._domain("") == ""


def test_from_response_passthrough():
    d = {"content": [{"type": "text", "text": "hi"}]}
    assert agent._from_response(d) is d


def test_from_response_normalizes_responses_output():
    """A Responses-API-shaped response -> internal content blocks."""
    fake = SimpleNamespace(usage=None, output=[
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "thinking out loud"}]},
        {"type": "computer_call", "call_id": "cc_1",
         "action": {"type": "click", "x": 10, "y": 20}},
        {"type": "function_call", "call_id": "fc_9", "name": "read_form",
         "arguments": "{}"},
    ])
    out = agent._from_response(fake)
    text, comp, fn = out["content"]
    assert text["type"] == "text" and text["text"] == "thinking out loud"
    # a computer_call becomes an internal computer tool_use with a mapped action
    assert comp["type"] == "tool_use" and comp["name"] == "computer"
    assert comp["id"] == "cc_1"
    assert comp["input"] == {"action": "left_click", "coordinate": [10, 20]}
    # a function_call becomes a named tool_use with parsed arguments
    assert fn["type"] == "tool_use" and fn["name"] == "read_form"
    assert fn["id"] == "fc_9" and fn["input"] == {}
    # each block keeps the raw item for verbatim round-trip
    assert all("_openai" in b for b in out["content"])


def test_from_response_maps_usage_and_cached_tokens():
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200,
                            input_tokens_details=SimpleNamespace(cached_tokens=800))
    out = agent._from_response(SimpleNamespace(usage=usage, output=[]))
    # cached tokens are split out so pricing bills them at the discounted rate
    assert out["usage"] == {"input": 200, "output": 200,
                            "cache_read": 800, "cache_write": 0}


def test_placeholder_re():
    assert agent.PLACEHOLDER_RE.search("pw={{PASSWORD}}")
    assert agent.PLACEHOLDER_RE.search("{{EMAIL}}")
    assert agent.PLACEHOLDER_RE.search("{{password}}") is None  # lowercase
    assert agent.PLACEHOLDER_RE.search("{PASSWORD}") is None    # single braces
