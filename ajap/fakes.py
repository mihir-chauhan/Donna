"""Test doubles for driving the agent loop with no network and no display.

These let us close the feedback loop: a ScriptedClient plays a fixed sequence of
model turns, a FakeExecutor records actions and hands back a 1x1 screenshot, so
`ApplicationAgent.apply()` can be exercised end-to-end and asserted on.

The client mimics the **OpenAI Responses API** (`client.responses.create`),
returning objects with an `.output` list of typed items — the shape
`ajap.agent._from_response` normalises. The `computer`/`function_call`/`text`
helpers emit those items so a scripted turn reads naturally.
"""
from __future__ import annotations

import base64
import json


# A valid 1x1 PNG, so screenshots are well-formed without a real screen.
_PNG_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9"
    "awAAAABJRU5ErkJggg==")


class FakeScreen:
    def __init__(self, sent=(1400, 875)):
        self.sent = sent
        self.native = (2880, 1800)
        self.origin = (0, 0)
        self.grabs = 0

    def to_native(self, x, y):
        return x * 2, y * 2

    def grab(self) -> str:
        self.grabs += 1
        return base64.standard_b64encode(_PNG_1x1).decode()


class FakeExecutor:
    """Records every action; never moves a real mouse."""

    def __init__(self, screen=None, fail_on=None):
        self.screen = screen or FakeScreen()
        self.actions = []          # list of (action, input) actually run
        self.typed = []            # text actually typed (post secret-substitution)
        self.fail_on = fail_on or set()

    def run(self, action, inp):
        self.actions.append((action, dict(inp)))
        if action == "type":
            self.typed.append(inp.get("text", ""))
        if action in self.fail_on:
            return f"simulated failure on {action}"
        return None


class _Item:
    """A Responses output item, exposing model_dump() like the real SDK."""

    def __init__(self, d):
        self._d = d
        self.type = d.get("type")

    def model_dump(self):
        return dict(self._d)


class _Resp:
    def __init__(self, output):
        self.output = [_Item(b) for b in output]
        self.usage = None


class _Responses:
    def __init__(self, script):
        self._script = list(script)
        self._i = 0
        self.calls = []            # every kwargs the agent sent

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._i >= len(self._script):
            # Nothing scripted left — end the turn with a plain assistant
            # message (no tool call) so the agent terminates instead of looping.
            return _Resp([text("(script exhausted)")])
        turn = self._script[self._i]
        self._i += 1
        return _Resp(turn if isinstance(turn, list) else turn(kwargs))


class ScriptedClient:
    """Mimics `openai.OpenAI().responses.create`.

    `script` is a list where each item is either a list of Responses output-item
    dicts (the model's turn) or a callable(kwargs)->list for turns that need to
    react to what the agent sent (e.g. to read back the prior tool output).
    """

    def __init__(self, script):
        self.responses = _Responses(script)

    @property
    def calls(self):
        return self.responses.calls


def function_call(call_id: str, name: str, **args) -> dict:
    """A function tool call (ask_user, mark_prepared, read_form, ...)."""
    return {"type": "function_call", "call_id": call_id, "name": name,
            "arguments": json.dumps(args)}


# Kept for callers that still say tool_use: a function call by another name.
tool_use = function_call


def computer(call_id: str, action_type: str, **action) -> dict:
    """A computer_call with an OpenAI-shaped action (click, type, scroll, ...)."""
    return {"type": "computer_call", "call_id": call_id,
            "action": {"type": action_type, **action},
            "pending_safety_checks": []}


def text(t: str) -> dict:
    """An assistant message item."""
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": t}]}
