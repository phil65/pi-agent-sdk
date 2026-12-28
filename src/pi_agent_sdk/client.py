"""Async Python RPC client for pi's coding agent.

Spawns the agent in RPC mode and provides a typed async API for all operations.
Communication uses JSONL over stdin/stdout.
"""

# PEP 810 (3.15+): anyenv (about 150 modules) loads when the first record is parsed,
# not on import. Ignored on 3.14.
__lazy_modules__ = ["anyenv"]

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
import contextlib
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field
import inspect
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
from typing import TYPE_CHECKING, Any, Literal, Self, overload

import anyenv
from pydantic import ValidationError
from stdiorpc import ChannelClosedError, Framing, StdioChannel

from pi_agent_sdk.models import (
    AgentMessageAdapter,
    AgentSessionEvent,
    AgentSessionEventAdapter,
    AvailableThinkingLevelsData,
    BashResult,
    ClearQueueData,
    CloneData,
    CompactionResult,
    CycleModelData,
    CycleThinkingLevelData,
    EntriesData,
    ExportHtmlData,
    ExtensionUIRequest,
    ExtensionUIResponseCancel,
    ExtensionUIResponseConfirm,
    ExtensionUIResponseValue,
    ForkData,
    ForkMessageEntry,
    LastAssistantTextData,
    Model,
    PromptData,
    QueuedInputData,
    RpcSessionState,
    RpcSlashCommand,
    SessionStats,
    SessionTreeNode,
    SwitchSessionData,
    TreeData,
)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from pi_agent_sdk.models import (
        AgentMessage,
        ImageContent,
        PromptDisposition,
        QueuedInputDisposition,
        SteeringMode,
        ThinkingLevel,
    )


logger = logging.getLogger(__name__)


class RpcError(Exception):
    """Raised when the RPC agent returns an error response."""


@dataclass
class RpcClientOptions:
    """Configuration for the RPC client."""

    cli_path: str | Sequence[str] = "pi"
    """Executable or command prefix used to start pi (e.g. `"pi"` or `["node", "cli.js"]`)."""
    cwd: str | None = None
    env: dict[str, str] | None = field(default=None, repr=False)
    provider: str | None = None
    model: str | None = None
    args: list[str] = field(default_factory=list)
    response_timeout: float = 30.0
    """Seconds to wait for a command's response.

    `prompt`, `steer`, `follow_up`, `bash`, `compact`, `new_session`, `switch_session`,
    `fork` and `clone` wait for pi to finish, including extension input handlers and
    UI dialogs. Use `abort_bash()` or `abort()` to interrupt a shell command or run,
    or bound the wait with `asyncio.timeout()`. If pi exits, these commands fail at
    once, like waits for `agent_settled`.
    """


EventListener = Callable[[AgentSessionEvent], None]
ExtensionUIHandler = Callable[[ExtensionUIRequest], Awaitable[None] | None]
"""Handles an extension UI request; may be sync or async (`async def`)."""

# Largest stdout record read. stdiorpc's default (16 MiB) is too small: `get_messages`,
# `get_entries` or `agent_end` of a long session with images can be bigger, and a dropped
# response leaves its command waiting.
_MAX_RECORD_BYTES = 512 * 1024 * 1024

# stdiorpc has no "wait as long as it takes" for a flush. The response timeout or the caller's
# own one ends the wait of a command, and so does the end of pi's process or stdin.
_NO_FLUSH_TIMEOUT = 10 * 365 * 24 * 3600.0

_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_PENDING_ID_RE = re.compile(rb'"id"\s*:\s*"([^"]+)"')
_NPM_PROG_NODE_RE = re.compile(
    r'SET\s+"?_prog=(?:(?:%dp0%|%~dp0)[\\/]?)?node(?:\.exe)?"?',
    re.IGNORECASE,
)
_NPM_CMD_SHIM_RE = re.compile(
    r'(?P<prog>"%_prog%"|"(?:%dp0%|%~dp0)[\\/]?node\.exe"|"node(?:\.exe)?"|\bnode(?:\.exe)?)\s+'
    r"(?P<flags>(?:--?[A-Za-z0-9_./:=-]+\s+)*)"
    r'"(?:%dp0%|%~dp0)[\\/]?(?P<target>[^"]+)"\s+%\*',
    re.IGNORECASE,
)

# Fire-and-forget methods: everything else (including methods these models don't know yet)
# gets a cancel response when nobody answers it, so pi never waits for it.
_FIRE_AND_FORGET_METHODS = frozenset({
    "notify",
    "setStatus",
    "setWidget",
    "setTitle",
    "set_editor_text",
})

# The UI handler calls that the current code belongs to. Tasks started by a handler inherit it.
_ui_calls: ContextVar[tuple[object, ...]] = ContextVar("_ui_calls", default=())


class RpcClient:
    """Async RPC client for pi's coding agent.

    Usage::

        async with RpcClient(RpcClientOptions(cwd="/my/project")) as client:
            client.on_event(lambda e: print(e.type))
            events = await client.prompt_and_wait("Hello!")
            for event in events:
                match event:
                    case AgentEndEvent(messages=msgs):
                        print(f"Got {len(msgs)} messages")
    """

    def __init__(self, options: RpcClientOptions | None = None) -> None:
        self._options = options or RpcClientOptions()
        self._lifecycle_lock = asyncio.Lock()
        self._channel: StdioChannel | None = None
        self._event_listeners: list[EventListener] = []
        self._ui_handlers: list[ExtensionUIHandler] = []
        self._ui_tasks: dict[asyncio.Task[None], object] = {}  # with their entry in _ui_calls
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        # Waiters for `agent_settled` (wait_for_idle, collect_events, prompt_and_wait):
        # failed like pending requests when pi exits, a cut-short run never settles.
        self._settle_waiters: set[asyncio.Future[None]] = set()
        self._exit_error: str | None = None  # why pi is gone (unexpected exit)
        self._request_id = 0
        self._stderr = ""
        self._reader_task: asyncio.Task[None] | None = None

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def start(self) -> None:
        """Start the RPC agent process after any previous stop has finished."""
        async with self._lifecycle_lock:
            await self._start()

    async def _start(self) -> None:
        if self._channel is not None:
            raise RuntimeError("Client already started")

        cmd_args = [
            *_resolve_cli_command(self._options.cli_path, self._options.env),
            "--mode",
            "rpc",
        ]
        if self._options.provider:
            cmd_args.extend(["--provider", self._options.provider])
        if self._options.model:
            cmd_args.extend(["--model", self._options.model])
        cmd_args.extend(self._options.args)

        self._stderr = ""
        self._exit_error = None
        self._channel = StdioChannel.spawn(
            cmd_args,
            cwd=self._options.cwd,
            env=self._options.env,
            framing=Framing.NDJSON,
            max_frame_bytes=_MAX_RECORD_BYTES,
            skip_non_json=True,
            on_skipped=self._on_skipped,
        )
        try:
            # Start background task for reading JSONL frames from stdout
            self._reader_task = asyncio.create_task(self._read_stdout())
            # Brief wait to detect immediate exit
            await asyncio.sleep(0.1)
        except BaseException:
            await self._stop()
            raise
        if self._channel.returncode is not None:
            returncode = self._channel.returncode
            await self._stop()
            msg = f"Agent process exited immediately with code {returncode}. Stderr: {self.stderr}"
            raise RuntimeError(msg)

    async def stop(self) -> None:
        """Stop the RPC agent process and wait for cleanup."""
        # _stop waits for cancelled UI handlers, which may call stop() in a finally block,
        # themselves or in a task they wait for.
        own_calls = _ui_calls.get()
        if self._channel is None and any(
            call in own_calls and not task.done() for task, call in self._ui_tasks.items()
        ):
            return
        async with self._lifecycle_lock:
            await self._stop()

    async def _stop(self) -> None:
        channel = self._channel
        if channel is None:
            return
        self._channel = None
        self._exit_error = None

        reader_task = self._reader_task
        self._reader_task = None

        try:
            await channel.close(graceful_timeout=1.0, terminate_timeout=1.0)
        finally:
            self._stderr = "\n".join(channel.stderr_tail)
            if reader_task is not None:
                if not reader_task.done():
                    reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader_task

            # Extension UI handlers still running (a handler may call stop() itself,
            # or wait for a task that does)
            own_calls = _ui_calls.get()
            ui_tasks = [task for task, call in self._ui_tasks.items() if call not in own_calls]
            for task in ui_tasks:
                task.cancel()
            await asyncio.gather(*ui_tasks, return_exceptions=True)

            # Reject all pending requests and waiters
            self._fail_waiters("Client stopped")

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # =========================================================================
    # Event subscription
    # =========================================================================

    def on_event(self, listener: EventListener) -> Callable[[], None]:
        """Subscribe to typed agent events. Returns an unsubscribe callable."""
        self._event_listeners.append(listener)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._event_listeners.remove(listener)

        return unsubscribe

    def on_extension_ui_request(self, handler: ExtensionUIHandler) -> Callable[[], None]:
        """Handle the requests of pi extensions' `ctx.ui`. Returns an unsubscribe callable.

        Every handler gets every request, dialogs (`request.is_dialog`: select, confirm,
        input, editor) and fire-and-forget ones (notify, setStatus, setWidget, setTitle,
        set_editor_text). Answer a dialog with `respond_extension_ui()`; the first answer
        wins. A handler may be sync or async (async ones run as tasks, so they can await
        the user or call other client methods). `stop()` cancels the handlers still running
        and waits for them, so don't call `start()` while cleaning up after that.

        Without a handler, the client answers every dialog at once with a cancellation
        (the extension gets `undefined`, or `false` for confirm) and logs it at info level,
        so pi never waits. A handler that raises is logged, and its dialog is cancelled.
        A dialog nobody answers waits until its own `timeout`, if it has one, else forever.
        """
        self._ui_handlers.append(handler)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._ui_handlers.remove(handler)

        return unsubscribe

    @overload
    async def respond_extension_ui(self, request_id: str, *, value: str) -> None: ...

    @overload
    async def respond_extension_ui(self, request_id: str, *, confirmed: bool) -> None: ...

    @overload
    async def respond_extension_ui(self, request_id: str, *, cancelled: Literal[True]) -> None: ...

    async def respond_extension_ui(
        self,
        request_id: str,
        *,
        value: str | None = None,
        confirmed: bool | None = None,
        cancelled: Literal[True] | None = None,
    ) -> None:
        """Answer an extension UI dialog: pass exactly one of the keyword arguments.

        - `value`: the chosen option (select) or the text (input, editor)
        - `confirmed`: the answer to a confirm dialog
        - `cancelled=True`: dismiss any dialog

        pi sends no reply; it ignores answers to requests that are already resolved
        (answered, timed out) or unknown.
        """
        given = [arg for arg in (value, confirmed, cancelled or None) if arg is not None]
        if len(given) != 1:
            msg = "Pass exactly one of value, confirmed or cancelled"
            raise ValueError(msg)
        response: ExtensionUIResponseValue | ExtensionUIResponseConfirm | ExtensionUIResponseCancel
        if value is not None:
            response = ExtensionUIResponseValue(id=request_id, value=value)
        elif confirmed is not None:
            response = ExtensionUIResponseConfirm(id=request_id, confirmed=confirmed)
        else:
            response = ExtensionUIResponseCancel(id=request_id)
        await self._write(response.model_dump(by_alias=True))

    @property
    def stderr(self) -> str:
        """Collected stderr output (useful for debugging)."""
        if self._channel is not None:
            return "\n".join(self._channel.stderr_tail)
        return self._stderr

    # =========================================================================
    # Command methods
    # =========================================================================

    async def prompt(
        self,
        message: str,
        images: list[ImageContent] | None = None,
        streaming_behavior: Literal["steer", "followUp"] | None = None,
    ) -> PromptDisposition:
        """Send a prompt. Use on_event() or wait_for_idle() for results.

        Returns the prompt's disposition. If it is "handled", no run started for this
        prompt, so don't wait for `agent_settled`. `streaming_behavior` is required
        while the agent is streaming.

        Waits for pi's response without `response_timeout`: pi answers a prompt for an
        extension command only when the command is done (which can include its own
        model calls and dialogs). Wrap the call in `asyncio.timeout()` to bound it.
        """
        payload = self._prompt_payload(message, images)
        if streaming_behavior:
            payload["streamingBehavior"] = streaming_behavior
        resp = await self._send(payload, timeout=None)
        return PromptData.model_validate(self._get_data(resp)).disposition

    @staticmethod
    def _prompt_payload(message: str, images: list[ImageContent] | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": "prompt", "message": message}
        if images:
            payload["images"] = [img.model_dump(by_alias=True) for img in images]
        return payload

    async def steer(
        self, message: str, images: list[ImageContent] | None = None
    ) -> QueuedInputDisposition:
        """Queue a steering message to interrupt the agent mid-run."""
        payload: dict[str, Any] = {"type": "steer", "message": message}
        if images:
            payload["images"] = [img.model_dump(by_alias=True) for img in images]
        resp = await self._send(payload, timeout=None)
        return QueuedInputData.model_validate(self._get_data(resp)).disposition

    async def follow_up(
        self, message: str, images: list[ImageContent] | None = None
    ) -> QueuedInputDisposition:
        """Queue a follow-up message processed after the agent finishes."""
        payload: dict[str, Any] = {"type": "follow_up", "message": message}
        if images:
            payload["images"] = [img.model_dump(by_alias=True) for img in images]
        resp = await self._send(payload, timeout=None)
        return QueuedInputData.model_validate(self._get_data(resp)).disposition

    async def abort(self) -> None:
        """Abort current operation."""
        await self._send({"type": "abort"})

    async def clear_queue(self) -> ClearQueueData:
        """Clear queued steering and follow-up messages, returning their texts."""
        resp = await self._send({"type": "clear_queue"})
        return ClearQueueData.model_validate(self._get_data(resp))

    async def new_session(self, parent_session: str | None = None) -> bool:
        """Start a new session. Returns True if cancelled by extension."""
        payload: dict[str, Any] = {"type": "new_session"}
        if parent_session:
            payload["parentSession"] = parent_session
        resp = await self._send(payload, timeout=None)
        return bool(self._get_data(resp).get("cancelled", False))

    async def get_state(self) -> RpcSessionState:
        """Get current session state."""
        resp = await self._send({"type": "get_state"})
        return RpcSessionState.model_validate(self._get_data(resp))

    async def set_model(self, provider: str, model_id: str) -> Model:
        """Set model by provider and ID."""
        resp = await self._send({"type": "set_model", "provider": provider, "modelId": model_id})
        return Model.model_validate(self._get_data(resp))

    async def cycle_model(self) -> CycleModelData | None:
        """Cycle to next model. Returns None if only one model available."""
        resp = await self._send({"type": "cycle_model"})
        data = self._get_data(resp)
        return CycleModelData.model_validate(data) if data else None

    async def get_available_models(self) -> list[Model]:
        """Get list of available models."""
        resp = await self._send({"type": "get_available_models"})
        data = self._get_data(resp)
        return [Model.model_validate(m) for m in data.get("models", [])]

    async def set_thinking_level(self, level: ThinkingLevel) -> None:
        """Set thinking level."""
        await self._send({"type": "set_thinking_level", "level": level})

    async def cycle_thinking_level(self) -> CycleThinkingLevelData | None:
        """Cycle thinking level. Returns None if model doesn't support thinking."""
        resp = await self._send({"type": "cycle_thinking_level"})
        data = self._get_data(resp)
        return CycleThinkingLevelData.model_validate(data) if data else None

    async def get_available_thinking_levels(self) -> list[ThinkingLevel]:
        """Get the thinking levels the current model supports."""
        resp = await self._send({"type": "get_available_thinking_levels"})
        return AvailableThinkingLevelsData.model_validate(self._get_data(resp)).levels

    async def set_steering_mode(self, mode: SteeringMode) -> None:
        """Set steering message mode."""
        await self._send({"type": "set_steering_mode", "mode": mode})

    async def set_follow_up_mode(self, mode: SteeringMode) -> None:
        """Set follow-up message mode."""
        await self._send({"type": "set_follow_up_mode", "mode": mode})

    async def compact(self, custom_instructions: str | None = None) -> CompactionResult:
        """Compact session context."""
        payload: dict[str, Any] = {"type": "compact"}
        if custom_instructions:
            payload["customInstructions"] = custom_instructions
        resp = await self._send(payload, timeout=None)
        return CompactionResult.model_validate(self._get_data(resp))

    async def set_auto_compaction(self, enabled: bool) -> None:
        """Set auto-compaction enabled/disabled."""
        await self._send({"type": "set_auto_compaction", "enabled": enabled})

    async def set_auto_retry(self, enabled: bool) -> None:
        """Set auto-retry enabled/disabled."""
        await self._send({"type": "set_auto_retry", "enabled": enabled})

    async def abort_retry(self) -> None:
        """Abort in-progress retry."""
        await self._send({"type": "abort_retry"})

    async def bash(self, command: str, *, exclude_from_context: bool = False) -> BashResult:
        """Execute a bash command.

        Output chunks also stream as `bash_execution_update` events (the response
        can hold truncated output). `exclude_from_context` keeps the run out of the
        model context (like the `!!` prefix).
        """
        payload: dict[str, Any] = {"type": "bash", "command": command}
        if exclude_from_context:
            payload["excludeFromContext"] = True
        resp = await self._send(payload, timeout=None)
        return BashResult.model_validate(self._get_data(resp))

    async def abort_bash(self) -> None:
        """Abort running bash command."""
        await self._send({"type": "abort_bash"})

    async def get_session_stats(self) -> SessionStats:
        """Get session statistics."""
        resp = await self._send({"type": "get_session_stats"})
        return SessionStats.model_validate(self._get_data(resp))

    async def export_html(self, output_path: str | None = None) -> str:
        """Export session to HTML. Returns the output file path."""
        payload: dict[str, Any] = {"type": "export_html"}
        if output_path:
            payload["outputPath"] = output_path
        resp = await self._send(payload)
        return ExportHtmlData.model_validate(self._get_data(resp)).path

    async def switch_session(self, session_path: str) -> bool:
        """Switch to a different session file. Returns True if cancelled."""
        resp = await self._send(
            {"type": "switch_session", "sessionPath": session_path}, timeout=None
        )
        return SwitchSessionData.model_validate(self._get_data(resp)).cancelled

    async def fork(self, entry_id: str) -> ForkData:
        """Fork from a specific message."""
        resp = await self._send({"type": "fork", "entryId": entry_id}, timeout=None)
        return ForkData.model_validate(self._get_data(resp))

    async def clone(self) -> bool:
        """Clone the current session. Returns True if cancelled by an extension."""
        resp = await self._send({"type": "clone"}, timeout=None)
        return CloneData.model_validate(self._get_data(resp)).cancelled

    async def get_entries(self, since: str | None = None) -> EntriesData:
        """Get session entries, only those after entry `since` if given."""
        payload: dict[str, Any] = {"type": "get_entries"}
        if since:
            payload["since"] = since
        resp = await self._send(payload)
        return EntriesData.model_validate(self._get_data(resp))

    async def get_tree(self) -> TreeData:
        """Get the session tree and the current leaf."""
        resp = await self._send({"type": "get_tree"})
        return _validate_tree_data(self._get_data(resp))

    async def get_fork_messages(self) -> list[ForkMessageEntry]:
        """Get messages available for forking."""
        resp = await self._send({"type": "get_fork_messages"})
        data = self._get_data(resp)
        return [ForkMessageEntry.model_validate(m) for m in data.get("messages", [])]

    async def get_last_assistant_text(self) -> str | None:
        """Get text of last assistant message."""
        resp = await self._send({"type": "get_last_assistant_text"})
        return LastAssistantTextData.model_validate(self._get_data(resp)).text

    async def set_session_name(self, name: str) -> None:
        """Set the session display name."""
        await self._send({"type": "set_session_name", "name": name})

    async def get_messages(self) -> list[AgentMessage]:
        """Get all messages in the session, validated into typed models."""
        resp = await self._send({"type": "get_messages"})
        data = self._get_data(resp)
        return [AgentMessageAdapter.validate_python(m) for m in data.get("messages", [])]

    async def get_commands(self) -> list[RpcSlashCommand]:
        """Get available commands."""
        resp = await self._send({"type": "get_commands"})
        data = self._get_data(resp)
        return [RpcSlashCommand.model_validate(c) for c in data.get("commands", [])]

    # =========================================================================
    # Helpers
    # =========================================================================

    async def wait_for_idle(self, timeout: float = 60.0) -> None:
        """Wait for the agent to settle (`agent_settled` event).

        `agent_end` only ends one low-level run: retries, compaction recovery and
        queued messages can follow. Call this only while a run is active.
        Raises `RuntimeError` before `start()` or after `stop()`, and `RpcError` at
        once if pi exits unexpectedly.
        """
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def _listener(event: AgentSessionEvent) -> None:
            if event.type == "agent_settled" and not fut.done():
                fut.set_result(None)

        self._add_settle_waiter(fut)
        unsub = self.on_event(_listener)
        try:
            await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            raise TimeoutError(
                f"Timeout waiting for agent to become idle. Stderr: {self.stderr}"
            ) from None
        finally:
            unsub()
            self._settle_waiters.discard(fut)

    async def collect_events(self, timeout: float = 60.0) -> list[AgentSessionEvent]:
        """Collect validated events until the agent settles (`agent_settled`).

        Raises `RuntimeError` before `start()` or after `stop()`, and `RpcError` at
        once if pi exits unexpectedly.
        """
        return await self._collect_until_settled(timeout, None)

    async def _collect_until_settled(
        self,
        timeout: float,
        done: asyncio.Future[None] | None,
        is_end: Callable[[list[AgentSessionEvent]], bool] | None = None,
    ) -> list[AgentSessionEvent]:
        """Collect events until an `agent_settled`, or one for which `is_end(events)` is true."""
        events: list[AgentSessionEvent] = []
        fut = done or asyncio.get_running_loop().create_future()

        def _listener(event: AgentSessionEvent) -> None:
            events.append(event)
            if event.type != "agent_settled" or fut.done():
                return
            if is_end is None or is_end(events):
                fut.set_result(None)

        self._add_settle_waiter(fut)
        unsub = self.on_event(_listener)
        try:
            await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except TimeoutError:
            raise TimeoutError(f"Timeout collecting events. Stderr: {self.stderr}") from None
        finally:
            unsub()
            self._settle_waiters.discard(fut)
        return events

    def _add_settle_waiter(self, fut: asyncio.Future[None]) -> None:
        if self._channel is None:
            raise RuntimeError("Client not started")
        if self._exit_error is not None:
            raise RpcError(self._exit_error)
        self._settle_waiters.add(fut)

    def _fail_waiters(self, msg: str) -> None:
        """Fail pending requests and `agent_settled` waiters: pi won't answer them."""
        for fut in [*self._pending.values(), *self._settle_waiters]:
            if not fut.done():
                fut.set_exception(RpcError(msg))
        self._pending.clear()
        self._settle_waiters.clear()

    async def prompt_and_wait(
        self,
        message: str,
        images: list[ImageContent] | None = None,
        timeout: float = 60.0,
    ) -> list[AgentSessionEvent]:
        """Send a prompt and wait for completion, returning all validated events.

        Returns right away (with the events seen so far) when the prompt was
        "handled" without starting a run. `timeout` bounds the whole call, the wait
        for the prompt's response included.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        done: asyncio.Future[None] = loop.create_future()
        payload = self._prompt_payload(message, images)
        previous_run = 0  # number of events that belong to it

        def is_end(events: list[AgentSessionEvent]) -> bool:
            # pi can still be settling an earlier run when it reports that it doesn't stream
            # anymore. It holds the prompt back then, and answers it after that `agent_settled`.
            nonlocal previous_run
            is_answered = "id" in payload and payload["id"] not in self._pending
            if not is_answered:
                previous_run = len(events)
            return is_answered

        collect_task = asyncio.create_task(self._collect_until_settled(timeout, done, is_end))
        try:
            await asyncio.sleep(0)  # subscribe before sending
            async with asyncio.timeout_at(deadline):
                resp = await self._send(payload, timeout=None)
            disposition = PromptData.model_validate(self._get_data(resp)).disposition
        except BaseException as exc:
            if not collect_task.done():
                collect_task.cancel()
            await asyncio.gather(collect_task, return_exceptions=True)
            if done.done() and not done.cancelled():
                done.exception()
            if isinstance(exc, TimeoutError):
                raise TimeoutError(
                    f"Timeout waiting for response to prompt. Stderr: {self.stderr}"
                ) from None
            raise
        if disposition == "handled":  # a run before the response was the extension command's own
            previous_run = 0
            if not done.done():
                done.set_result(None)
        return (await collect_task)[previous_run:]

    # =========================================================================
    # Internal
    # =========================================================================

    @staticmethod
    def _on_skipped(reason: str, preview: bytes) -> None:
        if reason == "oversized":  # a dropped record can leave a command or waiter hanging
            logger.warning(
                "Dropped a pi record larger than %d bytes: %s",
                _MAX_RECORD_BYTES,
                preview.decode(errors="replace")[:200],
            )
            return
        logger.debug(
            "Ignoring non-JSON line (%s): %s",
            reason,
            preview.decode(errors="replace")[:200],
        )

    async def _read_stdout(self) -> None:
        """Background task: read JSONL frames from stdout and dispatch."""
        channel = self._channel
        if channel is None:
            return
        async for frame in channel:
            try:
                self._handle_frame(frame)
            except Exception:  # one bad record must not stop the reader
                logger.exception("Failed to handle a pi record: %s", frame[:200])
        # Unexpected EOF (not triggered by stop()): fail pending requests and waiters
        # promptly, and later commands and waits at once.
        if self._channel is channel:
            self._exit_error = (
                f"Agent process exited unexpectedly (code={channel.returncode}). "
                f"Stderr: {self.stderr}"
            )
            self._fail_waiters(self._exit_error)

    def _handle_frame(self, frame: bytes | str) -> None:
        raw = frame.encode() if isinstance(frame, str) else frame
        if not raw:
            return

        # Fast-path pending responses without allocating an intermediate dict for every event.
        if self._pending and b'"response"' in raw:
            try:
                data = _load_json_object(raw)
            except json.JSONDecodeError as exc:
                self._fail_unparsable_response(raw, exc)
                return
            if data is None:
                logger.debug("Ignoring a line that is no JSON object: %s", raw[:200])
                return
            if data.get("type") == "response" and (req_id := data.get("id")) in self._pending:
                fut = self._pending.pop(req_id)
                if not fut.done():
                    fut.set_result(data)
                return

        # Otherwise it's an event — single-pass JSON decode + Pydantic validation on raw bytes.
        try:
            event = AgentSessionEventAdapter.validate_json(raw)
        except ValidationError as e:
            recovered = self._handle_non_event(raw, e)
            if recovered is None:
                return
            event = recovered

        for listener in list(self._event_listeners):  # listeners may unsubscribe
            try:
                listener(event)
            except Exception:
                logger.exception("Event listener error")

    def _fail_unparsable_response(self, raw: bytes, exc: Exception) -> None:
        """Fail the pending request if an unparsable line appears to be its response."""
        match = _PENDING_ID_RE.search(raw)
        req_id = match.group(1).decode("utf-8", errors="replace") if match else None
        if req_id is not None and req_id in self._pending:
            msg = f"Failed to parse response for {req_id}: {exc}"
            logger.warning("%s (preview: %s)", msg, raw[:200].decode("utf-8", errors="replace"))
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_exception(RpcError(msg))
            return
        logger.debug("Ignoring a line that is no JSON object: %s", raw[:200])

    def _handle_non_event(self, raw: bytes, error: ValidationError) -> AgentSessionEvent | None:
        """Recover a valid event via fallback JSON, dispatch UI requests, or log dropped records."""
        is_json_invalid = bool(error.errors() and error.errors()[0]["type"] == "json_invalid")
        try:
            record = _load_json_object(raw)
        except json.JSONDecodeError:
            logger.debug("Ignoring non-JSON line: %s", raw[:200])
            return None
        if record is None:
            logger.debug("Ignoring a line that is no JSON object: %s", raw[:200])
            return None
        if is_json_invalid:
            # Fast JSON parser rejected valid-for-stdlib JSON (e.g. lone surrogates, deep tree).
            try:
                return AgentSessionEventAdapter.validate_python(record)
            except ValidationError as fallback_error:
                error = fallback_error
        if (event_type := record.get("type")) == "response":
            # Nobody waits for it: its request timed out, or pi could not parse a command
            if record.get("success") is False:
                logger.warning(
                    "pi rejected command %s: %s", record.get("command"), record.get("error")
                )
            else:
                logger.debug("Ignoring a late response to %s", record.get("command"))
            return None
        if event_type == "extension_ui_request":
            self._handle_ui_request(record)
            return None
        # A newer pi than these models know: say so, a dropped event can hang a waiter
        logger.warning(
            "Dropped a pi event these models don't accept: %s (%s)",
            event_type,
            _summarize(error),
        )
        return None

    def _handle_ui_request(self, record: dict[str, Any]) -> None:
        """Pass an extension UI request to the handlers, or cancel a dialog nobody takes."""
        try:
            request = ExtensionUIRequest.model_validate(record)
        except ValidationError as e:
            method, request_id = record.get("method"), record.get("id")
            logger.warning(
                "Got an extension UI request these models don't accept: %s (%s)",
                method,
                _summarize(e),
            )
            if isinstance(request_id, str) and method not in _FIRE_AND_FORGET_METHODS:
                self._spawn_ui_task(self._cancel_ui_request(request_id))
            return

        if not self._ui_handlers:
            if request.is_dialog:
                logger.info(
                    "No extension UI handler: cancelled the %s dialog %r",
                    request.method,
                    request.title,
                )
                self._spawn_ui_task(self._cancel_ui_request(request.id))
            else:
                logger.debug("No extension UI handler: ignored %s", request.method)
            return

        for handler in list(self._ui_handlers):  # handlers may unsubscribe
            call = object()
            context = copy_context()
            context.run(_ui_calls.set, (*_ui_calls.get(), call))
            try:
                result = context.run(handler, request)
            except Exception:
                logger.exception("Extension UI handler error (%s)", request.method)
                if request.is_dialog:
                    self._spawn_ui_task(self._cancel_ui_request(request.id))
                continue
            if inspect.isawaitable(result):
                self._spawn_ui_task(self._run_ui_handler(result, request), call, context)

    async def _run_ui_handler(self, result: Awaitable[None], request: ExtensionUIRequest) -> None:
        try:
            await result
        except Exception:
            logger.exception("Extension UI handler error (%s)", request.method)
            if request.is_dialog:
                await self._cancel_ui_request(request.id)

    async def _cancel_ui_request(self, request_id: str) -> None:
        try:
            await self.respond_extension_ui(request_id, cancelled=True)
        except (RpcError, RuntimeError) as e:  # pi exited, or the client stopped
            logger.debug("Could not cancel extension UI request %s: %s", request_id, e)

    def _spawn_ui_task(
        self,
        coro: Coroutine[Any, Any, None],
        call: object | None = None,
        context: Context | None = None,
    ) -> None:
        task = asyncio.create_task(coro, context=context)
        self._ui_tasks[task] = call or object()
        task.add_done_callback(lambda done: self._ui_tasks.pop(done, None))

    async def _send(
        self, command: dict[str, Any], *, timeout: float | Literal["default"] | None = "default"
    ) -> dict[str, Any]:
        """Send a command and wait for its response (`timeout=None`: as long as it takes)."""
        if self._channel is None:
            msg = "Client not started"
            raise RuntimeError(msg)
        if self._exit_error is not None:
            raise RpcError(self._exit_error)

        self._request_id += 1
        req_id = f"req_{self._request_id}"
        command["id"] = req_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        wait = self._options.response_timeout if timeout == "default" else timeout
        # A record that couldn't be flushed stays queued: pi still runs the command, so a flush
        # timeout of its own would make a retry run it twice.
        write = asyncio.create_task(self._write(command, flush_timeout=_NO_FLUSH_TIMEOUT))
        for waiter in (write, fut):  # if pi exits both fail, and one of the errors is enough
            waiter.add_done_callback(lambda f: f.cancelled() or f.exception())
        try:
            async with asyncio.timeout(wait):
                # Not one after the other: a process that pi started can keep the pipe open
                # when pi has exited, and then the write never ends.
                await asyncio.wait((write, fut), return_when=asyncio.FIRST_COMPLETED)
                if not fut.done():
                    await write
                return await fut
        except TimeoutError:
            raise TimeoutError(
                f"Timeout waiting for response to {command.get('type')}. Stderr: {self.stderr}"
            ) from None
        finally:
            self._pending.pop(req_id, None)
            write.cancel()

    async def _write(self, record: dict[str, Any], *, flush_timeout: float = 5.0) -> None:
        """Write one record to pi's stdin. The flush reports a write that failed."""
        channel = self._channel
        if channel is None:
            msg = "Client not started"
            raise RuntimeError(msg)
        payload = json.dumps(record, separators=(",", ":")).encode("utf-8")
        try:
            await channel.send(payload, flush=True, timeout=flush_timeout)
        except ChannelClosedError as exc:
            raise RpcError(f"Channel closed while sending {record.get('type')}: {exc}") from exc
        except TimeoutError as exc:
            # pi reads nothing for `flush_timeout`. Up to stdiorpc 0.2.0 a ChannelClosedError, too.
            raise RpcError(f"Timeout while sending {record.get('type')}: {exc}") from exc

    @staticmethod
    def _get_data(response: dict[str, Any]) -> Any:
        """Extract data from a successful response, or raise on error."""
        if not response.get("success"):
            raise RpcError(response.get("error", "Unknown RPC error"))
        return response.get("data") or {}


def _env_path(env: dict[str, str] | None) -> str | None:
    """Return the `PATH` override from `env` (case-insensitively), or `None`."""
    if env is not None:
        for key, value in env.items():
            if key.upper() == "PATH":
                return value
    return None


def _resolve_npm_cmd_shim(shim_path: Path, *, search_path: str | None = None) -> list[str] | None:
    """Resolve an npm/pnpm/yarn `.cmd` shim to `[node, *flags, script]` to avoid `cmd.exe`."""
    try:
        text = shim_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = _NPM_CMD_SHIM_RE.search(text)
    if match is None:
        return None
    if match.group("prog").lower() == '"%_prog%"' and _NPM_PROG_NODE_RE.search(text) is None:
        return None
    rel_parts = [part for part in re.split(r"[\\/]+", match.group("target")) if part]
    script_path = Path(os.path.normpath(shim_path.parent.joinpath(*rel_parts)))
    if not script_path.is_file():
        return None
    bundled_node = shim_path.parent / "node.exe"
    node = (
        str(bundled_node)
        if bundled_node.is_file()
        else (shutil.which("node", path=search_path) or "node")
    )
    flags = match.group("flags").split()
    return [node, *flags, str(script_path)]


def _resolve_cli_command(
    cli_path: str | Sequence[str],
    env: dict[str, str] | None = None,
    *,
    is_windows: bool | None = None,
) -> list[str]:
    """Normalize `cli_path` into a command prefix, unwrapping Windows npm `.cmd` shims."""
    if isinstance(cli_path, str):
        if not cli_path:
            msg = "cli_path must not be empty"
            raise ValueError(msg)
        cmd = [cli_path]
    else:
        cmd = list(cli_path)
        if not cmd or not cmd[0]:
            msg = "cli_path must not be empty"
            raise ValueError(msg)

    if is_windows is None:
        is_windows = sys.platform == "win32"
    if not is_windows:
        return cmd

    program = cmd[0]
    search_path = _env_path(env)
    if program.lower().endswith(".cmd") and Path(program).is_file():
        resolved: str | None = program
    else:
        resolved = shutil.which(program, path=search_path)

    if resolved is not None and resolved.lower().endswith(".cmd"):
        unwrapped = _resolve_npm_cmd_shim(Path(resolved), search_path=search_path)
        if unwrapped is not None:
            return [*unwrapped, *cmd[1:]]
        return [resolved, *cmd[1:]]

    return cmd


def _replace_lone_surrogates(root: dict[str, Any]) -> dict[str, Any]:
    """Replace lone UTF-16 surrogates with U+FFFD throughout a decoded JSON object."""
    stack: list[Any] = [root]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            renames: list[tuple[str, str]] = []
            for key, val in current.items():
                if isinstance(key, str) and not key.isascii():
                    cleaned_key = _LONE_SURROGATE_RE.sub("\ufffd", key)
                    if cleaned_key != key:
                        renames.append((key, cleaned_key))
                if isinstance(val, str):
                    if not val.isascii():
                        cleaned = _LONE_SURROGATE_RE.sub("\ufffd", val)
                        if cleaned != val:
                            current[key] = cleaned
                elif isinstance(val, (dict, list)):
                    stack.append(val)
            for old_key, new_key in renames:
                current[new_key] = current.pop(old_key)
        elif isinstance(current, list):
            for idx, item in enumerate(current):
                if isinstance(item, str):
                    if not item.isascii():
                        cleaned = _LONE_SURROGATE_RE.sub("\ufffd", item)
                        if cleaned != item:
                            current[idx] = cleaned
                elif isinstance(item, (dict, list)):
                    stack.append(item)
    return root


def _load_json_object(raw: bytes) -> dict[str, Any] | None:
    """Parse a JSON object, falling back to stdlib ``json.loads`` for deep/surrogate payloads.

    Returns ``None`` if ``raw`` is valid JSON but not an object (array, scalar, null).
    Raises ``json.JSONDecodeError`` if ``raw`` is not valid JSON.
    """
    try:
        return anyenv.load_json(raw, return_type=dict)
    except TypeError:
        return None
    except anyenv.JsonLoadError:
        loaded = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(loaded, dict):
            return None
        if b"\\u" in raw:
            _replace_lone_surrogates(loaded)
        return loaded


def _validate_tree_data(data: Any) -> TreeData:
    """Validate ``get_tree`` response data iteratively to avoid Pydantic's recursion limit."""
    if not isinstance(data, dict) or not isinstance(raw_tree := data.get("tree"), list):
        return TreeData.model_validate(data)
    tree_data = TreeData.model_validate({**data, "tree": []})
    stack: list[tuple[list[SessionTreeNode], list[Any]]] = [(tree_data.tree, raw_tree)]
    while stack:
        target, raw_nodes = stack.pop()
        for raw_node in raw_nodes:
            if not isinstance(raw_node, dict) or not isinstance(
                raw_children := raw_node.get("children"), list
            ):
                SessionTreeNode.model_validate(raw_node)
                continue
            node = SessionTreeNode.model_validate({**raw_node, "children": []})
            target.append(node)
            if raw_children:
                stack.append((node.children, raw_children))
    return tree_data


def _summarize(error: ValidationError) -> str:
    """The first validation problems, for a log line."""
    return "; ".join(
        f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in error.errors()[:3]
    )


if __name__ == "__main__":

    async def main() -> None:
        opts = RpcClientOptions(cwd="/tmp")
        async with RpcClient(opts) as client:
            print("Client started successfully")

            # Get session state
            state = await client.get_state()
            print(f"Session state: {state}")

            # Send a simple prompt and collect events
            print("Sending prompt...")
            events = await client.prompt_and_wait("Say hello in one sentence.", timeout=30.0)
            for ev in events:
                print(f"  Event: {ev.type}")

            # Get last assistant text
            text = await client.get_last_assistant_text()
            print(f"Assistant said: {text}")

    asyncio.run(main())
