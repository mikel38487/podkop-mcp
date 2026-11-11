"""Интеграционные тесты записи на OpenWrt-контейнере.

Проверяется реальный ``uci``, реальные cp/sha256sum и наш apply/rollback.
Настоящие forkop/sing-box/nft не запускаются: CLI и init-скрипт — заглушки.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp.server import MCPServer

from podkop_mcp.config import Settings, TargetConfig
from podkop_mcp.domains_core import merge_entries, render_value
from podkop_mcp.errors import BackendError, ConfigError
from podkop_mcp.router import Router
from podkop_mcp.section_order import reorder_config_text, top_level_order
from podkop_mcp.tools import sections as sections_mod
from podkop_mcp.tools.sections import _plan_section_clone

DOCKER_DIR = Path(__file__).resolve().parent
if str(DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(DOCKER_DIR))

from session import DockerSession  # noqa: E402

pytestmark = pytest.mark.docker


def _uci(session: DockerSession, path: str) -> str:
    return session.run_argv("uci", ["get", path], check=True).stdout.strip()


def _domain_entries(router: Router) -> list[str]:
    return router.read_domains("main")["entries"]


DOCKER_SUBSCRIPTION_URL = "https://s.tusi.uk/DOCKER-SECRET-SENTINEL"
DOCKER_HEADERS = [f"Authorization: Bearer DOCKER-SENTINEL-{index}" for index in range(7)]


def _seed_clone_source(session: DockerSession) -> None:
    """Секция tiktok с доменами, подпиской (url + 7 header) и urltest."""

    lines = [
        "uci set forkop.tiktok=section",
        "uci set forkop.tiktok.enabled='1'",
        "uci set forkop.tiktok.action='connection'",
        "uci set forkop.tiktok.domain='a.example b.example c.example'",
        "uci add_list forkop.tiktok.community_lists='telegram'",
        "uci set forkop.tiktok_sub_1=subscription_url",
        "uci set forkop.tiktok_sub_1.section='tiktok'",
        "uci set forkop.tiktok_sub_1.tag='tiktok_sub_1'",
        f"uci set forkop.tiktok_sub_1.url='{DOCKER_SUBSCRIPTION_URL}'",
        "uci set forkop.tiktok_sub_1.subscription_update_enabled='1'",
        "uci set forkop.tiktok_sub_1.subscription_update_interval='1h'",
        "uci set forkop.tiktok_urltest_1=urltest",
        "uci set forkop.tiktok_urltest_1.section='tiktok'",
        "uci set forkop.tiktok_urltest_1.name='tt'",
        "uci set forkop.tiktok_urltest_1.testing_url='https://www.gstatic.com/generate_204'",
        *(f"uci add_list forkop.tiktok_sub_1.header='{header}'" for header in DOCKER_HEADERS),
        "uci commit forkop",
    ]
    session.run("\n".join(lines), check=True)


class _RouterServices:
    """Минимальный Services: MCP-инструменту нужен только Router."""

    def __init__(self, router: Router) -> None:
        self._router = router

    def require_targets(self) -> None:
        return None

    def router(self, name: str | None = None) -> Router:
        return self._router


def _call_clone_tool(router: Router, **kwargs: Any) -> dict[str, Any]:
    mcp = MCPServer("docker-test")
    sections_mod.register(mcp, _RouterServices(router))  # type: ignore[arg-type]

    async def _run() -> Any:
        return await mcp.call_tool("podkop_section_clone", kwargs)

    result = asyncio.run(_run())
    if isinstance(result, dict):
        return result
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return json.loads(result.content[0].text)


def test_detects_forkop1(emu_router: Router) -> None:
    profile = emu_router.profile

    assert profile.kind == "forkop"
    assert profile.schema == "forkop1"
    assert profile.config_version == "1.0.5"
    assert {section.name for section in emu_router.config().top_sections()} >= {"main", "AI"}


def test_add_domain_keeps_domain_option_string(emu_router: Router) -> None:
    before = _uci(emu_router.session, "forkop.main.domain")
    merged, added, duplicates, invalid = merge_entries(_domain_entries(emu_router), ["new.example"])
    assert added == ["new.example"]
    assert duplicates == []
    assert invalid == []

    builder = emu_router.builder("docker-add")
    builder.set_option("main", "domain", render_value(merged, "option_text"))
    plan = builder.build()
    assert "add_list" not in "\n".join(plan.preview)

    emu_router.apply_plan(plan)

    after = _uci(emu_router.session, "forkop.main.domain")
    assert after != before
    assert "new.example" in after
    assert " " in after
    assert emu_router.session.run("test -f /tmp/forkop-reload").ok
    assert emu_router.list_backups()


def test_failed_reload_restores_backup(emu_router: Router) -> None:
    original = _uci(emu_router.session, "forkop.main.domain")
    emu_router.session.run("touch /tmp/forkop-fail-reload", check=True)

    builder = emu_router.builder("docker-rollback")
    builder.set_option("main", "domain", "should-not-stick.example")
    with pytest.raises(BackendError, match="не поднялся|reload|откат"):
        emu_router.apply_plan(builder.build())

    assert _uci(emu_router.session, "forkop.main.domain") == original
    assert emu_router.list_backups()
    emu_router.session.run("rm -f /tmp/forkop-fail-reload")


def test_backup_and_restore_roundtrip(emu_router: Router) -> None:
    original = _uci(emu_router.session, "forkop.main.domain")
    backup = emu_router.backup("roundtrip")

    emu_router.session.run("uci set forkop.main.domain='changed.example'; uci commit forkop", check=True)
    assert _uci(emu_router.session, "forkop.main.domain") == "changed.example"

    result = emu_router.restore_backup(backup["id"])
    assert result["ok"] is True
    assert _uci(emu_router.session, "forkop.main.domain") == original


def test_forkop2_destinations(emu: DockerSession) -> None:
    emu.run(
        "echo 2.0.0 > /etc/forkop-version\n"
        "uci set forkop.settings.config_version='2.0.0'\n"
        "uci set forkop.main.destinations='example.com'\n"
        "uci delete forkop.main.domain\n"
        "uci commit forkop",
        check=True,
    )
    target = TargetConfig(name="emu", host="docker-emulator", user="root", host_key_policy="ignore")
    router = Router(emu, target, Settings(targets={target.name: target}, backup_dir="/tmp/podkop-mcp/backups"))
    assert router.profile.schema == "forkop2"
    data = router.read_domains("main")
    assert data["option"] == "destinations"
    assert data["storage"] == "option_multiline"

    merged = [*data["entries"], "new.example"]
    builder = router.builder("docker-forkop2")
    builder.set_option("main", "destinations", render_value(merged, "option_multiline", original=data["raw"]))
    router.apply_plan(builder.build())

    assert "new.example" in _uci(emu, "forkop.main.destinations")



# --------------------------------------------------------------------------- порядок секций


def test_reorder_dry_run_and_noop_do_not_write(emu_router: Router) -> None:
    original = emu_router.read_config_text()
    result = reorder_config_text(original, "AI", before="main")

    assert result.changed is True
    assert result.new_order == ["AI", "main"]
    assert emu_router.read_config_text() == original
    assert emu_router.list_backups() == []


def test_reorder_apply_changes_file_order_and_listing(emu_router: Router) -> None:
    original = emu_router.read_config_text()
    result = reorder_config_text(original, "AI", before="main")

    applied = emu_router.apply_config_text(
        original,
        result.text,
        reason="test-reorder",
        expected_order=result.new_order,
    )
    try:
        assert applied["ok"] is True
        assert applied["backup_id"]
        assert top_level_order(emu_router.read_config_text()) == ["AI", "main"]
        assert emu_router.config().top_level_order() == {"AI": 1, "main": 2}
        assert emu_router.session.run("test -f /tmp/forkop-reload").ok
        assert top_level_order(emu_router.cli("show_config", timeout=20).stdout) == ["AI", "main"]
        assert emu_router.list_backups()
    finally:
        current = emu_router.read_config_text()
        restore = reorder_config_text(current, "AI", after="main")
        if restore.changed:
            emu_router.apply_config_text(current, restore.text, reason="test-reorder-restore")


def test_reorder_refuses_uncommitted_changes(emu_router: Router) -> None:
    original = emu_router.read_config_text()
    result = reorder_config_text(original, "AI", before="main")
    emu_router.session.run("uci set forkop.main.enabled='0'", check=True)

    try:
        with pytest.raises(ConfigError, match="несохранённые"):
            emu_router.apply_config_text(original, result.text, reason="test-reorder-delta")
    finally:
        emu_router.session.run("uci revert forkop", check=True)

    assert emu_router.read_config_text() == original


def test_reorder_failed_reload_restores_file(emu_router: Router) -> None:
    original = emu_router.read_config_text()
    result = reorder_config_text(original, "AI", before="main")
    emu_router.session.run("touch /tmp/forkop-fail-reload", check=True)

    try:
        with pytest.raises(BackendError, match="Откат: выполнен"):
            emu_router.apply_config_text(original, result.text, reason="test-reorder-fail")
    finally:
        emu_router.session.run("rm -f /tmp/forkop-fail-reload")

    assert emu_router.read_config_text() == original
    assert top_level_order(emu_router.read_config_text()) == ["main", "AI"]


# --------------------------------------------------------------------------- клонирование секций


def test_clone_section_apply_copies_secrets_on_router(emu: DockerSession) -> None:
    """apply=true создаёт рабочий клон: домены, подписка, urltest, бэкап."""

    _seed_clone_source(emu)
    target = TargetConfig(name="emu", host="docker-emulator", user="root", host_key_policy="ignore")
    router = Router(
        emu,
        target,
        Settings(targets={target.name: target}, backup_dir="/tmp/podkop-mcp/backups"),
    )

    result = _call_clone_tool(router, from_section="tiktok", name="tiktok_clone", apply=True)

    assert result["applied"] is True
    assert result["copied"] == {
        "domains": 3,
        "community_lists": 1,
        "subscription_url": 1,
        "urltest": 1,
    }
    # Секрет скопирован на роутере, но не вернулся в ответе.
    encoded = json.dumps(result, ensure_ascii=False)
    assert DOCKER_SUBSCRIPTION_URL not in encoded
    assert "DOCKER-SECRET-SENTINEL" not in encoded
    assert "Authorization: Bearer" not in encoded

    config = router.config()
    clone = config.section("tiktok_clone")
    assert clone.value("domain") == "a.example b.example c.example"
    assert clone.list_value("community_lists") == ["telegram"]
    child = config.section("tiktok_clone_sub_1")
    assert child.value("section") == "tiktok_clone"
    assert child.value("tag") == "tiktok_clone_sub_1"
    assert child.value("url") == DOCKER_SUBSCRIPTION_URL
    assert child.list_value("header") == DOCKER_HEADERS
    urltest = config.section("tiktok_clone_urltest_1")
    assert urltest.value("section") == "tiktok_clone"
    assert urltest.value("name") == "tt-tiktok_clone"
    assert router.list_backups()
    assert emu.run("test -f /tmp/forkop-reload").ok


def test_clone_section_rollback_on_failed_reload(emu: DockerSession) -> None:
    """Подставленный сбой reload откатывает клон к бэкапу."""

    _seed_clone_source(emu)
    target = TargetConfig(name="emu", host="docker-emulator", user="root", host_key_policy="ignore")
    router = Router(
        emu,
        target,
        Settings(targets={target.name: target}, backup_dir="/tmp/podkop-mcp/backups"),
    )
    builder, _summary = _plan_section_clone(router, "tiktok", "tiktok_clone")
    plan = builder.build()
    emu.run("touch /tmp/forkop-fail-reload", check=True)
    try:
        with pytest.raises(BackendError):
            router.apply_plan(plan)
    finally:
        emu.run("rm -f /tmp/forkop-fail-reload", check=True)

    assert "tiktok_clone" not in router.config().sections
    assert router.list_backups()


def test_copy_subscription_apply_keeps_headers(emu: DockerSession) -> None:
    """Копия подписки на роутере: тот же url и те же заголовки по порядку."""

    _seed_clone_source(emu)
    target = TargetConfig(name="emu", host="docker-emulator", user="root", host_key_policy="ignore")
    router = Router(
        emu,
        target,
        Settings(targets={target.name: target}, backup_dir="/tmp/podkop-mcp/backups"),
    )
    from podkop_mcp.tools import connections as connections_mod

    mcp = MCPServer("docker-test")
    connections_mod.register(mcp, _RouterServices(router))  # type: ignore[arg-type]

    async def _run() -> Any:
        return await mcp.call_tool(
            "podkop_subscription_add", {"section": "main", "copy_from": "tiktok", "apply": True}
        )

    result = asyncio.run(_run())
    data = getattr(result, "structured_content", None) or json.loads(result.content[0].text)
    assert data["applied"] is True
    assert data["copied_from"] == "tiktok_sub_1"
    assert data["secrets_copied"] == ["url", "header"]
    assert "DOCKER-SECRET-SENTINEL" not in json.dumps(data, ensure_ascii=False)

    config = router.config()
    child = config.section("main_sub_1")
    assert child.value("section") == "main"
    assert child.value("tag") == "main_sub_1"
    assert child.value("url") == DOCKER_SUBSCRIPTION_URL
    assert child.list_value("header") == DOCKER_HEADERS
    assert router.list_backups()
