# AGENTS.md

## Overview

Unofficial async Python client for the pi coding agent's RPC mode (`pi --mode rpc`, JSONL over
stdio). **Not affiliated with the pi project**: keep that stated in the README and docs, and don't
use pi's logo or branding. Moved out of agentpool (`src/pi_sdk`) on 2026-11-30.

## Commands

```bash
uv sync --all-extras          # setup
uv run pytest                 # tests
uv run ruff check . && uv run ruff format --check .
uv run ty check               # type check (warnings fail too)
uv run mknodes build          # docs (README + auto-generated pages)
uv build
```

## Specs

Protocols / APIs this project implements (keep the Targets column up to date when touching
protocol code). Write "unpinned (tracks latest)" if no version is targeted.

| Spec | URL | Targets | Code | Update check |
|---|---|---|---|---|
| pi RPC mode | https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc.md | unpinned (tracks latest); last synced version: `.repodeck.toml` (incl. a live run; extension UI live-tested with an `-e` extension) | `src/pi_agent_sdk/models.py`, `src/pi_agent_sdk/client.py` | upstream `packages/coding-agent/src/modes/rpc/rpc-types.ts`, `rpc-client.ts`, `docs/json.md`, `docs/rpc-commands.md`, `docs/rpc-extension-ui.md`; https://github.com/earendil-works/pi/releases |

## Syncing with upstream

Upstream: https://github.com/earendil-works/pi (formerly `badlogic/pi-mono`), npm package
`@earendil-works/pi-coding-agent`.

1. Diff the RPC sources since the last sync (`gh api "repos/earendil-works/pi/commits?path=packages/coding-agent/src/modes/rpc&since=<date>"`),
   plus `packages/coding-agent/src/core/{agent-session,session-manager,messages}.ts`,
   `packages/agent/src/types.ts` and `packages/ai/src/types.ts` (message, usage and model types).
2. Port the changes to `models.py` / `client.py` with tests in `tests/test_client.py` (a fake
   `pi` script speaking the wire format).
3. Check live against the real CLI without model calls (`get_state`, `get_entries`, `get_tree`,
   `get_available_models`, ...) with strict models: set `PI_AGENT_SDK_STRICT_MODELS=1`, so `extra="forbid"`.
   `bunx --bun @earendil-works/pi-coding-agent@<version> --mode rpc --no-session` runs a given
   version without installing it.
   Then one short real prompt (`prompt_and_wait("Reply with exactly: pong")`, a fraction of a
   cent on the configured model): only a run emits the streamed events (`message_update`,
   `agent_end` with the system message and its tools, `agent_settled`). Every event type you
   expect must arrive: the client drops events its models reject (with a warning).
4. Update the `pin` in `.repodeck.toml` and the version in the README.

## Pitfalls

- RPC/JSON mode is **delta-only**: `message_update` carries `usage` and the
  `assistantMessageEvent` without the SDK's cumulative `message` / `partial` snapshots.
- `agent_end` ends one low-level run (`willRetry`); `agent_settled` means pi is done.
- Models use `extra="forbid"` only with `PI_AGENT_SDK_STRICT_MODELS=1` set at import time
  (`STRICT_MODELS` in `models.py`), `"ignore"` otherwise. `tests/conftest.py` sets it, so our
  suite is strict; users' test suites are not (a newer pi field would drop events there).
- Extension UI (`docs/rpc-extension-ui.md` upstream): `extension_ui_request` records are no
  session events; they arrive through the event validation's failure path
  (`RpcClient._handle_non_event`). Dialogs nobody handles get `{"cancelled": true}` at once.
- Read stdout in chunks and split on LF: single records (e.g. `get_available_models`) exceed
  asyncio's 64 KiB `readline()` limit.
