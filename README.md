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
  and retry events, `bash_execution_update`. Extension UI requests and responses have models, but
  the client does not deliver or answer them yet.
- **The run lifecycle done right**: `prompt()` returns the prompt's disposition
  (`started` / `queued` / `handled`); `wait_for_idle()` and `prompt_and_wait()` wait for
  `agent_settled`, not the first `agent_end`, and return at once for a `handled` prompt.
- **Strict JSONL framing**: records are split on LF only, whatever their size.
- **Timeouts**: commands wait `RpcClientOptions.response_timeout` (30 s) for their response;
  `prompt`, `bash` and `compact` answer when done (a prompt for an extension command answers
  when the command finished) and wait as long as pi works on them. Bound them with
  `asyncio.timeout()`; `prompt_and_wait(timeout=...)` bounds the whole call.

## Strict models

The models ignore fields they don't know, so a newer pi keeps working. To find such fields (when
syncing with a new pi release, or in your own tests), set `PI_AGENT_SDK_STRICT_MODELS=1` before
`pi_agent_sdk` is imported: the models then reject unknown fields, and the client drops (and logs)
every event they reject.

## License

MIT
