# Pi Agent SDK

[![PyPI License](https://img.shields.io/pypi/l/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Package status](https://img.shields.io/pypi/status/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Monthly downloads](https://img.shields.io/pypi/dm/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Distribution format](https://img.shields.io/pypi/format/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Wheel availability](https://img.shields.io/pypi/wheel/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Python version](https://img.shields.io/pypi/pyversions/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Implementation](https://img.shields.io/pypi/implementation/pi-agent-sdk.svg)](https://pypi.org/project/pi-agent-sdk/)
[![Releases](https://img.shields.io/github/downloads/phil65/pi-agent-sdk/total.svg)](https://github.com/phil65/pi-agent-sdk/releases)
[![Github Contributors](https://img.shields.io/github/contributors/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/graphs/contributors)
[![Github Forks](https://img.shields.io/github/forks/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/forks)
[![Github Issues](https://img.shields.io/github/issues/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/issues)
[![Github Issues](https://img.shields.io/github/issues-pr/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/pulls)
[![Github Watchers](https://img.shields.io/github/watchers/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/watchers)
[![Github Stars](https://img.shields.io/github/stars/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/stars)
[![Github Repository size](https://img.shields.io/github/repo-size/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk)
[![Github last commit](https://img.shields.io/github/last-commit/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/commits)
[![Github release date](https://img.shields.io/github/release-date/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk/releases)
[![Github language count](https://img.shields.io/github/languages/count/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk)
[![Github commits this month](https://img.shields.io/github/commit-activity/m/phil65/pi-agent-sdk)](https://github.com/phil65/pi-agent-sdk)
[![Package status](https://codecov.io/gh/phil65/pi-agent-sdk/branch/main/graph/badge.svg)](https://codecov.io/gh/phil65/pi-agent-sdk/)
[![PyUp](https://pyup.io/repos/github/phil65/pi-agent-sdk/shield.svg)](https://pyup.io/repos/github/phil65/pi-agent-sdk/)

[Read the documentation!](https://phil65.github.io/pi-agent-sdk/)

> [!IMPORTANT]
> **Unofficial.** This package is not affiliated with, maintained or endorsed by the authors of
> [pi](https://github.com/earendil-works/pi). It is an independent client for pi's documented
> [RPC mode](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc.md).
> For pi itself, see the official project.

Async Python client for the [pi coding agent](https://github.com/earendil-works/pi)
(`@earendil-works/pi-coding-agent`). It starts `pi --mode rpc` as a subprocess, speaks its JSONL
protocol over stdin/stdout, and gives you typed Pydantic models for every command, response and
event.

Tracks pi's RPC protocol (last synced with pi 1.9.0).

## Install

```bash
pip install pi-agent-sdk
npm install -g @earendil-works/pi-coding-agent   # the pi CLI itself
```

## Usage

```python
import asyncio

from pi_agent_sdk import RpcClient, RpcClientOptions
from pi_agent_sdk.models import (
    AgentSessionEvent,
    AgentSettledEvent,
    EventTextDelta,
    MessageUpdateEvent,
)


def print_text(event: AgentSessionEvent) -> None:
    """Print streamed text as it arrives."""
    match event:
        case MessageUpdateEvent(assistant_message_event=EventTextDelta(delta=delta)):
            print(delta, end="", flush=True)


async def main() -> None:
    options = RpcClientOptions(cwd="/my/project", provider="anthropic")
    async with RpcClient(options) as client:
        client.on_event(print_text)
        # Send a prompt and wait until pi settles (retries and compaction included)
        events = await client.prompt_and_wait("Summarize this repository", timeout=300)
        assert isinstance(events[-1], AgentSettledEvent)

        print(await client.get_last_assistant_text())
        stats = await client.get_session_stats()
        print(stats.tokens.total, stats.cost)


asyncio.run(main())
```

What you get:

- **All RPC commands** as methods: prompting (`prompt`, `steer`, `follow_up`, `abort`,
  `clear_queue`), model and thinking level, compaction, retries, `bash`, sessions (`new_session`,
  `switch_session`, `fork`, `clone`, `get_entries`, `get_tree`, `export_html`), messages and
  commands.
- **Typed events**: agent / turn / message / tool lifecycle, `agent_settled`, queue, compaction
  and retry events, `bash_execution_update`.
- **Extension UI**: dialogs and notifications of pi extensions (`ctx.ui`) reach your handler,
  which answers the dialogs; without a handler, dialogs are cancelled at once so pi never waits.
- **The run lifecycle done right**: `prompt()` returns the prompt's disposition
  (`started` / `queued` / `handled`); `wait_for_idle()` and `prompt_and_wait()` wait for
  `agent_settled`, not the first `agent_end`, and return at once for a `handled` prompt.
- **Strict JSONL framing**: records are split on LF only, whatever their size.
- **Timeouts**: commands wait `RpcClientOptions.response_timeout` (30 s) for their response;
  `prompt`, `bash`, `compact`, `new_session`, `switch_session`, `fork` and `clone` answer when
  done (including extension commands and dialogs) and wait as long as pi works on them. Bound
  them with `asyncio.timeout()`; `prompt_and_wait(timeout=...)` bounds the whole call. If pi
  exits, pending commands and waits for `agent_settled` fail at once with `RpcError`, and so do
  later ones (`stop()` and `start()` again to restart pi).

## Extension UI

pi extensions can ask the user through `ctx.ui`: dialogs (`select`, `confirm`, `input`, `editor`)
wait for an answer, the other methods (`notify`, `setStatus`, `setWidget`, `setTitle`,
`set_editor_text`) are fire-and-forget. Register a handler (sync or `async`) to get both as
`ExtensionUIRequest` models, and answer dialogs with `respond_extension_ui()`:

```python
from pi_agent_sdk.models import ExtensionUIRequest


async def ask_user(request: ExtensionUIRequest) -> None:
    match request.method:
        case "confirm":
            await client.respond_extension_ui(request.id, confirmed=True)
        case "select" if request.options:
            await client.respond_extension_ui(request.id, value=request.options[0])
        case "input" | "editor":
            await client.respond_extension_ui(request.id, value="some text")
        case "notify":
            print(request.message)


unsubscribe = client.on_extension_ui_request(ask_user)
```

`respond_extension_ui(request_id, ...)` takes exactly one of `value=` (select, input, editor),
`confirmed=` (confirm) or `cancelled=True` (any dialog), as in pi's
[RPC extension UI](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc-extension-ui.md)
protocol.

**Default:** while no handler is registered, the client cancels every dialog right away (the
extension gets `undefined`, or `false` for a confirm) and logs that at info level; notifications
are ignored. A handler that raises is logged and its dialog cancelled. A dialog your handler never
answers waits for its own `timeout` (if the extension set one), so answer every dialog.

## Strict models

The models ignore fields they don't know, so a newer pi keeps working. To find such fields (when
syncing with a new pi release, or in your own tests), set `PI_AGENT_SDK_STRICT_MODELS=1` before
`pi_agent_sdk` is imported: the models then reject unknown fields, and the client drops (and logs)
every event they reject.

## License

MIT
