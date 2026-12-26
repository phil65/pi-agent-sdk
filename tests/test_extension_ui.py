"""Extension UI requests (pi 1.9 `rpc-extension-ui.md`): handlers, answers, auto-cancel."""

import asyncio
import json
import logging
import sys
import textwrap
from typing import TYPE_CHECKING

import pytest

from pi_agent_sdk.client import RpcClient, RpcClientOptions


if TYPE_CHECKING:
    from pi_agent_sdk.models import ExtensionUIRequest


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shebang script")


def ui_request(request_id: str, method: str, **fields: object) -> dict:
    return {"type": "extension_ui_request", "id": request_id, "method": method, **fields}


SELECT = ui_request("u1", "select", title="Allow?", options=["Allow", "Block"], timeout=10000)
CONFIRM = ui_request("u2", "confirm", title="Clear?", message="All messages will be lost.")
INPUT = ui_request("u3", "input", title="Name", placeholder="type something...")
EDITOR = ui_request("u4", "editor", title="Edit", prefill="Line 1")
NOTIFY = ui_request("u5", "notify", message="Command blocked", notifyType="warning")
STATUS = ui_request("u6", "setStatus", statusKey="my-ext")  # statusText omitted: clear
DIALOGS = [SELECT, CONFIRM, INPUT, EDITOR]

# Like pi's extension commands: a prompt emits the extension's UI requests (the message
# holds them as JSON) and answers only when every dialog got its extension_ui_response.
FAKE_PI = """
import json, sys

LOG = sys.argv[-1]
DIALOGS = {"select", "confirm", "input", "editor"}

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def log(line):
    with open(LOG, "a") as f:
        f.write(line)

for line in sys.stdin:
    log(line)
    cmd = json.loads(line)
    if cmd["type"] != "prompt":
        continue
    requests = json.loads(cmd["message"])
    for request in requests:
        out(request)
    waiting = {r["id"] for r in requests if r["method"] not in
               {"notify", "setStatus", "setWidget", "setTitle", "set_editor_text"}}
    while waiting:
        answer = sys.stdin.readline()
        log(answer)
        waiting.discard(json.loads(answer)["id"])
    out({"id": cmd["id"], "type": "response", "command": "prompt", "success": True,
         "data": {"disposition": "handled"}})
"""


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "stdin.jsonl"


@pytest.fixture
async def client(tmp_path, log_path):
    script = tmp_path / "pi"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_PI))
    script.chmod(0o755)
    async with RpcClient(RpcClientOptions(cli_path=str(script), args=[str(log_path)])) as c:
        yield c


async def run_extension(client: RpcClient, *requests: dict) -> None:
    """Emit the requests; returns when pi got an answer to every dialog among them."""
    async with asyncio.timeout(5):
        assert await client.prompt(json.dumps(requests)) == "handled"


def answers(log_path) -> list[dict]:
    """The extension_ui_response records pi received."""
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    return [r for r in records if r["type"] == "extension_ui_response"]


async def test_a_handler_gets_typed_requests_and_answers_in_pi_format(client: RpcClient, log_path):
    seen: list[ExtensionUIRequest] = []

    async def answer(request: ExtensionUIRequest) -> None:
        seen.append(request)
        await asyncio.sleep(0)  # an async handler may await (the user, other commands)
        match request.method:
            case "select":
                assert request.options is not None
                await client.respond_extension_ui(request.id, value=request.options[1])
            case "confirm":
                await client.respond_extension_ui(request.id, confirmed=False)
            case "input":
                await client.respond_extension_ui(request.id, value="typed")
            case "editor":
                await client.respond_extension_ui(request.id, cancelled=True)

    client.on_extension_ui_request(answer)
    await run_extension(client, NOTIFY, *DIALOGS, STATUS)

    assert [r.method for r in seen] == [
        "notify",
        "select",
        "confirm",
        "input",
        "editor",
        "setStatus",
    ]
    assert seen[0].notify_type == "warning"
    assert (seen[1].options, seen[1].timeout) == (["Allow", "Block"], 10000)
    assert seen[2].message == "All messages will be lost."
    assert (seen[5].status_key, seen[5].status_text) == ("my-ext", None)
    assert [r.is_dialog for r in seen] == [False, True, True, True, True, False]
    assert answers(log_path) == [  # rpc-extension-ui.md "Responses to Pi"
        {"type": "extension_ui_response", "id": "u1", "value": "Block"},
        {"type": "extension_ui_response", "id": "u2", "confirmed": False},
        {"type": "extension_ui_response", "id": "u3", "value": "typed"},
        {"type": "extension_ui_response", "id": "u4", "cancelled": True},
    ]


@pytest.mark.parametrize("timeout", [1500, 1500.5])
async def test_a_dialog_can_have_any_number_as_timeout(client: RpcClient, log_path, timeout: float):
    """Extensions calculate it: `{ timeout: remaining / 2 }`."""
    seen: list[ExtensionUIRequest] = []

    async def answer(request: ExtensionUIRequest) -> None:
        seen.append(request)
        await client.respond_extension_ui(request.id, value="Allow")

    client.on_extension_ui_request(answer)
    await run_extension(client, {**SELECT, "timeout": timeout})
    assert [repr(r.timeout) for r in seen] == [repr(timeout)]
    assert answers(log_path) == [{"type": "extension_ui_response", "id": "u1", "value": "Allow"}]


async def test_without_a_handler_dialogs_are_cancelled_at_once(
    client: RpcClient, log_path, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO, logger="pi_agent_sdk"):
        await run_extension(client, NOTIFY, SELECT, CONFIRM)
    assert answers(log_path) == [  # nothing for the notification
        {"type": "extension_ui_response", "id": "u1", "cancelled": True},
        {"type": "extension_ui_response", "id": "u2", "cancelled": True},
    ]
    assert "No extension UI handler: cancelled the select dialog 'Allow?'" in caplog.text


async def test_unsubscribe_falls_back_to_the_cancel(client: RpcClient, log_path):
    seen = []
    unsubscribe = client.on_extension_ui_request(seen.append)
    await run_extension(client, NOTIFY)
    unsubscribe()
    unsubscribe()  # twice is fine
    await run_extension(client, INPUT)
    assert [r.id for r in seen] == ["u5"]
    assert answers(log_path) == [{"type": "extension_ui_response", "id": "u3", "cancelled": True}]


async def test_a_handler_that_raises_is_logged_and_its_dialog_cancelled(
    client: RpcClient, log_path, caplog: pytest.LogCaptureFixture
):
    def broken(request: ExtensionUIRequest) -> None:
        if request.method == "select":
            raise ValueError("sync handler")

    async def broken_async(request: ExtensionUIRequest) -> None:
        if request.method == "confirm":
            raise ValueError("async handler")
        if request.method == "notify":
            raise ValueError("notification")

    client.on_extension_ui_request(broken)
    client.on_extension_ui_request(broken_async)
    with caplog.at_level(logging.ERROR):
        await run_extension(client, NOTIFY, SELECT, CONFIRM)
    assert sorted(answers(log_path), key=lambda r: r["id"]) == [
        {"type": "extension_ui_response", "id": "u1", "cancelled": True},
        {"type": "extension_ui_response", "id": "u2", "cancelled": True},
    ]
    for error in ("sync handler", "async handler", "notification"):
        assert error in caplog.text


async def test_a_request_the_models_reject_is_still_cancelled(
    client: RpcClient, log_path, caplog: pytest.LogCaptureFixture
):
    """A dialog from a newer pi must not hang it; a notification needs no answer."""
    seen = []
    client.on_extension_ui_request(seen.append)
    with caplog.at_level(logging.WARNING):
        await run_extension(
            client,
            ui_request("u7", "pickColor", title="?"),
            ui_request("u8", "setWidget", widgetKey="k", widgetLines="no list"),
        )
    assert seen == []
    assert answers(log_path) == [{"type": "extension_ui_response", "id": "u7", "cancelled": True}]
    assert "extension UI request these models don't accept: pickColor" in caplog.text
    assert "extension UI request these models don't accept: setWidget" in caplog.text


async def test_respond_extension_ui_takes_exactly_one_answer(client: RpcClient):
    respond = client.respond_extension_ui
    with pytest.raises(ValueError, match="exactly one"):
        await respond("u1")  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="exactly one"):
        await respond("u1", value="a", confirmed=True)  # type: ignore[call-overload]
