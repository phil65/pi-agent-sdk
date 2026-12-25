"""Each command method sends pi's wire format and parses its response (pi 1.9)."""

import json
import logging
import sys
import textwrap

import pytest

from pi_agent_sdk.client import RpcClient, RpcClientOptions, RpcError
from pi_agent_sdk.log import get_logger
from pi_agent_sdk.models import (
    ImageContent,
    UserMessage,
)


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shebang script")

MODEL = {
    "id": "m",
    "name": "M",
    "api": "anthropic-messages",
    "provider": "anthropic",
    "baseUrl": "https://example.invalid",
    "reasoning": False,
    "input": ["text"],
    "cost": {"input": 1, "output": 2, "cacheRead": 0, "cacheWrite": 0},
    "contextWindow": 1000,
    "maxTokens": 100,
}
SOURCE = {"path": "/p.md", "source": "local", "scope": "user", "origin": "top-level"}
# Response data per command type; commands without an entry answer without data.
REPLIES = {
    "prompt": {"disposition": "started"},
    "steer": {"disposition": "queued"},
    "follow_up": {"disposition": "handled"},
    "new_session": {"cancelled": True},
    "get_state": {
        "model": MODEL,
        "thinkingLevel": "off",
        "isStreaming": False,
        "isCompacting": False,
        "steeringMode": "all",
        "followUpMode": "one-at-a-time",
        "sessionId": "s1",
        "autoCompactionEnabled": True,
        "messageCount": 0,
        "pendingMessageCount": 0,
    },
    "set_model": MODEL,
    "compact": {"summary": "short", "firstKeptEntryId": "e1", "tokensBefore": 5},
    "get_session_stats": {
        "sessionId": "s1",
        "userMessages": 1,
        "assistantMessages": 1,
        "toolCalls": 0,
        "toolResults": 0,
        "totalMessages": 2,
        "tokens": {"input": 3, "output": 4, "cacheRead": 0, "cacheWrite": 0, "total": 7},
        "cost": 0.5,
    },
    "export_html": {"path": "/out.html"},
    "switch_session": {"cancelled": False},
    "fork": {"text": "hi", "cancelled": False},
    "get_fork_messages": {"messages": [{"entryId": "e1", "text": "hi"}]},
    "get_last_assistant_text": {"text": None},
    "get_messages": {"messages": [{"role": "user", "content": "hi", "timestamp": 1}]},
    "get_commands": {"commands": [{"name": "review", "source": "prompt", "sourceInfo": SOURCE}]},
}

FAKE_PI = """
import json, sys

REPLIES = json.loads(sys.argv[-1])
LOG = sys.argv[-2]

for line in sys.stdin:
    cmd = json.loads(line)
    with open(LOG, "a") as f:
        f.write(line)
    reply = {"id": cmd["id"], "type": "response", "command": cmd["type"], "success": True}
    if cmd["type"] in REPLIES:
        reply["data"] = REPLIES[cmd["type"]]
    if cmd["type"] == "exit":
        sys.exit(3)
    sys.stdout.write(json.dumps(reply) + "\\n")
    sys.stdout.flush()
"""


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "commands.jsonl"


@pytest.fixture
async def client(tmp_path, log_path):
    script = tmp_path / "pi"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_PI))
    script.chmod(0o755)
    options = RpcClientOptions(cli_path=str(script), args=[str(log_path), json.dumps(REPLIES)])
    async with RpcClient(options) as c:
        yield c


def sent(log_path) -> list[dict]:
    """The commands the fake received, without their request ids."""
    lines = log_path.read_text().splitlines()
    return [{k: v for k, v in json.loads(line).items() if k != "id"} for line in lines]


async def test_commands_send_the_wire_format_and_parse_responses(client: RpcClient, log_path):
    image = ImageContent(data="aGk=", mime_type="image/png")
    assert await client.prompt("p", images=[image], streaming_behavior="steer") == "started"
    assert await client.steer("s", images=[image]) == "queued"
    assert await client.follow_up("f") == "handled"
    assert await client.new_session(parent_session="/parent.jsonl") is True
    state = await client.get_state()
    assert state.model is not None
    assert (state.session_id, state.model.id) == ("s1", "m")
    assert (await client.set_model("anthropic", "m")).context_window == 1000  # noqa: PLR2004
    assert await client.cycle_model() is None  # only one model: no data
    assert await client.cycle_thinking_level() is None  # no reasoning: no data
    await client.set_thinking_level("high")
    await client.set_steering_mode("one-at-a-time")
    await client.set_follow_up_mode("all")
    assert (await client.compact("keep the API")).summary == "short"
    await client.set_auto_compaction(False)
    await client.set_auto_retry(True)
    await client.abort_retry()
    await client.abort()
    await client.abort_bash()
    stats = await client.get_session_stats()
    assert (stats.tokens.total, stats.cost) == (7, 0.5)
    assert await client.export_html("/out.html") == "/out.html"
    assert await client.switch_session("/s.jsonl") is False
    assert (await client.fork("e1")).text == "hi"
    assert [m.entry_id for m in await client.get_fork_messages()] == ["e1"]
    assert await client.get_last_assistant_text() is None
    await client.set_session_name("demo")
    assert await client.get_messages() == [UserMessage(content="hi", timestamp=1)]
    [command] = await client.get_commands()
    assert (command.name, command.source_info.scope) == ("review", "user")

    image_wire = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
    assert sent(log_path) == [
        {"type": "prompt", "message": "p", "images": [image_wire], "streamingBehavior": "steer"},
        {"type": "steer", "message": "s", "images": [image_wire]},
        {"type": "follow_up", "message": "f"},
        {"type": "new_session", "parentSession": "/parent.jsonl"},
        {"type": "get_state"},
        {"type": "set_model", "provider": "anthropic", "modelId": "m"},
        {"type": "cycle_model"},
        {"type": "cycle_thinking_level"},
        {"type": "set_thinking_level", "level": "high"},
        {"type": "set_steering_mode", "mode": "one-at-a-time"},
        {"type": "set_follow_up_mode", "mode": "all"},
        {"type": "compact", "customInstructions": "keep the API"},
        {"type": "set_auto_compaction", "enabled": False},
        {"type": "set_auto_retry", "enabled": True},
        {"type": "abort_retry"},
        {"type": "abort"},
        {"type": "abort_bash"},
        {"type": "get_session_stats"},
        {"type": "export_html", "outputPath": "/out.html"},
        {"type": "switch_session", "sessionPath": "/s.jsonl"},
        {"type": "fork", "entryId": "e1"},
        {"type": "get_fork_messages"},
        {"type": "get_last_assistant_text"},
        {"type": "set_session_name", "name": "demo"},
        {"type": "get_messages"},
        {"type": "get_commands"},
    ]


async def test_a_process_exit_fails_the_pending_request(client: RpcClient):
    with pytest.raises(RpcError, match=r"exited unexpectedly \(code=3\)"):
        await client._send({"type": "exit"})


async def test_listener_errors_are_logged_and_unsubscribe_works(
    client: RpcClient, caplog: pytest.LogCaptureFixture
):
    def broken(event):
        raise ValueError(event.type)

    seen = []
    client.on_event(broken)
    unsubscribe = client.on_event(seen.append)
    record = b'{"type": "turn_start"}'
    with caplog.at_level(logging.ERROR):
        client._handle_frame(record)
    assert [e.type for e in seen] == ["turn_start"]
    assert "Event listener error" in caplog.text

    unsubscribe()
    unsubscribe()  # twice is fine
    client._handle_frame(record)
    assert len(seen) == 1


async def test_wait_for_idle_times_out(client: RpcClient):
    with pytest.raises(TimeoutError, match="idle"):
        await client.wait_for_idle(timeout=0.05)
    with pytest.raises(TimeoutError, match="collecting events"):
        await client.collect_events(timeout=0.05)


async def test_lifecycle_errors(client: RpcClient):
    with pytest.raises(RuntimeError, match="already started"):
        await client.start()
    await client.stop()
    await client.stop()  # idempotent
    with pytest.raises(RuntimeError, match="not started"):
        await client.get_state()


def test_get_logger_prefixes_and_sets_the_level():
    logger = get_logger("client", log_level="DEBUG")
    assert logger.name == "pi_agent_sdk.client"
    assert logger.level == logging.DEBUG


async def test_omitted_optional_text_fields_in_responses(tmp_path):
    """Pi drops ``undefined`` fields when serializing JSON (empty text or cancelled fork)."""
    replies = {
        "fork": {"cancelled": True},
        "get_last_assistant_text": {},
    }
    script = tmp_path / "pi"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_PI))
    script.chmod(0o755)
    log_path = tmp_path / "commands.jsonl"
    options = RpcClientOptions(cli_path=str(script), args=[str(log_path), json.dumps(replies)])
    async with RpcClient(options) as c:
        fork = await c.fork("e1")
        assert fork.cancelled is True
        assert fork.text is None
        assert await c.get_last_assistant_text() is None
