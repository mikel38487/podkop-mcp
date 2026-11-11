"""Кэш конфига: отпечаток файла, перечитывание и признак устаревания.

Проверяется настоящий :class:`podkop_mcp.router.Router` поверх
:class:`tests.fakes.FakeSession`: счётчики вызовов показывают, когда снимок
перечитывается, когда берётся из кэша и когда ответ помечается ``stale``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeRouter, FakeServices, FakeSession, fail, make_forkop1_profile, ok
from mcp.server import MCPServer

from podkop_mcp.config import Settings, TargetConfig
from podkop_mcp.router import (
    CONFIG_REVISION_ERROR_PREFIX,
    CONFIG_REVISION_PREFIX,
    Router,
    _config_fingerprint_script,
    _config_read_script,
    _split_config_revision,
    begin_tool_call,
    end_tool_call,
)
from podkop_mcp.tools import config as config_tools
from podkop_mcp.tools import connections as connections_tools
from podkop_mcp.tools import domains as domains_tools
from podkop_mcp.tools import sections as sections_tools
from podkop_mcp.uci import UciConfig, UciSection

UBUS_MARKER = "ubus call uci get"
REVISION_MARKER = "PODKOP_MCP_CONFIG_REV"

PAYLOAD_ONE = {
    "values": {
        "settings": {".type": "settings", ".name": "settings", ".anonymous": False, "config_version": "1.0.5"},
        "main": {".type": "section", ".name": "main", ".anonymous": False, "enabled": "1", "domain": "a.example"},
    }
}
PAYLOAD_TWO = {
    "values": {
        "settings": {".type": "settings", ".name": "settings", ".anonymous": False, "config_version": "1.0.5"},
        "main": {".type": "section", ".name": "main", ".anonymous": False, "enabled": "1", "domain": "a.example"},
        "tiktok": {".type": "section", ".name": "tiktok", ".anonymous": False, "enabled": "1"},
    }
}
EXPORT_TEXT = "\n".join(
    [
        "config settings 'settings'",
        "\toption config_version '1.0.5'",
        "config section 'main'",
        "\toption enabled '1'",
        "\toption domain 'a.example'",
    ]
)


class ConfigFake:
    """Отвечает на оба скрипта Router: чтение конфига и отпечаток."""

    def __init__(self, revision: str = "rev-1", payload: dict[str, Any] | None = None) -> None:
        self.revision = revision
        self.payload = json.loads(json.dumps(payload or PAYLOAD_ONE))
        self.fingerprint_error: str | None = None
        self.read_error: str | None = None
        self.export_error: str | None = None

    def __call__(self, text: str) -> Any:
        if text.startswith("uci export"):
            if self.export_error is not None:
                return fail(self.export_error)
            return ok(EXPORT_TEXT)
        if REVISION_MARKER not in text:
            return None
        if UBUS_MARKER in text:
            if self.read_error is not None:
                return fail(self.read_error)
            if self.fingerprint_error is not None:
                head = f"{CONFIG_REVISION_ERROR_PREFIX}{self.fingerprint_error}\n"
            else:
                head = f"{CONFIG_REVISION_PREFIX}{self.revision}\n"
            return ok(f"{head}{json.dumps(self.payload)}")
        if self.fingerprint_error is not None:
            return ok(f"{CONFIG_REVISION_ERROR_PREFIX}{self.fingerprint_error}\n")
        return ok(f"{CONFIG_REVISION_PREFIX}{self.revision}\n")


def make_router(fake: ConfigFake, *, fingerprint_ttl: float = 0.0) -> tuple[Router, FakeSession]:
    session = FakeSession(handlers=[fake], strict=True)
    target = TargetConfig(name="test", host="router.invalid")
    settings = Settings(targets={"test": target}, profile_ttl=3600.0, config_fingerprint_ttl=fingerprint_ttl)
    router = Router(session, target, settings, name="test")
    router._profile = make_forkop1_profile()
    router._profile_checked_at = time.monotonic()
    return router, session


def reads(session: FakeSession) -> list[Any]:
    """Вызовы, которые читают данные UCI (а не только отпечаток)."""

    return session.find(UBUS_MARKER)


def probes(session: FakeSession) -> list[Any]:
    """Вызовы только за отпечатком (без чтения данных UCI)."""

    return [call for call in session.calls if REVISION_MARKER in call.text and UBUS_MARKER not in call.text]


# --------------------------------------------------------------------------- router


def test_first_read_stores_revision() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=60.0)

    config = router.config()

    assert config.revision == "rev-1"
    assert config.stale is False
    assert config.warning is None
    assert "main" in config.sections
    assert len(reads(session)) == 1
    # отпечаток и данные UCI пришли одним SSH-вызовом
    assert len(probes(session)) == 0


def test_grace_window_skips_repeated_fingerprint_inside_one_call() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=60.0)

    token = begin_tool_call()
    try:
        router.config()
        for _ in range(5):
            router.config()
    finally:
        end_tool_call(token)

    assert len(reads(session)) == 1
    assert len(probes(session)) == 0
    assert len(session.calls) == 1


def test_unchanged_fingerprint_does_not_refetch() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=0.0)

    router.config()
    assert len(reads(session)) == 1
    assert len(probes(session)) == 0

    second = router.config()

    assert len(reads(session)) == 1  # второго ubus-чтения нет
    assert len(probes(session)) == 1  # только дешёвый отпечаток
    assert second.revision == "rev-1"
    assert second.stale is False


def test_new_tool_call_validates_fingerprint_even_within_ttl() -> None:
    """Окно TTL не должно скрывать внешнюю правку между вызовами инструмента."""

    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=60.0)

    token = begin_tool_call()
    try:
        assert "tiktok" not in router.config().sections
    finally:
        end_tool_call(token)

    fake.revision = "rev-2"
    fake.payload = json.loads(json.dumps(PAYLOAD_TWO))
    token = begin_tool_call()
    try:
        refreshed = router.config()
    finally:
        end_tool_call(token)

    assert "tiktok" in refreshed.sections
    assert refreshed.revision == "rev-2"
    assert len(reads(session)) == 2


def test_changed_fingerprint_refetches_out_of_band_edit() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=0.0)
    assert "tiktok" not in router.config().sections

    # внешняя правка: файл на роутере изменился, появилась новая секция
    fake.revision = "rev-2"
    fake.payload = json.loads(json.dumps(PAYLOAD_TWO))
    refreshed = router.config()

    assert "tiktok" in refreshed.sections
    assert refreshed.revision == "rev-2"
    assert refreshed.stale is False
    assert len(reads(session)) == 2


def test_unreadable_fingerprint_returns_stale_snapshot() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=0.0)
    router.config()

    fake.fingerprint_error = "md5sum: not found"
    stale = router.config()

    assert stale.stale is True
    assert stale.revision == "rev-1"
    assert "main" in stale.sections
    assert "/etc/config/forkop" in stale.warning
    assert "md5sum: not found" in stale.warning
    assert len(reads(session)) == 1  # данных UCI не читали — отдали кэш

    # как только отпечаток снова читается, stale снимается
    fake.fingerprint_error = None
    fresh = router.config()
    assert fresh.stale is False
    assert fresh.warning is None


def test_failed_reread_returns_stale_snapshot() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=0.0)
    router.config()

    fake.revision = "rev-2"
    fake.read_error = "ubus: timed out"
    fake.export_error = "uci: I/O error"
    stale = router.config()

    assert stale.stale is True
    assert "main" in stale.sections
    assert "tiktok" not in stale.sections
    assert "/etc/config/forkop" in stale.warning
    assert "изменился" in stale.warning
    assert len(reads(session)) == 2


def test_fresh_read_without_fingerprint_is_stale_and_not_cached() -> None:
    fake = ConfigFake()
    fake.fingerprint_error = "file not found"
    router, session = make_router(fake, fingerprint_ttl=0.0)

    first = router.config()

    assert "main" in first.sections
    assert first.revision is None
    assert first.stale is True
    assert "/etc/config/forkop" in first.warning
    assert "file not found" in first.warning

    router.config()
    assert len(reads(session)) == 2  # без отпечатка кэш не используется


def test_invalidate_forces_refetch() -> None:
    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=60.0)
    router.config()

    router.invalidate()
    router.config()

    assert len(reads(session)) == 2


def test_config_public_reports_revision_and_staleness() -> None:
    fake = ConfigFake()
    router, _session = make_router(fake, fingerprint_ttl=0.0)

    public = router.config_public()
    assert public["config_revision"] == "rev-1"
    assert public["stale"] is False
    assert "warning" not in public

    fake.fingerprint_error = "permission denied"
    stale = router.config_public()
    assert stale["stale"] is True
    assert "permission denied" in stale["warning"]
    assert stale["config_revision"] == "rev-1"


# --------------------------------------------------------------------------- tools


def make_mcp(module: Any, router: FakeRouter) -> MCPServer:
    mcp = MCPServer("test")
    module.register(mcp, FakeServices({"router": router}))  # type: ignore[arg-type]
    return mcp


def call(mcp: MCPServer, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    async def _run() -> Any:
        try:
            return await mcp.call_tool(name, args or {})
        except Exception as exc:  # noqa: BLE001
            return {"__tool_error__": str(exc)}

    result = asyncio.run(_run())
    if isinstance(result, dict):
        return result
    if getattr(result, "is_error", False):
        return {"__tool_error__": result.content[0].text if result.content else ""}
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return json.loads(result.content[0].text)


def _stale_router() -> FakeRouter:
    config = UciConfig(package="forkop", revision="rev-9", stale=True, warning="кэш устарел")
    config.sections["main"] = UciSection(
        name="main", type="section", options={"enabled": "1", "domain": "a.example"}
    )
    return FakeRouter(profile=make_forkop1_profile(), config=config)


def test_config_get_reports_snapshot_metadata() -> None:
    result = call(make_mcp(config_tools, _stale_router()), "podkop_config_get")

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True
    assert result["warning"] == "кэш устарел"
    assert "main" in result["sections"]


def test_sections_list_reports_snapshot_metadata() -> None:
    result = call(make_mcp(sections_tools, _stale_router()), "podkop_sections_list")

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True
    assert result["warning"] == "кэш устарел"


def test_section_get_reports_snapshot_metadata() -> None:
    result = call(make_mcp(sections_tools, _stale_router()), "podkop_section_get", {"section": "main"})

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True


def test_domains_list_reports_snapshot_metadata() -> None:
    result = call(make_mcp(domains_tools, _stale_router()), "podkop_domains_list", {"section": "main"})

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True
    assert result["entries"] == ["a.example"]


# --------------------------------------------------------------------------- shell

# Настоящий POSIX sh нужен трём тестам скрипта отпечатка: на Windows без
# WSL/Git-Bash их не запустить, а ослаблять проверки нельзя — только пропуск.
POSIX_SHELL_AVAILABLE = shutil.which("sh") is not None


def _run_fingerprint_script(
    tmp_path: Path, *, broken: tuple[str, ...] = ()
) -> tuple[str | None, str | None, str]:
    """Запускает настоящий скрипт отпечатка в POSIX sh на временном файле."""

    config = tmp_path / "forkop"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in broken:
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool}: not found" >&2\nexit 127\n', encoding="utf-8")
        stub.chmod(0o755)
    script = _config_fingerprint_script("forkop").replace("/etc/config/forkop", str(config))
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, check=False)
    return _split_config_revision(result.stdout)


@pytest.mark.skipif(not POSIX_SHELL_AVAILABLE, reason="POSIX sh not available")
def test_fingerprint_script_uses_md5sum(tmp_path: Path) -> None:
    config_file = tmp_path / "forkop"
    config_file.write_text("config section 'main'\n\toption enabled '1'\n", encoding="utf-8")

    revision, error, _payload = _run_fingerprint_script(tmp_path)
    assert error is None
    assert revision is not None and len(revision) == 32

    # правка того же размера в ту же минуту тоже меняет отпечаток
    config_file.write_text("config section 'main'\n\toption enabled '0'\n", encoding="utf-8")
    changed, error, _payload = _run_fingerprint_script(tmp_path)
    assert error is None
    assert changed != revision


@pytest.mark.skipif(not POSIX_SHELL_AVAILABLE, reason="POSIX sh not available")
def test_fingerprint_script_falls_back_to_cksum(tmp_path: Path) -> None:
    config_file = tmp_path / "forkop"
    config_file.write_text("config section 'main'\n\toption enabled '1'\n", encoding="utf-8")

    revision, error, _payload = _run_fingerprint_script(tmp_path, broken=("md5sum",))
    assert error is None
    assert revision is not None and revision.startswith("cksum:")

    config_file.write_text("config section 'main'\n\toption enabled '0'\n", encoding="utf-8")
    changed, error, _payload = _run_fingerprint_script(tmp_path, broken=("md5sum",))
    assert error is None
    assert changed != revision


@pytest.mark.skipif(not POSIX_SHELL_AVAILABLE, reason="POSIX sh not available")
def test_fingerprint_script_last_resort_is_size_and_mtime(tmp_path: Path) -> None:
    config_file = tmp_path / "forkop"
    config_file.write_text("config section 'main'\n", encoding="utf-8")

    revision, error, _payload = _run_fingerprint_script(tmp_path, broken=("md5sum", "cksum"))
    assert error is None
    assert revision is not None and revision.startswith("size:")

    config_file.unlink()
    revision, error, _payload = _run_fingerprint_script(tmp_path, broken=("md5sum", "cksum"))
    assert revision is None
    assert error is not None and "file not found" in error


def test_split_config_revision_keeps_ubus_payload() -> None:
    stdout = f"{CONFIG_REVISION_PREFIX}abc123\n{json.dumps(PAYLOAD_ONE)}"

    revision, error, payload = _split_config_revision(stdout)

    assert revision == "abc123"
    assert error is None
    assert json.loads(payload) == PAYLOAD_ONE


def test_read_script_fetches_fingerprint_and_uci_in_one_call() -> None:
    script = _config_read_script("forkop")

    assert script.count("ubus call uci get") == 1
    assert "md5sum" in script
    assert script.index("PODKOP_MCP_CONFIG_REV") < script.index("ubus call uci get")


# --------------------------------------------------------------------------- tools: остальные read-инструменты


def test_connections_config_reports_snapshot_metadata() -> None:
    result = call(make_mcp(connections_tools, _stale_router()), "podkop_connections_config")

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True


def test_domains_find_reports_snapshot_metadata() -> None:
    result = call(make_mcp(domains_tools, _stale_router()), "podkop_domains_find", {"domain": "a.example"})

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True
    assert result["matched"] is True


def test_domains_suggest_reports_snapshot_metadata(monkeypatch: Any) -> None:
    class FakeClash:
        def __init__(self, _router: Any) -> None:
            pass

        def connections_summary(self, limit: int = 500) -> dict[str, Any]:
            return {"connections": []}

    monkeypatch.setattr(domains_tools, "Clash", FakeClash)

    result = call(make_mcp(domains_tools, _stale_router()), "podkop_domains_suggest")

    assert result["config_revision"] == "rev-9"
    assert result["stale"] is True
    assert result["hosts"] == []


# --------------------------------------------------------------------------- MCP-граница


def test_sections_list_sees_out_of_band_edit_between_calls() -> None:
    """Критерий приёмки через настоящий tool: правка видна следующим вызовом."""

    fake = ConfigFake()
    router, session = make_router(fake, fingerprint_ttl=1.0)
    mcp = MCPServer("test")
    sections_tools.register(mcp, FakeServices({"test": router}))  # type: ignore[arg-type]

    first = call(mcp, "podkop_sections_list")
    assert "tiktok" not in [section["name"] for section in first["sections"]]
    assert first["stale"] is False

    # внешняя правка: файл на роутере изменился, кэш ещё держит старый снимок
    fake.revision = "rev-2"
    fake.payload = json.loads(json.dumps(PAYLOAD_TWO))

    second = call(mcp, "podkop_sections_list")

    assert "tiktok" in [section["name"] for section in second["sections"]]
    assert second["config_revision"] == "rev-2"
    assert second["stale"] is False
    assert len(reads(session)) == 2
