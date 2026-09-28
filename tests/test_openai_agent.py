"""The OpenAI Responses adapter: the seam that replaced the Anthropic path.

These drive ApplicationAgent.apply() with a scripted OpenAI-shaped client and
assert the two directions of the adapter — that a computer_call turns into a
real executor action, and that the next request echoes the call back and answers
it with a computer_call_output carrying the screenshot. This is the closest we
can get to the live API without a key.
"""
from ajap import agent
from ajap.agent import (ApplicationAgent, _build_tools, _map_action, _to_input,
                        COMPUTER_TOOL_TYPE)
from ajap.fakes import FakeExecutor, ScriptedClient, computer, function_call, text


LISTING = {"id": "L1", "company": "Acme", "title": "SWE Intern",
           "url": "https://example.com/job"}


def _agent(store, cfg, client, executor=None):
    return ApplicationAgent(client, executor or FakeExecutor(), store, cfg,
                            ask_user=lambda q, c: "x")


# ------------------------------------------------------------- tool declarations

def test_build_tools_puts_the_computer_tool_first_and_flattens_functions():
    tools = _build_tools((1400, 875), list(agent.CUSTOM_TOOLS))
    comp = tools[0]
    assert comp["type"] == COMPUTER_TOOL_TYPE
    assert comp["display_width"] == 1400 and comp["display_height"] == 875
    assert comp["environment"] == "mac"
    # every custom tool is a flat function tool with `parameters`, not input_schema
    funcs = tools[1:]
    assert all(f["type"] == "function" for f in funcs)
    assert all("parameters" in f and "input_schema" not in f for f in funcs)
    assert {f["name"] for f in funcs} >= {"ask_user", "mark_prepared",
                                          "skip_application"}


# ------------------------------------------------------------- action mapping

def test_map_action_covers_the_common_vocabulary():
    assert _map_action({"type": "click", "x": 5, "y": 6}) == {
        "action": "left_click", "coordinate": [5, 6]}
    assert _map_action({"type": "click", "x": 5, "y": 6, "button": "right"}) == {
        "action": "right_click", "coordinate": [5, 6]}
    assert _map_action({"type": "double_click", "x": 1, "y": 2}) == {
        "action": "double_click", "coordinate": [1, 2]}
    assert _map_action({"type": "type", "text": "hi"}) == {
        "action": "type", "text": "hi"}
    assert _map_action({"type": "keypress", "keys": ["CTRL", "A"]}) == {
        "action": "key", "text": "ctrl+a"}
    scroll = _map_action({"type": "scroll", "x": 0, "y": 0, "scroll_y": 300})
    assert scroll["action"] == "scroll" and scroll["scroll_direction"] == "down"
    assert _map_action({"type": "wait"}) == {"action": "wait"}
    assert _map_action({"type": "screenshot"})["action"] == "screenshot"


# ------------------------------------------------------------- full round-trip

def test_apply_runs_a_computer_action_then_finishes(store, cfg):
    executor = FakeExecutor()
    client = ScriptedClient([
        [computer("cc_1", "click", x=100, y=200)],
        [function_call("fc_1", "mark_prepared", summary="filled", confident=True)],
    ])
    result = _agent(store, cfg, client, executor).apply(dict(LISTING))

    assert result.status == "prepared" and result.confident is True
    # the OpenAI click was mapped and actually executed
    clicks = [inp for act, inp in executor.actions if act == "left_click"]
    assert clicks and clicks[0]["coordinate"] == [100, 200]


def test_second_request_echoes_the_call_and_answers_with_a_screenshot(store, cfg):
    client = ScriptedClient([
        [computer("cc_1", "click", x=10, y=20)],
        [function_call("fc_1", "skip_application", reason="done testing")],
    ])
    _agent(store, cfg, client).apply(dict(LISTING))

    # the request that followed the computer action must contain both the
    # echoed computer_call and its matching output, or the API rejects it
    second = client.calls[1]["input"]
    kinds = [item.get("type") for item in second]
    assert "computer_call" in kinds
    output = next(i for i in second if i.get("type") == "computer_call_output")
    assert output["call_id"] == "cc_1"
    assert output["output"]["type"] == "computer_screenshot"
    assert output["output"]["image_url"].startswith("data:image/png;base64,")


def test_request_is_shaped_for_the_responses_api(store, cfg):
    client = ScriptedClient([[text("just looking")]])
    _agent(store, cfg, client).apply(dict(LISTING))
    call = client.calls[0]
    assert call["model"] == cfg.model
    assert isinstance(call["instructions"], str)
    assert call["store"] is False
    # tools carry the computer_use tool
    assert any(t["type"] == COMPUTER_TOOL_TYPE for t in call["tools"])


def test_function_result_becomes_a_function_call_output(store, cfg):
    # ask_user defers (unattended default) -> a function_call_output next turn
    client = ScriptedClient([
        [function_call("fc_1", "ask_user", question="Salary?")],
        [function_call("fc_2", "skip_application", reason="stop")],
    ])
    _agent(store, cfg, client).apply(dict(LISTING))
    second = client.calls[1]["input"]
    out = next(i for i in second if i.get("type") == "function_call_output")
    assert out["call_id"] == "fc_1"
    assert isinstance(out["output"], str) and out["output"]
