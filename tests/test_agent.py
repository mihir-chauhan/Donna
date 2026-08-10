"""Tests for ApplicationAgent private methods with fully faked dependencies.

We never call .apply() here — just construct the agent with injected fakes and
exercise _prune_images and _substitute_secrets directly.
"""
import pytest

from ajap.agent import ApplicationAgent
from ajap.config import AppConfig


class FakeScreen:
    sent = (100, 100)

    def grab(self):
        return "aW1hZ2U="  # unused here


class FakeExecutor:
    screen = FakeScreen()

    def run(self, action, inp):
        return None


@pytest.fixture
def agent(store):
    return ApplicationAgent(
        client=object(),
        executor=FakeExecutor(),
        store=store,
        cfg=AppConfig(),
        ask_user=lambda q, c: "x",
    )


def _image_block(i):
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/png",
                       "data": "img%d" % i}}


def test_prune_images_keeps_last_n(agent):
    # Pruning is opt-in now (the default is 0 = keep all and let the prompt
    # cache pay for them), so ask for it explicitly.
    agent.cfg.max_images_in_context = 3
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "go"}]},
    ]
    for i in range(5):
        messages.append({"role": "assistant",
                         "content": [{"type": "text", "text": "turn %d" % i}]})
        messages.append({"role": "user",
                         "content": [{"type": "tool_result",
                                      "tool_use_id": "t%d" % i,
                                      "content": [{"type": "text", "text": "ok"}]},
                                     _image_block(i)]})

    agent._prune_images(messages)

    images = [b for m in messages if isinstance(m.get("content"), list)
              for b in m["content"] if b.get("type") == "image"]
    assert len(images) == 3
    # the newest three survive
    assert [b["source"]["data"] for b in images] == ["img2", "img3", "img4"]
    # the two oldest are replaced with a text note in place
    pruned = [b for m in messages if isinstance(m.get("content"), list)
              for b in m["content"]
              if b.get("type") == "text" and "pruned" in b.get("text", "")]
    assert len(pruned) == 2
    assert pruned[0] == {"type": "text", "text": "[older screenshot pruned]"}


def test_prune_images_noop_under_limit(agent):
    messages = [{"role": "user", "content": [_image_block(0), _image_block(1)]}]
    agent._prune_images(messages)
    types = [b["type"] for b in messages[0]["content"]]
    assert types == ["image", "image"]


def test_substitute_secrets_replaces_placeholder(agent):
    agent._secrets = {"{{PASSWORD}}": "hunter2"}
    inp = {"action": "type", "text": "pw={{PASSWORD}}"}
    out = agent._substitute_secrets(inp)
    assert out["text"] == "pw=hunter2"
    assert out["action"] == "type"
    # original input dict is not mutated
    assert inp["text"] == "pw={{PASSWORD}}"


def test_substitute_secrets_multiple(agent):
    agent._secrets = {"{{EMAIL}}": "me@example.com", "{{PASSWORD}}": "hunter2"}
    out = agent._substitute_secrets({"action": "type",
                                     "text": "{{EMAIL}}:{{PASSWORD}}"})
    assert out["text"] == "me@example.com:hunter2"


def test_substitute_secrets_passthrough(agent):
    # no secrets registered -> same object back
    inp = {"action": "type", "text": "pw={{PASSWORD}}"}
    assert agent._substitute_secrets(inp) is inp

    # secrets registered but no placeholder in text -> same object back
    agent._secrets = {"{{PASSWORD}}": "hunter2"}
    plain = {"action": "type", "text": "hello"}
    assert agent._substitute_secrets(plain) is plain

    # non-text actions untouched
    click = {"action": "left_click", "coordinate": [10, 10]}
    assert agent._substitute_secrets(click) is click
