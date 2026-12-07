"""Реальный MCP stdio lifecycle: initialize → tools/list → EOF → выход процесса."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import sysconfig
from collections import deque
from pathlib import Path
from typing import Any

import pytest
from mcp.types.version import LATEST_HANDSHAKE_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
REQUEST_TIMEOUT = 10.0
EXIT_TIMEOUT = 5.0


def _server_env(tmp_path: Path) -> dict[str, str]:
    """Изолированная конфигурация без обращения к настоящему роутеру."""

    # Только необходимые переменные: полный os.environ может содержать секреты,
    # которые pytest иначе покажет в локальных переменных при failed assertion.
    keys = (
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "USERPROFILE",
        "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(
        {
            "PYTHONPATH": str(SRC_DIR),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PODKOP_MCP_SSH_HOST": "127.0.0.1",
            "PODKOP_MCP_SSH_PORT": "1",
            "PODKOP_MCP_SSH_USER": "root",
            "PODKOP_MCP_SSH_KEY_PATH": str(tmp_path / "no-such-key"),
            "PODKOP_MCP_KNOWN_HOSTS": str(tmp_path / "known_hosts"),
            "PODKOP_MCP_HOST_KEY_POLICY": "reject",
            "PODKOP_MCP_READ_ONLY": "1",
            "PODKOP_MCP_LOG_LEVEL": "WARNING",
        }
    )
    return env


def _command(entrypoint: str) -> list[str]:
    if entrypoint == "module":
        return [sys.executable, "-m", "podkop_mcp"]
    name = "podkop-mcp.exe" if os.name == "nt" else "podkop-mcp"
    script = Path(sysconfig.get_path("scripts")) / name
    if not script.is_file():
        if os.environ.get("CI"):
            raise AssertionError(f"после установки пакета отсутствует console script: {script}")
        pytest.skip(f"консольный скрипт не установлен: {script}")
    return [str(script)]


async def _drain_stderr(stream: asyncio.StreamReader, lines: deque[str]) -> None:
    while line := await stream.readline():
        lines.append(line.decode("utf-8", "replace").rstrip())


async def _request(
    process: asyncio.subprocess.Process,
    request_id: int,
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    await process.stdin.drain()

    async def response() -> dict[str, Any]:
        while True:
            raw = await process.stdout.readline()
            if not raw:
                raise AssertionError(f"stdout закрыт до ответа на {method}")
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise AssertionError(f"не-JSON строка в stdout: {raw[:300]!r}") from exc
            if frame.get("id") == request_id:
                return frame

    try:
        frame = await asyncio.wait_for(response(), REQUEST_TIMEOUT)
    except asyncio.TimeoutError:
        raise AssertionError(f"нет ответа на {method} за {REQUEST_TIMEOUT:.0f} с") from None
    if "error" in frame:
        raise AssertionError(f"{method} вернул JSON-RPC ошибку: {frame['error']}")
    result = frame.get("result")
    if not isinstance(result, dict):
        raise AssertionError(f"{method}: в ответе нет объекта result: {frame}")
    return result


async def _exercise(command: list[str], env: dict[str, str]) -> None:
    """Не используем stdio_client: его cleanup может скрыть отсутствие выхода по EOF."""

    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=REPO_ROOT,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stderr is not None
    stderr_lines: deque[str] = deque(maxlen=100)
    stderr_task = asyncio.create_task(_drain_stderr(process.stderr, stderr_lines))
    try:
        initialized = await _request(
            process,
            1,
            "initialize",
            {
                "protocolVersion": LATEST_HANDSHAKE_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "stdio-lifecycle-test", "version": "0"},
            },
        )
        assert initialized["protocolVersion"] == LATEST_HANDSHAKE_VERSION
        assert initialized["serverInfo"]["name"] == "podkop-mcp"

        assert process.stdin is not None
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        await process.stdin.drain()

        listing = await _request(process, 2, "tools/list", {})
        names = {tool.get("name") for tool in listing.get("tools", []) if isinstance(tool, dict)}
        # 49 инструментов — состояние 0.3.1; новые инструменты только увеличат набор.
        assert len(names) >= 49
        assert "podkop_doctor" in names
        assert process.returncode is None, "сервер завершился до закрытия stdin"

        process.stdin.close()
        await asyncio.wait_for(process.wait(), EXIT_TIMEOUT)
        await asyncio.wait_for(stderr_task, 1.0)
        assert process.returncode == 0
        assert "Traceback" not in "\n".join(stderr_lines)
    except Exception as exc:
        stderr = "\n".join(stderr_lines)
        raise AssertionError(f"stdio lifecycle: {exc}\nstderr сервера:\n{stderr}") from exc
    finally:
        if process.returncode is None:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 2.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        await asyncio.gather(stderr_task, return_exceptions=True)


@pytest.mark.parametrize("entrypoint", ["module", "script"])
def test_stdio_lifecycle(entrypoint: str, tmp_path: Path) -> None:
    """Второй reader stdin не должен красть initialize; EOF должен завершать сервер."""

    asyncio.run(_exercise(_command(entrypoint), _server_env(tmp_path)))
