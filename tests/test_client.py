"""The client against a fake `pi --mode rpc` speaking the pi 1.9 wire format."""

import asyncio
import gc
import json
import os
import sys
import textwrap

import pytest

from pi_agent_sdk.client import RpcClient, RpcClientOptions, RpcError
from pi_agent_sdk.models import (
    AgentEndEvent,
    AgentSessionEventAdapter,
    AgentSettledEvent,
    ExtensionUIRequest,
    LabelEntry,
    MessageUpdateEvent,
    RpcBashCommand,
    SessionMessageEntry,
)


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shebang script")

TOTAL_TOKENS = 109
CACHE_WRITE_1H = 7
USAGE = {
    "input": 100,
    "output": 1,
    "cacheRead": 0,
    "cacheWrite": 8,
    "cacheWrite1h": CACHE_WRITE_1H,
    "totalTokens": TOTAL_TOKENS,
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
}
ASSISTANT = {
    "role": "assistant",
    "content": [{"type": "text", "text": "Hello"}],
    "api": "anthropic-messages",
    "provider": "anthropic",
    "model": "m",
    "usage": USAGE,
    "stopReason": "stop",
    "timestamp": 1,
    "durationMs": 12,
}

# Records a real pi 1.7 emits for one prompt: an overloaded first run that is
# retried (agent_end.willRetry), then the successful run and agent_settled.
RUN = [
    {"type": "agent_start"},
    {"type": "agent_end", "messages": [], "willRetry": True},
    {
        "type": "auto_retry_start",
        "attempt": 1,
        "maxAttempts": 3,
        "delayMs": 1,
        "errorMessage": "529 overloaded",
    },
    {"type": "agent_start"},
    {"type": "turn_start"},
    {
        "type": "message_update",
        "usage": USAGE,
        "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Hello"},
    },
    {
        "type": "message_update",
        "usage": USAGE,
        "assistantMessageEvent": {
            "type": "toolcall_start",
            "contentIndex": 1,
            "id": "call_1",
            "toolName": "bash",
        },
    },
    {"type": "message_end", "message": ASSISTANT},
    {"type": "turn_end", "message": ASSISTANT, "toolResults": []},
    {"type": "agent_end", "messages": [ASSISTANT], "willRetry": False},
    {"type": "auto_retry_end", "success": True, "attempt": 2},
    {"type": "agent_settled", "aborted": False},
]
ENTRIES = [
    {
        "type": "message",
        "id": "e1",
        "parentId": None,
        "timestamp": "2026-11-30T00:00:00Z",
        "message": {"role": "system", "content": "be brief", "timestamp": 1},
    },
    {
        "type": "label",
        "id": "e2",
        "parentId": "e1",
        "timestamp": "2026-11-30T00:00:01Z",
        "targetId": "e1",
        "label": "start",
    },
]

# A pi 1.9 llama.cpp model: `rank` and `label` are new in 1.9.
MODEL = {
    "id": "qwen3.8",
    "name": "Qwen 3.8",
    "api": "openai-completions",
    "provider": "llama-cpp",
    "baseUrl": "http://localhost:8080/v1",
    "reasoning": True,
    "input": ["text"],
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    "contextWindow": 32768,
    "maxTokens": 8192,
    "rank": 1,
    "label": "hf cache",
}

FAKE_PI = """
import json, sys, time

RUN = json.loads(sys.argv[-1])
ENTRIES = json.loads(sys.argv[-2])
MODEL = json.loads(sys.argv[-3])

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    cmd = json.loads(line)
    reply = {"id": cmd.get("id"), "type": "response", "command": cmd["type"], "success": True}
    match cmd["type"]:
        case "prompt" if cmd["message"] == "/slow":
            time.sleep(0.5)  # an extension command answers when it is done
            out({**reply, "data": {"disposition": "handled"}})
        case "prompt" if cmd["message"] == "/crash":
            sys.exit(3)
        case "prompt" if cmd["message"] == "crash mid-run":
            out({**reply, "data": {"disposition": "started"}})
            out({"type": "agent_start"})
            sys.exit(4)
        case "prompt" if cmd["message"] == "/own run":  # an extension command that prompts
            for event in [*RUN, {"type": "queue_update", "steering": [], "followUp": []}]:
                out(event)
            out({**reply, "data": {"disposition": "handled"}})
        case "prompt" if cmd["message"].startswith("/"):
            out({**reply, "data": {"disposition": "handled"}})
        case "prompt":
            if cmd["message"] == "early":  # held back until the run before has settled
                out(RUN[-1])
                out({"type": "compaction_start", "reason": "threshold"})
            out({**reply, "data": {"disposition": "started"}})
            for event in RUN:
                out(event)
        case "steer" | "follow_up":
            out({**reply, "data": {"disposition": "queued"}})
        case "clear_queue":
            out({**reply, "data": {"steering": ["a"], "followUp": []}})
        case "get_available_thinking_levels":
            out({**reply, "data": {"levels": ["off", "high", "max"]}})
        case "get_entries":
            entries = ENTRIES[1:] if cmd.get("since") == "e1" else ENTRIES
            out({**reply, "data": {"entries": entries, "leafId": "e2"}})
        case "get_tree":
            node = {"entry": ENTRIES[1], "children": [], "label": "start"}
            out({**reply, "data": {"tree": [{"entry": ENTRIES[0], "children": [node]}],
                                   "leafId": "e2"}})
        case "get_available_models":
            out({**reply, "data": {"models": [MODEL]}})
        case "clone":
            out({**reply, "data": {"cancelled": False}})
        case "bash" if cmd["command"] == "slow":
            time.sleep(0.5)
            out({**reply, "data": {"output": "", "exitCode": 0}})
        case "compact":
            time.sleep(0.5)
            data = {"summary": "s", "firstKeptEntryId": "e2", "tokensBefore": 9}
            out({**reply, "data": data})
        case "export_html":
            time.sleep(0.5)
            out({**reply, "data": {"path": "/x"}})
        case "bash":
            out({"type": "bash_execution_update", "id": cmd["id"], "delta": "hi\\n"})
            assert cmd.get("excludeFromContext") is True
            out({**reply, "data": {"output": "hi\\n", "exitCode": 0, "cancelled": False,
                                   "truncated": False}})
        case _:
            out({**reply, "success": False, "error": "unknown " + cmd["type"]})
"""


def fake_pi_options(tmp_path, **kwargs) -> RpcClientOptions:
    script = tmp_path / "pi"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_PI))
    script.chmod(0o755)
    args = [json.dumps(MODEL), json.dumps(ENTRIES), json.dumps(RUN)]
    return RpcClientOptions(cli_path=str(script), args=args, **kwargs)


@pytest.fixture
async def client(tmp_path):
    async with RpcClient(fake_pi_options(tmp_path)) as c:
        yield c


async def test_prompt_and_wait_waits_for_agent_settled(client: RpcClient):
    events = await client.prompt_and_wait("hi", timeout=5)

    assert [e.type for e in events] == [e["type"] for e in RUN]  # nothing dropped
    assert isinstance(events[1], AgentEndEvent)
    assert events[1].will_retry
    assert isinstance(events[-1], AgentSettledEvent)
    update = events[5]
    assert isinstance(update, MessageUpdateEvent)
    assert update.usage.total_tokens == TOTAL_TOKENS
    assert update.usage.cache_write1h == CACHE_WRITE_1H
    assert update.usage.model_dump(by_alias=True)["cacheWrite1h"] == CACHE_WRITE_1H


async def test_prompt_and_wait_returns_when_prompt_is_handled(client: RpcClient):
    assert await client.prompt_and_wait("/compact", timeout=5) == []


async def test_prompt_and_wait_ignores_the_end_of_the_run_before(client: RpcClient):
    """The prompt can arrive after pi stopped streaming, but before its `agent_settled`."""
    events = await client.prompt_and_wait("early", timeout=5)
    assert [e.type for e in events] == ["compaction_start", *(e["type"] for e in RUN)]


async def test_prompt_and_wait_returns_the_run_of_an_extension_command(client: RpcClient):
    events = await client.prompt_and_wait("/own run", timeout=5)
    assert [e.type for e in events] == [*(e["type"] for e in RUN), "queue_update"]


async def test_dispositions(client: RpcClient):
    assert await client.prompt("/name x") == "handled"
    assert await client.steer("s") == "queued"
    assert await client.follow_up("f") == "queued"


async def test_new_commands(client: RpcClient):
    queue = await client.clear_queue()
    assert (queue.steering, queue.follow_up) == (["a"], [])
    assert await client.get_available_thinking_levels() == ["off", "high", "max"]
    assert await client.clone() is False

    entries = await client.get_entries()
    assert isinstance(entries.entries[0], SessionMessageEntry)
    assert entries.entries[0].message.role == "system"
    assert entries.leaf_id == "e2"
    later = await client.get_entries(since="e1")
    assert [e.id for e in later.entries] == ["e2"]

    tree = await client.get_tree()
    child = tree.tree[0].children[0]
    assert isinstance(child.entry, LabelEntry)
    assert child.label == "start"


async def test_available_models_carry_rank_and_label(client: RpcClient):
    """Pi 1.9 ranks and labels models (llama.cpp presets, cache copies)."""
    [model] = await client.get_available_models()
    assert (model.rank, model.label) == (1, "hf cache")


async def test_bash_and_compact_outlast_the_response_timeout(tmp_path):
    """Both answer only when done: a long command must not time out (it did after 30 s)."""
    async with RpcClient(fake_pi_options(tmp_path, response_timeout=0.2)) as client:
        assert (await client.bash("slow")).exit_code == 0
        assert (await client.compact()).tokens_before == 9  # noqa: PLR2004
        with pytest.raises(TimeoutError, match="export_html"):
            await client.export_html()


async def test_prompt_outlasts_the_response_timeout(tmp_path):
    """Pi answers a prompt for an extension command only when the command is done."""
    async with RpcClient(fake_pi_options(tmp_path, response_timeout=0.2)) as client:
        assert await client.prompt("/slow") == "handled"
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1):
                await client.prompt("/slow")
        with pytest.raises(TimeoutError, match="response to prompt"):
            await client.prompt_and_wait("/slow", timeout=0.1)


@pytest.mark.parametrize("wait_for_run", [False, True])
async def test_a_large_prompt_waits_for_pi_to_read_stdin(tmp_path, *, wait_for_run: bool):
    """A slow startup must not fail a prompt that is already queued for delivery."""
    script = tmp_path / "slow_pi.py"
    ready = tmp_path / "ready"
    script.write_text(
        textwrap.dedent("""\
            import json, sys, time
            from pathlib import Path

            while not Path("ready").exists():
                time.sleep(0.01)
            for line in sys.stdin:
                request = json.loads(line)
                print(json.dumps({
                    "id": request["id"], "type": "response", "command": "prompt",
                    "success": True, "data": {"disposition": "handled"},
                }), flush=True)
            """),
    )
    options = RpcClientOptions(cli_path=[sys.executable, str(script)], cwd=str(tmp_path))
    # The payload exceeds the pipe buffer. Keep stdin unread past stdiorpc's 5 s flush timeout.
    async with RpcClient(options) as client:
        release = asyncio.get_running_loop().call_later(6, ready.touch)
        try:
            async with asyncio.timeout(15):
                if wait_for_run:
                    assert await client.prompt_and_wait("x" * (2**20), timeout=12) == []
                else:
                    assert await client.prompt("x" * (2**20)) == "handled"
        finally:
            release.cancel()


async def test_a_prompt_fails_at_once_when_pi_exits(client: RpcClient):
    with pytest.raises(RpcError, match="exited unexpectedly"):
        async with asyncio.timeout(5):
            await client.prompt("/crash")


@pytest.mark.parametrize("simulated", [False, True])
async def test_a_command_pi_does_not_read_fails(
    tmp_path, monkeypatch: pytest.MonkeyPatch, *, simulated: bool
):
    """The same with stdiorpc 0.2.0 and with later versions, which raise a `TimeoutError`."""
    script = tmp_path / "pi"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    script.chmod(0o755)
    async with RpcClient(RpcClientOptions(cli_path=str(script))) as client:
        channel = client._channel
        assert channel is not None
        flush = channel.flush

        async def give_up_early(timeout: float = 0.0) -> None:
            if simulated:
                msg = "Flush timed out"
                raise TimeoutError(msg)
            await flush(timeout=0.05)

        monkeypatch.setattr(channel, "flush", give_up_early)
        with pytest.raises(RpcError, match="while sending bash: Flush timed out"):
            await client.bash("x" * 1_000_000)
        assert not client._pending


async def test_a_prompt_fails_at_once_when_pi_has_closed_its_stdin(tmp_path):
    """No response can follow: without the error of the write the prompt waits forever."""
    script = tmp_path / "deaf_pi.py"
    script.write_text("import os, time\nos.close(0)\ntime.sleep(60)\n")
    async with RpcClient(RpcClientOptions(cli_path=[sys.executable, str(script)])) as client:
        async with asyncio.timeout(10):
            # The first one can still fit into the pipe while pi starts
            with pytest.raises(RpcError, match="Channel closed while sending prompt"):
                await client.prompt("x" * 2**20)
            with pytest.raises(RpcError, match="Channel closed while sending prompt"):
                await client.prompt("hi")


@pytest.mark.skipif(sys.platform == "win32", reason="a child does not inherit stdin there")
async def test_a_prompt_fails_when_pi_exits_and_its_child_keeps_stdin_open(tmp_path, caplog):
    """The pipe never breaks then, so the write goes on forever."""
    script = tmp_path / "dying_pi.py"
    script.write_text(
        textwrap.dedent("""\
            import subprocess, sys, time

            child = "import time; time.sleep(6)"
            out = subprocess.DEVNULL
            subprocess.Popen(
                [sys.executable, "-c", child], stdout=out, stderr=out, start_new_session=True
            )
            time.sleep(0.3)
            sys.exit(3)
            """),
    )
    async with RpcClient(RpcClientOptions(cli_path=[sys.executable, str(script)])) as client:
        async with asyncio.timeout(5):
            with pytest.raises(RpcError, match=r"exited unexpectedly \(code=3\)"):
                await client.prompt("x" * 2**20)
        gc.collect()
    assert "never retrieved" not in caplog.text


async def test_every_command_waits_until_pi_reads_it(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Commands behind a large record are queued with it: a timed-out flush is no failure."""
    script = tmp_path / "slow_pi.py"
    script.write_text(
        textwrap.dedent("""\
            import json, sys, time

            time.sleep(1.5)
            for line in sys.stdin:
                request = json.loads(line)
                print(json.dumps({
                    "id": request["id"], "type": "response", "command": request["type"],
                    "success": True,
                    "data": {"disposition": "handled"} if request["type"] == "steer" else {},
                }), flush=True)
            """),
    )
    options = RpcClientOptions(cli_path=[sys.executable, str(script)], response_timeout=20)
    async with RpcClient(options) as client:
        channel = client._channel
        assert channel is not None
        flush = channel.flush

        async def flush_impatiently(timeout: float = 5.0) -> None:
            await flush(timeout=timeout / 50)  # stdiorpc's 5 s are 0.1 s here

        monkeypatch.setattr(channel, "flush", flush_impatiently)
        async with asyncio.timeout(15):
            results = await asyncio.gather(
                client.steer("x" * 2**20), client.new_session(), client.abort()
            )
        assert results == ["handled", False, None]


@pytest.mark.parametrize("wait", [RpcClient.wait_for_idle, RpcClient.collect_events])
@pytest.mark.parametrize("state", ["new", "stopped", "stopped after exit"])
async def test_waiting_for_a_run_requires_a_started_client(tmp_path, wait, state: str):
    client = RpcClient(fake_pi_options(tmp_path))
    if state != "new":
        async with client:
            if state == "stopped after exit":
                with pytest.raises(RpcError, match="exited unexpectedly"):
                    await client.prompt_and_wait("/crash", timeout=5)

    with pytest.raises(RuntimeError, match="Client not started"):
        await wait(client, timeout=0)
    assert client._exit_error is None


async def test_waiting_for_a_run_fails_at_once_when_pi_exits(tmp_path):
    """A run cut short by pi's exit never settles: waiters must not sit out their timeout."""
    async with RpcClient(fake_pi_options(tmp_path)) as client:
        with pytest.raises(RpcError, match="exited unexpectedly"):
            async with asyncio.timeout(5):
                await client.prompt_and_wait("crash mid-run", timeout=30)
        # Later waits and commands fail at once too, instead of waiting for a dead process.
        for wait in (client.wait_for_idle(timeout=30), client.collect_events(timeout=30)):
            with pytest.raises(RpcError, match="exited unexpectedly"):
                async with asyncio.timeout(5):
                    await wait
        with pytest.raises(RpcError, match="exited unexpectedly"):
            async with asyncio.timeout(5):
                await client.prompt("hi")


async def test_a_waiter_started_before_the_run_fails_when_pi_exits(tmp_path):
    async with RpcClient(fake_pi_options(tmp_path)) as client:
        idle = asyncio.create_task(client.wait_for_idle(timeout=30))
        await asyncio.sleep(0)
        assert await client.prompt("crash mid-run") == "started"
        with pytest.raises(RpcError, match="exited unexpectedly"):
            async with asyncio.timeout(5):
                await idle


async def test_bash_streams_updates_and_excludes_from_context(client: RpcClient):
    seen = []
    client.on_event(seen.append)
    result = await client.bash("echo hi", exclude_from_context=True)
    assert result.exit_code == 0
    assert [(e.type, e.delta) for e in seen] == [("bash_execution_update", "hi\n")]


@pytest.mark.parametrize(
    "record",
    [
        {"type": "entry_appended", "entry": ENTRIES[1]},
        {"type": "session_info_changed"},
        {"type": "thinking_level_changed", "level": "max"},
        {
            "type": "summarization_retry_scheduled",
            "attempt": 1,
            "maxAttempts": 3,
            "delayMs": 2000,
            "errorMessage": "terminated",
        },
        {"type": "summarization_retry_attempt_start", "source": "branchSummary"},
        {"type": "summarization_retry_finished"},
        {"type": "extension_error", "extensionPath": "/x.ts", "event": "tool_call", "error": "e"},
        {
            "type": "tool_execution_end",
            "toolCallId": "c",
            "parentToolCallId": "p",
            "toolName": "bash",
            "result": {},
            "isError": False,
            "durationMs": 3,
        },
    ],
)
def test_session_events_validate(record):
    assert AgentSessionEventAdapter.validate_python(record).type == record["type"]


async def test_stop_and_restart_wait_for_the_previous_stop(client: RpcClient, monkeypatch):
    """The old process must finish closing before a second stop returns or a new pi starts."""
    closing = asyncio.Event()
    release = asyncio.Event()
    channel = client._channel
    assert channel is not None
    close = channel.close

    async def slow_close(**kwargs):
        closing.set()
        await release.wait()
        return await close(**kwargs)

    monkeypatch.setattr(channel, "close", slow_close)
    first = asyncio.create_task(client.stop())
    await closing.wait()
    second = asyncio.create_task(client.stop())
    restart = asyncio.create_task(client.start())
    try:
        await asyncio.sleep(0)  # let both tasks run
        assert not second.done()
        assert client._channel is None
    finally:
        release.set()
        await asyncio.gather(first, second, restart)
    assert await client.steer("hi") == "queued"


@pytest.mark.parametrize("nested", ["await", "task", "shield"])
@pytest.mark.parametrize("handler_type", ["async", "returns a task"])
async def test_cancelled_ui_handler_can_call_stop_during_shutdown(
    client: RpcClient, handler_type: str, nested: str
):
    """``stop()`` waits for the handler, so the handler's own ``stop()`` can't wait for it."""
    started = asyncio.Event()

    async def handler(request: ExtensionUIRequest) -> None:
        try:
            started.set()
            await asyncio.Future()
        finally:
            if nested == "task":
                await asyncio.create_task(client.stop())
            elif nested == "shield":
                await asyncio.shield(client.stop())
            else:
                await client.stop()

    if handler_type == "async":
        client.on_extension_ui_request(handler)
    else:
        client.on_extension_ui_request(lambda request: asyncio.create_task(handler(request)))
    client._handle_ui_request({"type": "extension_ui_request", "id": "ui_1", "method": "notify"})
    await started.wait()
    async with asyncio.timeout(5):
        await client.stop()
    await client.start()  # the lock is free again
    assert await client.steer("hi") == "queued"


@pytest.mark.parametrize("handler_type", ["async", "returns a task"])
@pytest.mark.parametrize("nested", ["await", "task"])
async def test_ui_handler_can_stop_and_restart_the_client(
    client: RpcClient, handler_type: str, nested: str
):
    done = asyncio.Event()

    async def handler(request: ExtensionUIRequest) -> None:
        await (asyncio.create_task(client.stop()) if nested == "task" else client.stop())
        await client.start()
        done.set()

    if handler_type == "async":
        client.on_extension_ui_request(handler)
    else:
        client.on_extension_ui_request(lambda request: asyncio.create_task(handler(request)))
    client._handle_ui_request({"type": "extension_ui_request", "id": "ui_1", "method": "notify"})
    async with asyncio.timeout(5):
        await done.wait()
    assert await client.steer("hi") == "queued"


async def test_task_of_a_finished_ui_handler_waits_for_a_running_stop(
    client: RpcClient, monkeypatch
):
    go = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    workers: list[asyncio.Task[None]] = []
    channel = client._channel
    assert channel is not None
    close = channel.close

    async def slow_close(**kwargs):
        closing.set()
        await release.wait()
        return await close(**kwargs)

    async def worker() -> None:
        await go.wait()
        await client.stop()

    async def handler(request: ExtensionUIRequest) -> None:
        workers.append(asyncio.create_task(worker()))

    monkeypatch.setattr(channel, "close", slow_close)
    client.on_extension_ui_request(handler)
    client._handle_ui_request({"type": "extension_ui_request", "id": "ui_1", "method": "notify"})
    await asyncio.gather(*client._ui_tasks)
    first = asyncio.create_task(client.stop())
    await closing.wait()
    go.set()
    try:
        await asyncio.sleep(0.05)
        assert not workers[0].done()
    finally:
        release.set()
        await asyncio.gather(first, *workers)


async def test_stop_closes_channel_and_preserves_stderr(tmp_path):
    """``stop()`` terminates the subprocess, finishes the reader task, and keeps stderr."""
    script = tmp_path / "sleeper"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "sys.stderr.write('boot diagnostic\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(30)\n"
    )
    script.chmod(0o755)
    client = RpcClient(RpcClientOptions(cli_path=str(script)))
    await client.start()
    reader_task = client._reader_task
    assert reader_task is not None
    assert client._channel is not None
    await client.stop()
    assert reader_task.done()
    assert client._reader_task is None
    assert client._channel is None
    assert "boot diagnostic" in client.stderr


async def test_start_raises_on_immediate_exit_with_stderr(tmp_path):
    """Immediate process exit during ``start()`` raises RuntimeError with stderr and cleans up."""
    script = tmp_path / "crasher"
    # A shell script, not Python: start() watches only 0.1 s for an immediate exit, and a
    # Python interpreter alone can take longer than that on a loaded machine.
    script.write_text("#!/bin/sh\necho 'boom on boot' >&2\nexit 2\n")
    script.chmod(0o755)
    client = RpcClient(RpcClientOptions(cli_path=str(script)))
    with pytest.raises(RuntimeError, match=r"code 2.*boom on boot"):
        await client.start()
    assert client._channel is None
    assert client._reader_task is None


async def test_non_json_noise_and_large_frames(tmp_path):
    """Non-JSON stdout lines are skipped and frames larger than 64 KiB decode cleanly."""
    script = tmp_path / "noisy_pi"
    big_text = "x" * 100_000
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdout.write('banner: not json\\n')\n"
        "sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        "    sys.stdout.write('noise before reply\\n')\n"
        "    reply = {\n"
        "        'id': cmd['id'],\n"
        "        'type': 'response',\n"
        "        'command': cmd['type'],\n"
        "        'success': True,\n"
        f"        'data': {{'text': {big_text!r}}},\n"
        "    }\n"
        "    sys.stdout.write(json.dumps(reply) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    script.chmod(0o755)
    async with RpcClient(RpcClientOptions(cli_path=str(script))) as client:
        assert await client.get_last_assistant_text() == big_text


async def test_json_lines_that_are_no_objects_are_skipped(tmp_path):
    """A stray JSON array or scalar on stdout killed the reader: later responses never came."""
    script = tmp_path / "stray_pi"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        "    sys.stdout.write('[\"response\"]\\n42\\n')\n"
        "    reply = {'id': cmd['id'], 'type': 'response', 'command': cmd['type'],\n"
        "             'success': True, 'data': {'text': 'ok'}}\n"
        "    sys.stdout.write(json.dumps(reply) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    script.chmod(0o755)
    options = RpcClientOptions(cli_path=str(script), response_timeout=2)
    async with RpcClient(options) as client:
        assert await client.get_last_assistant_text() == "ok"
        assert await client.get_last_assistant_text() == "ok"


async def test_rpc_error_response(client: RpcClient):
    """Error responses raise ``RpcError``."""
    with pytest.raises(RpcError, match="unknown get_state"):
        await client.get_state()


SYSTEM = {
    "role": "system",
    "content": "",
    "sections": {"preamble": "You are a coding assistant."},
    "toolsAdded": [
        {
            "name": "read",
            "description": "Read file contents",
            "parameters": {"type": "object"},
            "constrainedSampling": {"type": "json_schema", "strict": "prefer"},
        },
        {"name": "bash", "description": "Run", "parameters": {}, "constrainedSampling": False},
    ],
    "timestamp": 1,
}


def test_agent_end_with_the_system_message_and_its_tools_validates():
    """Pi 1.7 ends a run with the system message first, its tools constrained (live record)."""
    event = AgentSessionEventAdapter.validate_python({
        "type": "agent_end",
        "messages": [SYSTEM, ASSISTANT],
        "willRetry": False,
    })
    assert isinstance(event, AgentEndEvent)
    tools = event.messages[0].tools_added
    assert tools is not None
    assert tools[0].constrained_sampling is not None
    assert tools[1].constrained_sampling is False


def test_an_event_the_models_reject_is_reported(caplog: pytest.LogCaptureFixture):
    client = RpcClient()
    with caplog.at_level("WARNING"):
        client._handle_frame(b'{"type": "agent_end", "messages": "not a list"}')
    assert "Dropped a pi event" in caplog.text
    assert "agent_end" in caplog.text


def test_a_response_nobody_waits_for_is_not_reported_as_a_dropped_event(
    caplog: pytest.LogCaptureFixture,
):
    """A late response (its request timed out) is no event; an unparsable command's error is."""
    client = RpcClient()
    with caplog.at_level("WARNING"):
        client._handle_frame(
            b'{"type": "response", "id": "req_1", "command": "bash", "success": true, "data": {}}'
        )
        client._handle_frame(
            b'{"type": "response", "command": "parse", "success": false, "error": "bad JSON"}'
        )
    assert "Dropped" not in caplog.text
    assert "pi rejected command parse: bad JSON" in caplog.text


def test_bash_command_model_carries_exclude_from_context():
    command = RpcBashCommand(id="1", command="ls", exclude_from_context=True)
    assert command.model_dump(by_alias=True, exclude_none=True) == {
        "type": "bash",
        "id": "1",
        "command": "ls",
        "excludeFromContext": True,
    }


async def test_records_larger_than_16_mib_arrive(tmp_path):
    """Records over stdiorpc's default frame limit (16 MiB) were dropped: commands timed out."""
    script = tmp_path / "big_pi"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        "    msg = {'role': 'user', 'content': 'x' * (17 * 1024 * 1024), 'timestamp': 1}\n"
        "    reply = {'id': cmd['id'], 'type': 'response', 'command': cmd['type'],\n"
        "             'success': True, 'data': {'messages': [msg]}}\n"
        "    sys.stdout.write(json.dumps(reply) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    script.chmod(0o755)
    options = RpcClientOptions(cli_path=str(script), response_timeout=10)
    async with RpcClient(options) as client:
        [message] = await client.get_messages()
    assert len(message.content) == 17 * 1024 * 1024


def test_a_record_dropped_for_its_size_is_reported(caplog: pytest.LogCaptureFixture):
    with caplog.at_level("WARNING"):
        RpcClient._on_skipped("non_json", b"banner")
        RpcClient._on_skipped("oversized", b'{"type": "response"')
    assert "banner" not in caplog.text
    assert "Dropped a pi record larger than" in caplog.text


async def test_commands_outlast_response_timeout_for_extension_dialogs(tmp_path):
    """Session commands and queued input wait for extension UI dialogs past response_timeout."""
    script = tmp_path / "dialog_pi"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "pending = None\n"
        "def out(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        "    if cmd['type'] in ('new_session', 'switch_session', 'fork', 'clone',\n"
        "                       'steer', 'follow_up'):\n"
        "        pending = cmd\n"
        "        out({'type': 'extension_ui_request', 'id': 'ui_' + cmd['id'],\n"
        "             'method': 'confirm', 'title': 'Proceed?', 'message': '?'})\n"
        "    elif cmd['type'] == 'extension_ui_response' and pending is not None:\n"
        "        data = {'cancelled': False}\n"
        "        if pending['type'] == 'fork':\n"
        "            data['text'] = 'forked'\n"
        "        elif pending['type'] in ('steer', 'follow_up'):\n"
        "            data = {'disposition': 'queued'}\n"
        "        out({'id': pending['id'], 'type': 'response', 'command': pending['type'],\n"
        "             'success': True, 'data': data})\n"
        "        pending = None\n"
    )
    script.chmod(0o755)
    options = RpcClientOptions(cli_path=str(script), response_timeout=0.1)
    async with RpcClient(options) as client:

        async def slow_confirm(req):
            await asyncio.sleep(0.25)
            await client.respond_extension_ui(req.id, confirmed=True)

        client.on_extension_ui_request(slow_confirm)
        assert await client.new_session() is False
        assert await client.switch_session("/s.jsonl") is False
        assert (await client.fork("e1")).text == "forked"
        assert await client.clone() is False
        assert await client.steer("s") == "queued"
        assert await client.follow_up("f") == "queued"


@pytest.mark.parametrize("depth", [100, 500])
async def test_get_tree_handles_deeply_nested_sessions(tmp_path, depth: int):
    """Sessions with >=99 entries exceed anyenv's JSON depth and Pydantic's recursion limits."""
    script = tmp_path / "deep_tree_pi"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "n = int(os.environ['DEPTH'])\n"
        "tree = '[]'\n"
        "for i in reversed(range(n)):\n"
        "    entry = {'type': 'session_info', 'id': f'e{i}',\n"
        "             'parentId': f'e{i - 1}' if i else None,\n"
        "             'timestamp': '2026-01-01T00:00:00.000Z', 'name': f'n{i}'}\n"
        '    tree = \'[{"entry":%s,"children":%s}]\' % (json.dumps(entry), tree)\n'
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        '    reply = \'{"id":"%s","type":"response","command":"get_tree",\'\n'
        '    reply += \'"success":true,"data":{"tree":%s,"leafId":"e%d"}}\'\n'
        "    sys.stdout.write(reply % (cmd['id'], tree, n - 1) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    script.chmod(0o755)
    options = RpcClientOptions(cli_path=str(script), env={"DEPTH": str(depth)}, response_timeout=2)
    async with RpcClient(options) as client:
        result = await client.get_tree()
    assert result.leaf_id == f"e{depth - 1}"
    count = 0
    nodes = result.tree
    while nodes:
        assert nodes[0].entry.id == f"e{count}"
        count += 1
        nodes = nodes[0].children
    assert count == depth


async def test_records_with_lone_surrogates_are_decoded_with_replacement(tmp_path):
    """Lone surrogates from pi's JSON.stringify must not drop events or time out responses."""
    script = tmp_path / "surrogate_pi"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "def out(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    cmd = json.loads(line)\n"
        "    reply = {'id': cmd['id'], 'type': 'response', 'command': cmd['type'],\n"
        "             'success': True}\n"
        "    if cmd['type'] == 'get_commands':\n"
        "        out({**reply, 'data': {'commands': [{\n"
        "            'name': 't', 'description': 'ok 😀 ' + '\\ud83d...', 'source': 'prompt',\n"
        "            'sourceInfo': {'path': 'p', 'source': 'local',\n"
        "                           'scope': 'user', 'origin': 'top-level'},\n"
        "        }]}})\n"
        "    elif cmd['type'] == 'prompt':\n"
        "        out({**reply, 'data': {'disposition': 'started'}})\n"
        "        out({'type': 'agent_start'})\n"
        "        out({'type': 'agent_end', 'willRetry': False, 'messages': [\n"
        "            {'role': 'user', 'content': cmd['message'], 'timestamp': 1}]})\n"
        "        out({'type': 'agent_settled', 'aborted': False})\n"
        "    elif cmd['type'] == 'get_messages':\n"
        "        out({**reply, 'data': {'messages': [\n"
        "            {'role': 'user', 'content': 'hi \\udcff', 'timestamp': 1}]}})\n"
    )
    script.chmod(0o755)
    async with RpcClient(RpcClientOptions(cli_path=str(script), response_timeout=2)) as client:
        events = await client.prompt_and_wait("hi \udcff", timeout=2)
        assert [e.type for e in events] == ["agent_start", "agent_end", "agent_settled"]
        assert isinstance(events[1], AgentEndEvent)
        assert events[1].messages[0].content == "hi \ufffd"

        [msg] = await client.get_messages()
        assert msg.content == "hi \ufffd"

        [cmd] = await client.get_commands()
        assert cmd.description == "ok 😀 \ufffd..."


async def test_unparsable_response_for_pending_request_fails_promptly(
    caplog: pytest.LogCaptureFixture,
):
    """A malformed response matching a pending request fails that request with RpcError."""
    client = RpcClient()
    fut: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
    client._pending["req_1"] = fut
    with caplog.at_level("WARNING"):
        client._handle_frame(b'{"id": "req_1", "type": "response", "data": {broken')
    assert "req_1" not in client._pending
    assert "Failed to parse response for req_1" in caplog.text
    with pytest.raises(RpcError, match="Failed to parse response for req_1"):
        await fut


def test_options_repr_hides_env():
    """API keys passed in ``env`` must not leak into ``repr(RpcClientOptions)``."""
    options = RpcClientOptions(env={"ANTHROPIC_API_KEY": "sk-ant-secret"})
    rendered = repr(options)
    assert "sk-ant-secret" not in rendered
    assert "ANTHROPIC_API_KEY" not in rendered


async def test_cancelling_start_stops_the_spawned_process(tmp_path):
    """Cancelling ``start()`` during its startup check must not leave pi running."""
    pidfile = tmp_path / "pid"
    script = tmp_path / "sleeper"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "open(os.environ['PIDFILE'], 'w').write(str(os.getpid()))\n"
        "sys.stdin.read()\n"
    )
    script.chmod(0o755)
    client = RpcClient(RpcClientOptions(cli_path=str(script), env={"PIDFILE": str(pidfile)}))

    task = asyncio.create_task(client.start())
    while not (pidfile.exists() and pidfile.read_text()):
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    pid = int(pidfile.read_text())
    assert client._channel is None
    assert client._reader_task is None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)

    # Client can be started again cleanly after a cancelled start().
    await client.start()
    await client.stop()


async def test_prompt_and_wait_does_not_leak_future_exception_on_early_exit(client: RpcClient):
    """Exiting before answering ``prompt_and_wait()`` must not log an unretrieved future."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        with pytest.raises(RpcError, match="exited unexpectedly"):
            await client.prompt_and_wait("/crash", timeout=5)
        await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)
    assert loop_errors == []
