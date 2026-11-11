"""Тесты secret-safe копирования: клон секции и копия подписки.

Проверяется, что url/header копируются на роутере и не попадают ни в ответ,
ни в preview, ни в diff (тест с sentinel-строкой), а также разрешение
``copy_from``, перенос доменов по схеме бэкенда и уникальность имён urltest.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fakes import (
    FakeRouter,
    FakeServices,
    make_forkop1_profile,
    make_forkop2_profile,
    make_podkop_profile,
)
from mcp.server import MCPServer

from podkop_mcp.domains_core import parse_entries
from podkop_mcp.errors import ConfigError
from podkop_mcp.redaction import mask_value
from podkop_mcp.tools import connections as connections_mod
from podkop_mcp.tools import sections as sections_mod
from podkop_mcp.tools.connections import _plan_subscription_copy, _resolve_subscription_source
from podkop_mcp.tools.sections import _plan_section_clone, _section_domains
from podkop_mcp.uci import UciConfig, UciSection, parse_ubus_uci, parse_uci_export

SENTINEL = "SECRET-SENTINEL-12345"
SUBSCRIPTION_URL = f"https://s.tusi.uk/{SENTINEL}"
HEADERS = [f"Authorization: Bearer {SENTINEL}-{index}" for index in range(7)]


# --------------------------------------------------------------------------- helpers


def make_mcp(router: FakeRouter) -> MCPServer:
    mcp = MCPServer("test")
    services = FakeServices({"router": router})
    sections_mod.register(mcp, services)  # type: ignore[arg-type]
    connections_mod.register(mcp, services)  # type: ignore[arg-type]
    return mcp


def call(mcp: MCPServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async def _run() -> Any:
        try:
            return await mcp.call_tool(name, args)
        except Exception as exc:  # noqa: BLE001 - ToolError и доменные ошибки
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


def forkop2_config(
    *,
    header: list[str] | None = None,
    urltest_name: str = "tt",
    extra_urltest: bool = False,
) -> UciConfig:
    """Конфиг как на живом Forkop 2.x: tiktok с подпиской и urltest."""

    config = UciConfig(package="forkop")
    config.sections["settings"] = UciSection(
        name="settings", type="settings", options={"config_version": "2.0.0"}
    )
    config.sections["main"] = UciSection(
        name="main",
        type="section",
        options={
            "enabled": "1",
            "action": "connection",
            "destinations": "main.example",
            "community_lists": ["telegram"],
        },
    )
    config.sections["tiktok"] = UciSection(
        name="tiktok",
        type="section",
        options={
            "enabled": "1",
            "action": "connection",
            "destinations": "\n".join(f"domain{index}.example" for index in range(15)),
            "community_lists": ["telegram", "russia_inside"],
        },
    )
    subscription = {
        "section": "tiktok",
        "tag": "tiktok_sub_1",
        "url": SUBSCRIPTION_URL,
        "subscription_update_enabled": "1",
        "subscription_update_interval": "1h",
        "auto_user_agent": "1",
        "auto_hwid": "0",
        "include_urltest_groups": "1",
        "download_via_proxy_enabled": "1",
        "show_dashboard_metadata": "0",
    }
    if header is not None:
        subscription["header"] = list(header)
    config.sections["tiktok_sub_1"] = UciSection(
        name="tiktok_sub_1", type="subscription_url", options=subscription
    )
    config.sections["tiktok_urltest_1"] = UciSection(
        name="tiktok_urltest_1",
        type="urltest",
        options={
            "section": "tiktok",
            "name": urltest_name,
            "testing_url": "https://www.gstatic.com/generate_204",
            "interval": "3m",
        },
    )
    if extra_urltest:
        config.sections["tiktok_urltest_2"] = UciSection(
            name="tiktok_urltest_2",
            type="urltest",
            options={"section": "tiktok", "name": urltest_name, "interval": "10m"},
        )
    return config


def forkop2_router(**kwargs: Any) -> FakeRouter:
    return FakeRouter(profile=make_forkop2_profile(), config=forkop2_config(**kwargs))


def podkop_config() -> UciConfig:
    config = UciConfig(package="podkop")
    config.sections["main"] = UciSection(
        name="main",
        type="section",
        options={
            "connection_type": "proxy",
            "proxy_config_type": "url",
            "subscription_url": SUBSCRIPTION_URL,
            "subscription_update_enabled": "1",
            "subscription_update_interval": "2h",
            "enable_udp_over_tcp": "0",
            "community_lists": ["russia_inside"],
            "user_domains": ["one.example", "two.example"],
        },
    )
    config.sections["other"] = UciSection(
        name="other",
        type="section",
        options={
            "connection_type": "proxy",
            "proxy_config_type": "url",
            "subscription_url": "https://other.example/sub",
            "user_domains": ["other.example"],
        },
    )
    return config


def forkop1_config() -> UciConfig:
    config = UciConfig(package="forkop")
    config.sections["main"] = UciSection(
        name="main",
        type="section",
        options={"enabled": "1", "action": "connection", "domain": "a.example b.example"},
    )
    config.sections["AI"] = UciSection(
        name="AI",
        type="section",
        options={
            "enabled": "0",
            "action": "dns",
            "domain": "chatgpt.com\nopenai.com",
            "community_lists": ["google_ai"],
        },
    )
    config.sections["AI_sub_1"] = UciSection(
        name="AI_sub_1",
        type="subscription_url",
        options={
            "section": "AI",
            "tag": "AI_sub_1",
            "url": SUBSCRIPTION_URL,
            "header": list(HEADERS),
            "subscription_update_enabled": "1",
        },
    )
    return config


# --------------------------------------------------------------------------- copy_from


def test_copy_from_resolves_child_name() -> None:
    config = forkop2_config()
    source = _resolve_subscription_source(config, "main", "tiktok_sub_1")
    assert source.name == "tiktok_sub_1"


def test_copy_from_resolves_canonical_anonymous_name() -> None:
    payload = {
        "values": {
            "main": {".type": "section", "enabled": "1"},
            "cfg0abc": {
                ".type": "subscription_url",
                ".anonymous": True,
                "section": "main",
                "url": SUBSCRIPTION_URL,
            },
        }
    }
    config = parse_ubus_uci(payload, "forkop")
    assert _resolve_subscription_source(config, "main", "@subscription_url[0]").name == "@subscription_url[0]"
    # Старое имя cfg... из ubus тоже принимается.
    assert _resolve_subscription_source(config, "main", "cfg0abc").name == "@subscription_url[0]"


def test_copy_from_resolves_index_within_target_section() -> None:
    config = UciConfig(package="forkop")
    config.sections["main"] = UciSection(name="main", type="section", options={"enabled": "1"})
    config.sections["alt"] = UciSection(name="alt", type="section", options={"enabled": "1"})
    config.sections["alt_sub_1"] = UciSection(
        name="alt_sub_1", type="subscription_url", options={"section": "alt", "url": "https://alt/x"}
    )
    config.sections["main_sub_1"] = UciSection(
        name="main_sub_1", type="subscription_url", options={"section": "main", "url": "https://main/x"}
    )
    assert _resolve_subscription_source(config, "main", "1").name == "main_sub_1"


def test_copy_from_resolves_tag_and_section_name() -> None:
    config = UciConfig(package="forkop")
    config.sections["main"] = UciSection(name="main", type="section", options={"enabled": "1"})
    config.sections["tiktok"] = UciSection(name="tiktok", type="section", options={"enabled": "1"})
    config.sections["tiktok_sub_1"] = UciSection(
        name="tiktok_sub_1",
        type="subscription_url",
        options={"section": "tiktok", "tag": "alpha", "url": "https://tiktok/x"},
    )
    assert _resolve_subscription_source(config, "main", "ALPHA").name == "tiktok_sub_1"
    assert _resolve_subscription_source(config, "main", "tiktok").name == "tiktok_sub_1"


def test_copy_from_section_with_several_subscriptions_is_error() -> None:
    config = forkop2_config()
    config.sections["tiktok_sub_2"] = UciSection(
        name="tiktok_sub_2", type="subscription_url", options={"section": "tiktok", "url": "https://x/y"}
    )
    with pytest.raises(ConfigError, match="несколько подписок"):
        _resolve_subscription_source(config, "main", "tiktok")


def test_copy_from_url_is_rejected_without_echoing_it() -> None:
    """URL как copy_from не принимается: секрет не должен попасть в ошибку."""

    router = forkop2_router(header=HEADERS)
    response = call(
        make_mcp(router),
        "podkop_subscription_add",
        {"section": "main", "copy_from": SUBSCRIPTION_URL},
    )
    assert "__tool_error__" in response
    assert SENTINEL not in json.dumps(response, ensure_ascii=False)


def test_copy_from_url_is_rejected_for_podkop() -> None:
    router = FakeRouter(profile=make_podkop_profile(), config=podkop_config())
    response = call(
        make_mcp(router),
        "podkop_subscription_add",
        {"section": "main", "copy_from": SUBSCRIPTION_URL},
    )
    assert "__tool_error__" in response
    assert SENTINEL not in json.dumps(response, ensure_ascii=False)


def test_copy_from_unknown_identifier_is_error() -> None:
    config = forkop2_config()
    with pytest.raises(ConfigError, match="не найдена"):
        _resolve_subscription_source(config, "main", "ghost")


def test_copy_from_bad_anonymous_reference_is_error() -> None:
    config = forkop2_config()
    with pytest.raises(ConfigError, match="subscription_url"):
        _resolve_subscription_source(config, "main", "@subscription_url[5]")


def test_copy_from_tag_requires_disambiguation() -> None:
    config = forkop2_config()
    config.sections["other"] = UciSection(name="other", type="section", options={"enabled": "1"})
    config.sections["other_sub_1"] = UciSection(
        name="other_sub_1", type="subscription_url", options={"section": "other", "tag": "tt", "url": "https://o/x"}
    )
    config.sections["tiktok_sub_1"].options["tag"] = "tt"
    # В target-секции main подписок с таким tag нет — ошибка неоднозначности.
    with pytest.raises(ConfigError, match="неоднозначен"):
        _resolve_subscription_source(config, "main", "tt")


# --------------------------------------------------------------------------- subscription copy


def test_copy_subscription_dry_run_masks_secrets() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(make_mcp(router), "podkop_subscription_add", {"section": "main", "copy_from": "tiktok"})

    assert result["applied"] is False and result["dry_run"] is True
    assert result["copied_from"] == "tiktok_sub_1"
    assert result["secrets_copied"] == ["url", "header"]
    preview = "\n".join(result["preview"])
    assert "uci set 'forkop.main_sub_1.url=***'" in preview
    assert preview.count("uci add_list 'forkop.main_sub_1.header=***'") == 7
    # Никаких следов секрета ни в preview, ни в diff.
    assert SENTINEL not in json.dumps(result, ensure_ascii=False)
    encoded = json.dumps(result, ensure_ascii=False)
    assert "s.tusi.uk" not in encoded


def test_copy_subscription_preserves_header_order_and_defaults() -> None:
    router = forkop2_router(header=HEADERS)
    builder, source_name, secrets = _plan_subscription_copy(router, "main", "tiktok", None)
    assert source_name == "tiktok_sub_1"
    assert secrets == ["url", "header"]
    plan = builder.build()
    values = {
        op.path: op.value for op in plan.ops if op.section_type is None
    }
    assert values["forkop.main_sub_1.url"] == SUBSCRIPTION_URL
    assert values["forkop.main_sub_1.header"] == HEADERS
    assert values["forkop.main_sub_1.section"] == "main"
    assert values["forkop.main_sub_1.tag"] == "main_sub_1"
    for option in (
        "subscription_update_enabled",
        "subscription_update_interval",
        "auto_user_agent",
        "auto_hwid",
        "include_urltest_groups",
        "download_via_proxy_enabled",
        "show_dashboard_metadata",
    ):
        assert f"forkop.main_sub_1.{option}" in values


def test_copy_subscription_options_override() -> None:
    router = forkop2_router(header=HEADERS)
    builder, _, _ = _plan_subscription_copy(
        router, "main", "tiktok", {"subscription_update_interval": "6h"}
    )
    plan = builder.build()
    values = {op.path: op.value for op in plan.ops if op.section_type is None}
    assert values["forkop.main_sub_1.subscription_update_interval"] == "6h"


@pytest.mark.parametrize(
    "options",
    [
        {"url": "https://evil.example/x"},
        {"header": ["Authorization: evil"]},
        {"headers": ["Authorization: evil"]},
        {"subscription_url": "https://evil.example/x"},
        {"section": "other"},
        {"tag": "other_sub_1"},
    ],
)
def test_copy_subscription_rejects_secret_overrides(options: dict[str, Any]) -> None:
    router = forkop2_router(header=HEADERS)
    with pytest.raises(ConfigError, match="copy_from"):
        _plan_subscription_copy(router, "main", "tiktok", options)


def test_copy_from_index_on_section_without_subscriptions_is_error() -> None:
    config = forkop2_config()
    config.sections["empty"] = UciSection(name="empty", type="section", options={"enabled": "1"})
    router = FakeRouter(profile=make_forkop2_profile(), config=config)
    response = call(
        make_mcp(router), "podkop_subscription_add", {"section": "empty", "copy_from": "1"}
    )
    assert "__tool_error__" in response
    assert "Индекс 1" in response["__tool_error__"]


def test_copy_subscription_apply_masks_secrets() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(
        make_mcp(router),
        "podkop_subscription_add",
        {"section": "main", "copy_from": "tiktok", "apply": True},
    )
    assert result["applied"] is True
    assert result["copied_from"] == "tiktok_sub_1"
    encoded = json.dumps(result, ensure_ascii=False)
    assert SENTINEL not in encoded and "s.tusi.uk" not in encoded
    assert len(router.applied) == 1


def test_copy_subscription_requires_exactly_one_source() -> None:
    router = forkop2_router(header=HEADERS)
    mcp = make_mcp(router)
    neither = call(mcp, "podkop_subscription_add", {"section": "main"})
    both = call(
        mcp,
        "podkop_subscription_add",
        {"section": "main", "url": "https://x.example/y", "copy_from": "tiktok"},
    )
    assert "__tool_error__" in neither and "url / copy_from" in neither["__tool_error__"]
    assert "__tool_error__" in both and "url / copy_from" in both["__tool_error__"]


def test_copy_subscription_podkop_inline() -> None:
    router = FakeRouter(profile=make_podkop_profile(), config=podkop_config())
    builder, source_name, secrets = _plan_subscription_copy(router, "main", "other", None)
    assert source_name == "other"
    assert secrets == ["url"]
    plan = builder.build()
    values = {op.path: op.value for op in plan.ops if op.section_type is None}
    assert values["podkop.main.subscription_url"] == "https://other.example/sub"
    assert "forkop" not in plan.package
    # Секрет не уходит в ответ.
    response = call(
        make_mcp(router), "podkop_subscription_add", {"section": "main", "copy_from": "other"}
    )
    assert SENTINEL not in json.dumps(response, ensure_ascii=False)


def test_copy_subscription_forkop1_fixture() -> None:
    router = FakeRouter(profile=make_forkop1_profile(), config=forkop1_config())
    response = call(
        make_mcp(router), "podkop_subscription_add", {"section": "main", "copy_from": "AI"}
    )
    assert response["copied_from"] == "AI_sub_1"
    assert response["secrets_copied"] == ["url", "header"]
    assert SENTINEL not in json.dumps(response, ensure_ascii=False)


# --------------------------------------------------------------------------- section clone


def test_section_clone_dry_run_structure_and_masking() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "tiktok", "name": "tiktok_clone"})

    assert result["applied"] is False and result["dry_run"] is True
    assert result["cloned_from"] == "tiktok"
    assert result["section"] == "tiktok_clone"
    assert result["copied"] == {
        "domains": 15,
        "community_lists": 2,
        "subscription_url": 1,
        "urltest": 1,
    }
    assert result["urltest_renamed"] == [
        {"section": "tiktok_clone_urltest_1", "from": "tt", "to": "tt-tiktok_clone"}
    ]
    paths = {change["path"]: change for change in result["changes"]}
    assert paths["forkop.tiktok_clone.destinations"]["after"].count("\n") == 14
    assert paths["forkop.tiktok_clone.action"]["after"] == "connection"
    assert paths["forkop.tiktok_clone_sub_1.url"]["after"] == "***"
    assert paths["forkop.tiktok_clone_sub_1.header"]["after"] == ["***"] * 7
    assert paths["forkop.tiktok_clone_sub_1.section"]["after"] == "tiktok_clone"
    assert paths["forkop.tiktok_clone_sub_1.tag"]["after"] == "tiktok_clone_sub_1"
    assert paths["forkop.tiktok_clone_urltest_1.section"]["after"] == "tiktok_clone"
    # Секреты не появляются ни в одной строке ответа.
    encoded = json.dumps(result, ensure_ascii=False)
    assert SENTINEL not in encoded and "s.tusi.uk" not in encoded


def test_section_clone_urls_and_headers_never_leak_on_apply() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(
        make_mcp(router),
        "podkop_section_clone",
        {"from_section": "tiktok", "name": "tiktok_clone", "apply": True},
    )
    assert result["applied"] is True
    encoded = json.dumps(result, ensure_ascii=False)
    assert SENTINEL not in encoded and "s.tusi.uk" not in encoded
    assert len(router.applied) == 1


def test_section_clone_skips_empty_domain_list() -> None:
    config = podkop_config()
    config.section("main").options["user_domains"] = []
    router = FakeRouter(profile=make_podkop_profile(), config=config)
    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "main", "name": "main_copy"})
    paths = [change["path"] for change in result["changes"]]
    assert "podkop.main_copy.user_domains" not in paths
    assert result["copied"]["domains"] == 0


def test_section_clone_can_skip_domains_and_children() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(
        make_mcp(router),
        "podkop_section_clone",
        {"from_section": "tiktok", "name": "tiktok_clone", "copy_domains": False, "copy_children": False},
    )
    paths = [change["path"] for change in result["changes"]]
    assert not any(path.endswith((".destinations", ".domain")) for path in paths)
    assert not any("_sub_" in path or "_urltest_" in path for path in paths)
    assert result["copied"] == {
        "domains": 0,
        "community_lists": 2,
        "subscription_url": 0,
        "urltest": 0,
    }


def test_section_clone_options_override_section_options() -> None:
    router = forkop2_router(header=HEADERS)
    result = call(
        make_mcp(router),
        "podkop_section_clone",
        {"from_section": "tiktok", "name": "tiktok_clone", "options": {"enabled": False}},
    )
    paths = {change["path"]: change for change in result["changes"]}
    assert paths["forkop.tiktok_clone.enabled"]["after"] == "0"


def test_section_clone_urltest_name_collision_appends_suffix() -> None:
    config = forkop2_config(header=HEADERS)
    config.sections["tiktok_clone_urltest_1"] = UciSection(
        name="tiktok_clone_urltest_1", type="urltest", options={"section": "main", "name": "tt-tiktok_clone"}
    )
    router = FakeRouter(profile=make_forkop2_profile(), config=config)
    result = call(
        make_mcp(router), "podkop_section_clone", {"from_section": "tiktok", "name": "tiktok_clone"}
    )
    assert result["urltest_renamed"] == [
        {"section": "tiktok_clone_urltest_2", "from": "tt", "to": "tt-2"}
    ]
    assert any(
        change["path"].endswith(".name") and change["after"] == "tt-2" for change in result["changes"]
    )


def test_section_clone_two_sources_with_same_urltest_name_are_unique() -> None:
    router = forkop2_router(header=HEADERS, extra_urltest=True)
    result = call(
        make_mcp(router), "podkop_section_clone", {"from_section": "tiktok", "name": "tiktok_clone"}
    )
    names = [item["to"] for item in result["urltest_renamed"]]
    assert names == ["tt-tiktok_clone", "tt-2"]
    assert len(set(names)) == 2


def test_section_clone_rejects_uci_invalid_name_with_suggestion() -> None:
    """Дефис в имени секции ломает разбор UCI — отклоняем с подсказкой."""

    router = forkop2_router(header=HEADERS)
    response = call(
        make_mcp(router), "podkop_section_clone", {"from_section": "tiktok", "name": "tiktok-clone"}
    )
    assert "__tool_error__" in response
    assert "A-Za-z0-9_" in response["__tool_error__"]
    assert "tiktok_clone" in response["__tool_error__"]


def test_section_clone_name_must_be_free() -> None:
    router = forkop2_router(header=HEADERS)
    response = call(make_mcp(router), "podkop_section_clone", {"from_section": "tiktok", "name": "main"})
    assert "__tool_error__" in response and "уже существует" in response["__tool_error__"]


def test_section_clone_source_must_be_section() -> None:
    router = forkop2_router(header=HEADERS)
    response = call(
        make_mcp(router), "podkop_section_clone", {"from_section": "tiktok_sub_1", "name": "x-clone"}
    )
    assert "__tool_error__" in response and "секция" in response["__tool_error__"]


def test_section_clone_forkop1_domain_option() -> None:
    router = FakeRouter(profile=make_forkop1_profile(), config=forkop1_config())
    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "AI", "name": "AI_copy"})
    paths = {change["path"]: change for change in result["changes"]}
    assert paths["forkop.AI_copy.domain"]["after"] == "chatgpt.com\nopenai.com"
    assert paths["forkop.AI_copy.enabled"]["after"] == "0"
    assert result["copied"]["domains"] == 2
    assert result["copied"]["subscription_url"] == 1
    assert SENTINEL not in json.dumps(result, ensure_ascii=False)


def test_section_clone_podkop_inline_subscription_and_domains() -> None:
    router = FakeRouter(profile=make_podkop_profile(), config=podkop_config())
    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "main", "name": "main_copy"})
    paths = {change["path"]: change for change in result["changes"]}
    assert paths["podkop.main_copy.user_domains"]["after"] == ["one.example", "two.example"]
    assert paths["podkop.main_copy.subscription_url"]["after"] == "***"
    assert result["copied"]["domains"] == 2
    # В Podkop подписка — опция секции, а не child, но она скопирована.
    assert result["copied"]["subscription_url"] == 1
    assert result["inline_subscription"] is True
    assert SENTINEL not in json.dumps(result, ensure_ascii=False)


def test_section_clone_podkop_can_skip_inline_subscription() -> None:
    router = FakeRouter(profile=make_podkop_profile(), config=podkop_config())
    result = call(
        make_mcp(router),
        "podkop_section_clone",
        {"from_section": "main", "name": "main_copy", "copy_children": False},
    )
    paths = [change["path"] for change in result["changes"]]
    assert "podkop.main_copy.subscription_url" not in paths
    assert result["copied"]["subscription_url"] == 0
    assert "inline_subscription" not in result


# --------------------------------------------------------------------------- domain helper


def test_section_domains_normalizes_forkop2_legacy_field() -> None:
    config = forkop2_config()
    config.sections["tiktok"].options["domain"] = "legacy1.example legacy2.example"
    del config.sections["tiktok"].options["destinations"]
    option, storage, value = _section_domains(config.section("tiktok"), make_forkop2_profile())
    assert option == "destinations"
    assert storage == "option_multiline"
    assert value == "legacy1.example\nlegacy2.example"


def test_section_domains_podkop_text_mode() -> None:
    config = podkop_config()
    section = config.section("main")
    section.options["user_domain_list_type"] = "text"
    section.options["user_domains_text"] = "one.example\ntwo.example"
    del section.options["user_domains"]
    option, storage, value = _section_domains(section, make_podkop_profile())
    assert (option, storage, value) == ("user_domains_text", "option_multiline", "one.example\ntwo.example")


def test_plan_section_clone_target_must_not_exist() -> None:
    router = forkop2_router(header=HEADERS)
    with pytest.raises(ConfigError, match="уже существует"):
        _plan_section_clone(router, "tiktok", "tiktok")


def test_mask_value_hides_url_and_header() -> None:
    """Регрессия: маска покрывает url и список header, а не только имя опции."""

    assert SENTINEL not in str(mask_value("url", SUBSCRIPTION_URL))
    assert SENTINEL not in json.dumps(mask_value("header", HEADERS), ensure_ascii=False)


# --------------------------------------------------------------------------- реальные фикстуры


def test_section_clone_uses_real_forkop1_fixture(fixtures_dir: Any) -> None:
    """Forkop 1.x: клон настоящего конфига (fixture) копирует domain и подписку."""

    payload = json.loads((fixtures_dir / "forkop1-uci.json").read_text(encoding="utf-8"))
    config = parse_ubus_uci(payload, "forkop")
    source = config.section("main")
    router = FakeRouter(profile=make_forkop1_profile(), config=config)

    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "main", "name": "main_copy"})

    paths = {change["path"]: change for change in result["changes"]}
    assert paths["forkop.main_copy.domain"]["after"] == source.value("domain")
    assert result["copied"]["domains"] == len(parse_entries(source.value("domain"), "option_text").entries)
    assert result["copied"]["community_lists"] == len(source.list_value("community_lists"))
    assert result["copied"]["subscription_url"] == 1
    assert result["copied"]["urltest"] == 1
    subscription = next(path for path in paths if path.endswith(".url"))
    assert paths[subscription]["after"] == "***"
    assert result["urltest_renamed"][0]["to"] == "тест-main_copy"
    encoded = json.dumps(result, ensure_ascii=False)
    assert "sub.example.com" not in encoded


def test_section_clone_uses_real_podkop_fixture(fixtures_dir: Any) -> None:
    """Podkop: клон настоящего конфига (fixture) сохраняет user_domains как список."""

    text = (fixtures_dir / "podkop-default.uci").read_text(encoding="utf-8")
    config = parse_uci_export(text, "podkop")
    router = FakeRouter(profile=make_podkop_profile(), config=config)

    result = call(make_mcp(router), "podkop_section_clone", {"from_section": "main", "name": "main_copy"})
    paths = {change["path"]: change for change in result["changes"]}
    # В фикстуре user_domains/community_lists закомментированы, но опции секции копируются.
    assert paths["podkop.main_copy.connection_type"]["after"] == "proxy"
    assert paths["podkop.main_copy.proxy_config_type"]["after"] == "url"
    assert result["copied"]["domains"] == 0
    assert "__tool_error__" not in result
