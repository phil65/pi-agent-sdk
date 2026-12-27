"""CLI command prefix and Windows npm `.cmd` shim resolution tests."""

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from pi_agent_sdk.client import (
    RpcClient,
    RpcClientOptions,
    _resolve_cli_command,
    _resolve_npm_cmd_shim,
)


MODERN_NPM_SHIM = """\
@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\\node.exe" (
  SET "_prog=%dp0%\\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%" {flags} "%dp0%\\{target}" %*
"""

LEGACY_NPM_SHIM = """\
@IF EXIST "%~dp0\\node.exe" (
  "%~dp0\\node.exe"  "%~dp0\\{target}" %*
) ELSE (
  @SETLOCAL
  @SET PATHEXT=%PATHEXT:;.JS;=;%
  node  "%~dp0\\{target}" %*
)
"""

FAKE_NODE_PI = """\
const readline = require("node:readline");
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  const cmd = JSON.parse(line);
  const reply = {
    id: cmd.id,
    type: "response",
    command: cmd.type,
    success: true,
    data: { text: JSON.stringify(process.argv.slice(2)) },
  };
  process.stdout.write(JSON.stringify(reply) + "\\n");
});
"""

FAKE_PYTHON_PI = """\
import json, sys

for line in sys.stdin:
    cmd = json.loads(line)
    reply = {
        "id": cmd["id"],
        "type": "response",
        "command": cmd["type"],
        "success": True,
        "data": {"text": json.dumps(sys.argv[1:])},
    }
    sys.stdout.write(json.dumps(reply) + "\\n")
    sys.stdout.flush()
"""


def _write_fake_npm_install(
    tmp_path: Path,
    *,
    template: str = MODERN_NPM_SHIM,
    flags: str = "",
    shim_name: str = "pi.cmd",
) -> tuple[Path, Path]:
    rel_target = Path("node_modules") / "@earendil-works" / "pi-coding-agent" / "dist" / "cli.js"
    cli_js = tmp_path / rel_target
    cli_js.parent.mkdir(parents=True, exist_ok=True)
    cli_js.write_text(FAKE_NODE_PI, encoding="utf-8")
    shim = tmp_path / shim_name
    win_target = str(rel_target).replace("/", "\\")
    shim.write_text(template.format(flags=flags, target=win_target), encoding="utf-8")
    return shim, cli_js


@pytest.mark.parametrize("bad_cli_path", ["", [], [""]])
def test_empty_cli_path_raises(bad_cli_path):
    with pytest.raises(ValueError, match="cli_path must not be empty"):
        _resolve_cli_command(bad_cli_path)


async def test_cli_path_sequence_places_mode_rpc_after_prefix(tmp_path: Path):
    """Sequence `cli_path` (e.g. interpreter + script) works across platforms including Windows."""
    script = tmp_path / "fake_pi.py"
    script.write_text(FAKE_PYTHON_PI, encoding="utf-8")
    options = RpcClientOptions(
        cli_path=(sys.executable, str(script)),
        provider="anthropic",
        model="claude",
        args=["--no-session"],
    )
    async with RpcClient(options) as client:
        argv = json.loads(await client.get_last_assistant_text() or "[]")
    assert argv == ["--mode", "rpc", "--provider", "anthropic", "--model", "claude", "--no-session"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
async def test_cli_path_sequence_runs_node_and_cli_js(tmp_path: Path):
    """`cli_path=["node", "cli.js"]` passes `--mode rpc` to `cli.js`, not to `node`."""
    cli_js = tmp_path / "cli.js"
    cli_js.write_text(FAKE_NODE_PI, encoding="utf-8")
    options = RpcClientOptions(cli_path=["node", str(cli_js)], args=["--no-session"])
    async with RpcClient(options) as client:
        argv = json.loads(await client.get_last_assistant_text() or "[]")
    assert argv == ["--mode", "rpc", "--no-session"]


@pytest.mark.parametrize(
    ("template", "flags", "expected_flags"),
    [
        (MODERN_NPM_SHIM, "", []),
        (
            MODERN_NPM_SHIM,
            "--no-warnings --max-old-space-size=4096",
            ["--no-warnings", "--max-old-space-size=4096"],
        ),
        (LEGACY_NPM_SHIM, "", []),
    ],
)
def test_resolve_npm_cmd_shim_formats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template: str,
    flags: str,
    expected_flags: list[str],
):
    shim, cli_js = _write_fake_npm_install(tmp_path, template=template, flags=flags)
    monkeypatch.setattr(
        shutil, "which", lambda name, path=None: "C:\\nodejs\\node.exe" if name == "node" else None
    )
    assert _resolve_npm_cmd_shim(shim) == ["C:\\nodejs\\node.exe", *expected_flags, str(cli_js)]


def test_resolve_npm_cmd_shim_prefers_bundled_node_exe(tmp_path: Path):
    shim, cli_js = _write_fake_npm_install(tmp_path)
    bundled_node = tmp_path / "node.exe"
    bundled_node.write_bytes(b"")
    assert _resolve_npm_cmd_shim(shim) == [str(bundled_node), str(cli_js)]


def test_resolve_cli_command_unwraps_windows_shim_from_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    shim, cli_js = _write_fake_npm_install(tmp_path, shim_name="pi.CMD")
    seen_paths: list[str | None] = []

    def fake_which(name: str, path: str | None = None) -> str | None:
        seen_paths.append(path)
        if name == "pi":
            return str(shim)
        if name == "node":
            return "C:\\nodejs\\node.exe"
        return None

    monkeypatch.setattr(shutil, "which", fake_which)
    resolved = _resolve_cli_command(
        "pi",
        env={"Path": str(tmp_path)},
        is_windows=True,
    )
    assert resolved == ["C:\\nodejs\\node.exe", str(cli_js)]
    assert seen_paths == [str(tmp_path), str(tmp_path)]


def test_resolve_cli_command_unwraps_direct_cmd_path_and_keeps_extra_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    shim, cli_js = _write_fake_npm_install(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name, path=None: None)
    resolved = _resolve_cli_command([str(shim), "--extra"], is_windows=True)
    assert resolved == ["node", str(cli_js), "--extra"]


def test_resolve_cli_command_does_not_unwrap_on_posix(tmp_path: Path):
    shim, _ = _write_fake_npm_install(tmp_path)
    assert _resolve_cli_command(str(shim), is_windows=False) == [str(shim)]


def test_resolve_npm_cmd_shim_ignores_non_node_and_missing_targets(tmp_path: Path):
    # Non-node cmd-shim (python)
    py_script = tmp_path / "cli.py"
    py_script.write_text("print('hi')\n", encoding="utf-8")
    py_shim = tmp_path / "py.cmd"
    py_shim.write_text(
        '@ECHO off\nSET "_prog=python"\n"%_prog%" "%dp0%\\cli.py" %*\n',
        encoding="utf-8",
    )
    assert _resolve_npm_cmd_shim(py_shim) is None

    # Plain batch script
    plain = tmp_path / "plain.cmd"
    plain.write_text("@echo off\r\necho hello %*\r\n", encoding="utf-8")
    assert _resolve_npm_cmd_shim(plain) is None
    assert _resolve_cli_command(str(plain), is_windows=True) == [str(plain)]

    # npm shim pointing to a missing JS file
    shim, cli_js = _write_fake_npm_install(tmp_path)
    cli_js.unlink()
    assert _resolve_npm_cmd_shim(shim) is None

    # Unreadable path (directory)
    assert _resolve_npm_cmd_shim(tmp_path) is None


def test_resolve_cli_command_keeps_native_exe_on_windows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "C:\\bin\\pi.exe")
    assert _resolve_cli_command("pi", env={"FOO": "bar"}, is_windows=True) == ["pi"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows npm shim execution test")
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
async def test_windows_npm_cmd_shim_starts_pi_without_cmd_exe(tmp_path: Path):
    """On Windows, npm's `pi` and `pi.cmd` run via `node`; arbitrary `.cmd` stays blocked."""
    shim, _ = _write_fake_npm_install(tmp_path)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}"}

    for cli_path in ("pi", str(shim)):
        options = RpcClientOptions(cli_path=cli_path, env=env, args=["--no-session"])
        async with RpcClient(options) as client:
            argv = json.loads(await client.get_last_assistant_text() or "[]")
        assert argv == ["--mode", "rpc", "--no-session"]

    plain = tmp_path / "plain.cmd"
    plain.write_text("@echo off\r\necho hello %*\r\n", encoding="utf-8")
    with pytest.raises(OSError, match="batch"):
        async with RpcClient(RpcClientOptions(cli_path=str(plain))):
            pass
