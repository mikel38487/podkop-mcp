"""Инструменты управления секциями."""

from __future__ import annotations

import re
from typing import Any

from mcp.server import MCPServer

from ..domains_core import parse_entries, summarize_entries
from ..errors import ConfigError, SafetyError
from ..redaction import mask_value
from ..section_order import reorder_config_text, top_level_order
from ..services import Services
from ..uci import UciSection, split_words
from .common import config_snapshot, guard, preview_or_apply, router_for, section_enabled
from .connections import (
    SUBSCRIPTION_CHILD_TYPE,
    copy_subscription_child,
    first_free_subscription_name,
)

CHILD_TYPES = (
    "subscription_url",
    "urltest",
    "connection_link",
    "tunnel",
    "tunnel_peer",
    "interface",
    "link",
    "json",
    "section_interface",
    "fallback_group",
)
FORKOP2_ACTIONS = {"connection", "dns"}
FORKOP2_TUNNEL_KINDS = {
    "warp",
    "wireguard",
    "amneziawg",
    "tailscale",
    "openvpn-client",
    "openconnect",
    "json",
}
FORKOP2_CHILD_TYPES = {"urltest", "fallback_group", "link", "interface", "json", "tunnel_peer"}
CHILD_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
# UCI допускает в именах секций/опций только [A-Za-z0-9_]: дефис ломает
# разбор всего /etc/config/forkop, поэтому имя проверяется до записи.
SECTION_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
# Опции, где бэкенды хранят домены. Копируются отдельно: имя поля зависит от схемы.
DOMAIN_OPTIONS = {"destinations", "domain", "user_domains", "user_domains_text", "domain_list"}


def _validate_child_name(name: str) -> str:
    value = name.strip()
    if not CHILD_NAME_RE.fullmatch(value):
        raise ConfigError("Имя дочерней секции: только A-Za-z0-9_- (1..32 символа)")
    return value


def _section_summary(router: Any, name: str, section: Any, order: int | None = None) -> dict[str, Any]:
    profile = router.profile
    try:
        domain_data = router.read_domains(name)
        domain_option = domain_data["option"]
        domain_entries = domain_data["entries"]
        domain_invalid = domain_data["invalid"]
    except Exception as exc:  # секция с конфликтом полей не должна ломать весь список
        domain_option = profile.domain_option
        domain_entries = []
        domain_invalid = [f"{type(exc).__name__}: {exc}"]
    config = router.config()
    children = {
        child_type: len(config.children(child_type, name))
        for child_type in CHILD_TYPES
        if config.children(child_type, name)
    }
    if "enabled" in section.options or profile.kind != "podkop":
        enabled = section_enabled(section.options)
    else:
        # В Podkop 0.7.x у обычной секции нет option enabled: она активна,
        # пока не выключена/удалена.
        enabled = True
    return {
        "name": name,
        "order": order,
        "type": section.type,
        "label": section.value("label") or name,
        "action": section.value("action") or section.value("connection_type") or "",
        "enabled": enabled,
        "domain_option": domain_option,
        "domain_count": len(domain_entries),
        "domains": summarize_entries(domain_entries),
        "domain_errors": domain_invalid,
        "community_lists": section.list_value("community_lists"),
        "children": children,
        "options_count": len(section.options),
    }


def _section_domains(section: UciSection, profile: Any) -> tuple[str, str, Any]:
    """Возвращает ``(опция, storage, значение)`` доменов по схеме бэкенда.

    ``storage`` — в терминах :mod:`podkop_mcp.domains_core`: ``list``,
    ``option_text`` или ``option_multiline``. Для Forkop 2.x это
    ``destinations``, для Forkop 1.x — ``domain``, для Podkop — ``user_domains``
    (или текстовое/legacy-поле, если секция реально использует его).
    """

    if profile.schema == "forkop2":
        value = section.value("destinations")
        if value is None and section.value("domain") is not None:
            # Legacy-данные Forkop 2.x: переносим в актуальное поле.
            value = "\n".join(split_words(section.value("domain")))
        elif isinstance(value, list):
            value = "\n".join(str(item) for item in value)
        return "destinations", "option_multiline", value
    if profile.schema == "forkop1":
        value = section.value("domain")
        if value is None and section.value("destinations") is not None:
            value = " ".join(split_words(section.value("destinations")))
        elif isinstance(value, list):
            value = " ".join(str(item) for item in value)
        return "domain", "option_text", value
    list_type = str(section.value("user_domain_list_type") or "").strip()
    if list_type == "text" or (
        section.value("user_domains") is None and section.value("user_domains_text") is not None
    ):
        return "user_domains_text", "option_multiline", section.value("user_domains_text")
    if section.value("user_domains") is None and section.value("domain_list") is not None:
        return "domain_list", "list", section.value("domain_list")
    return "user_domains", "list", section.value("user_domains")


def _unique_urltest_name(old_name: str, new_section: str, taken: set[str]) -> str:
    """Уникальное имя urltest: ``{old}-{new_section}`` или ``{old}-2``/``-3``.

    Две группы с одинаковым ``name`` sing-box не примет, поэтому имя в клоне
    всегда производное, а не исходное.
    """

    base = f"{old_name}-{new_section}"
    if base not in taken:
        return base
    n = 2
    while f"{old_name}-{n}" in taken:
        n += 1
    return f"{old_name}-{n}"


def _first_free_urltest_section(section: str, taken: set[str]) -> str:
    """Имя UCI-секции для urltest-ребёнка клона."""

    n = 1
    while f"{section}_urltest_{n}" in taken:
        n += 1
    return f"{section}_urltest_{n}"


def _plan_section_clone(
    router: Any,
    from_section: str,
    name: str,
    *,
    copy_domains: bool = True,
    copy_children: bool = True,
    options: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """План клонирования секции; возвращает builder и сводку для ответа.

    url и header подписок копируются на роутере и в сводку не попадают:
    наружу уходят только имена и количество скопированного.
    """

    config = router.config()
    profile = router.profile
    source = config.section(from_section)
    if source.type != "section":
        raise ConfigError(f"{from_section!r} — не топ-уровневая секция")
    target = name.strip()
    if not target or target == "settings":
        raise SafetyError("Недопустимое имя секции")
    if target in config.sections:
        raise ConfigError(f"Секция {target!r} уже существует")
    if not SECTION_NAME_RE.fullmatch(target):
        suggestion = re.sub(r"[^A-Za-z0-9_]+", "_", target).strip("_")
        hint = f" Например, {suggestion!r}." if suggestion else ""
        raise ConfigError(
            "Имя секции: UCI принимает только A-Za-z0-9_ (дефис и другие символы "
            f"ломают разбор конфига).{hint}"
        )

    builder = router.builder("section-clone")
    builder.mask_fully("url", "header", "subscription_url")
    # Новая секция добавляется в конец файла: порядок секций — отдельный issue.
    builder.create_section(target, "section")
    summary: dict[str, Any] = {
        "cloned_from": source.name,
        "section": target,
        "copied": {"domains": 0, "community_lists": 0, "subscription_url": 0, "urltest": 0},
        "urltest_renamed": [],
    }

    inline_subscription = False
    for key, value in source.options.items():
        if key.startswith("."):
            continue
        if key in DOMAIN_OPTIONS:
            continue
        if not copy_children and profile.schema == "podkop" and key in {"subscription_url", "header"}:
            # В Podkop подписка живёт inline в секции; copy_children=false
            # означает «клонировать секцию без подключений».
            continue
        if key == "subscription_url" and value:
            inline_subscription = True
        _set_section_option(builder, target, key, value)
    summary["copied"]["community_lists"] = len(source.list_value("community_lists"))
    if inline_subscription:
        # В Podkop подписка — опция секции, а не child, но скопирована она та же.
        summary["copied"]["subscription_url"] = 1
        summary["inline_subscription"] = True

    if copy_domains:
        option, storage, value = _section_domains(source, profile)
        if isinstance(value, list):
            has_domains = bool(value)
        else:
            has_domains = value is not None and str(value).strip() != ""
        if has_domains:
            if storage == "list":
                items = [str(item) for item in value] if isinstance(value, list) else [str(value)]
                builder.set_list(target, option, items)
            else:
                builder.set_option(target, option, str(value))
            summary["copied"]["domains"] = len(parse_entries(value, storage).entries)

    for key, value in (options or {}).items():
        _set_section_option(builder, target, key, value)

    if copy_children:
        taken = set(config.sections) | {item.name for item in config.sections.values()}
        urltest_taken = {
            str(section.value("name") or "")
            for section in config.sections_of_type("urltest")
            if str(section.value("name") or "")
        }
        for child in config.children(SUBSCRIPTION_CHILD_TYPE, source.name):
            child_name = first_free_subscription_name(target, taken)
            taken.add(child_name)
            builder.create_section(child_name, SUBSCRIPTION_CHILD_TYPE)
            copied = copy_subscription_child(builder, child_name, target, child)
            if "url" not in copied:
                builder.warnings.append(
                    f"У подписки {child.name!r} нет url: в клоне только section и tag"
                )
            summary["copied"]["subscription_url"] += 1
        for child in config.children("urltest", source.name):
            child_name = _first_free_urltest_section(target, taken)
            taken.add(child_name)
            builder.create_section(child_name, "urltest")
            old_name = str(child.value("name") or "")
            for key, value in child.options.items():
                if key.startswith(".") or key in {"section", "name"}:
                    continue
                _set_section_option(builder, child_name, key, value)
            builder.set_option(child_name, "section", target)
            if old_name:
                new_name = _unique_urltest_name(old_name, target, urltest_taken)
                urltest_taken.add(new_name)
                builder.set_option(child_name, "name", new_name)
                summary["urltest_renamed"].append(
                    {"section": child_name, "from": old_name, "to": new_name}
                )
            summary["copied"]["urltest"] += 1

    return builder, summary


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool()
    @guard
    def podkop_sections_list(
        target: str | None = None,
        include_children: bool = False,
        reveal_secrets: bool = False,
    ) -> dict[str, Any]:
        """List routing sections with action, enabled flag, domain counts and lists.

        This is the fastest overview of what Forkop/Podkop is doing. Child UCI
        sections (subscriptions, URLTest groups, links) are counted; set
        include_children=true to return them too. Each section carries ``order``
        (its 1-based position in the config file): sing-box evaluates rules from
        top to bottom and the first matching section wins.
        """

        router = router_for(services, target)
        config = router.config()
        order = config.top_level_order()
        sections = [
            _section_summary(router, section.name, section, order.get(section.name))
            for section in config.top_sections()
        ]
        result: dict[str, Any] = {
            "target": router.name,
            "backend": router.profile.public_dict(),
            "sections": sections,
            "count": len(sections),
            **config_snapshot(config),
            "order_source": "config_file",
            "evaluation": "first matching section wins",
        }
        if include_children:
            children: dict[str, Any] = {}
            for section in config.sections.values():
                for child_type in CHILD_TYPES:
                    if section.type != child_type:
                        continue
                    parent = str(section.value("section") or section.value("group") or "")
                    item = section.to_dict()
                    if not reveal_secrets:
                        item = {key: mask_value(key, value) for key, value in item.items()}
                    children.setdefault(parent, []).append(item)
            result["children"] = children
        return result

    @mcp.tool()
    @guard
    def podkop_section_get(
        section: str,
        target: str | None = None,
        reveal_secrets: bool = False,
        include_children: bool = True,
    ) -> dict[str, Any]:
        """Return all options of one section plus its child items."""

        router = router_for(services, target)
        config = router.config()
        section_obj = config.section(section)
        options = section_obj.to_dict()
        if not reveal_secrets:
            options = {key: mask_value(key, value) for key, value in options.items()}
        children: dict[str, list[dict[str, Any]]] = {}
        if include_children:
            for child_type in CHILD_TYPES:
                items = []
                for child in config.children(child_type, section):
                    data = child.to_dict()
                    if not reveal_secrets:
                        data = {key: mask_value(key, value) for key, value in data.items()}
                    items.append(data)
                if items:
                    children[child_type] = items
        return {
            "target": router.name,
            "section": section,
            "order": config.top_level_order().get(section_obj.name),
            "order_source": "config_file",
            "evaluation": "first matching section wins",
            "options": options,
            "children": children,
            "domains": router.read_domains(section),
            **config_snapshot(config),
        }

    @mcp.tool()
    @guard
    def podkop_section_clone(
        from_section: str,
        name: str,
        copy_domains: bool = True,
        copy_children: bool = True,
        options: dict[str, Any] | None = None,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Clone a routing section, copying its subscriptions on the router.

        The new section gets the options of ``from_section``, its domains in the
        backend storage (``destinations``/``domain``/``user_domains``) and, with
        ``copy_children=true``, its ``subscription_url`` and ``urltest``
        children. Subscription ``url`` and ``header`` are copied server-side and
        never returned: the response only counts what was copied. URLTest group
        names are made unique and reported. The clone is appended at the end of
        the file. Dry-run by default.
        """

        router = router_for(services, target)
        builder, summary = _plan_section_clone(
            router,
            from_section,
            name,
            copy_domains=copy_domains,
            copy_children=copy_children,
            options=options,
        )
        result = preview_or_apply(router, builder.build(), apply)
        result.update(summary)
        return result

    @mcp.tool()
    @guard
    def podkop_section_create(
        name: str,
        action: str = "connection",
        options: dict[str, Any] | None = None,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Create a new routing section. Dry-run by default.

        Minimal defaults are backend-specific: Forkop gets enabled=1 and the
        requested action; Podkop gets connection_type=proxy. For zapret2 on
        Forkop 1.x you must pass nfqws2_opt in options, otherwise the generated
        config will be rejected by the core.
        """

        router = router_for(services, target)
        profile = router.profile
        normalized_name = name.strip()
        if not normalized_name or normalized_name == "settings":
            raise SafetyError("Недопустимое имя секции")
        if profile.schema == "forkop2" and action not in FORKOP2_ACTIONS:
            raise ConfigError(
                f"Forkop 2.0 поддерживает action={sorted(FORKOP2_ACTIONS)}, получено {action!r}"
            )
        builder = router.builder("section-create")
        builder.create_section(normalized_name, "section")
        builder.set_option(normalized_name, "enabled", "1")
        if profile.schema in {"forkop1", "forkop2"}:
            builder.set_option(normalized_name, "action", action)
        if profile.schema == "forkop2" and "destinations" not in (options or {}):
            builder.set_option(normalized_name, "destinations", "")
        if profile.schema == "forkop1" and "domain" not in (options or {}):
            builder.set_option(normalized_name, "domain", "")
        if profile.schema == "podkop":
            builder.set_option(normalized_name, "connection_type", "proxy")
            builder.set_option(normalized_name, "proxy_config_type", "url")
            builder.set_option(normalized_name, "user_domain_list_type", "dynamic")

        for key, value in (options or {}).items():
            _set_section_option(builder, normalized_name, key, value)
        if profile.schema == "forkop1" and action == "zapret2" and "nfqws2_opt" not in (options or {}):
            builder.warnings.append(
                "Для action=zapret2 нужен nfqws2_opt: без стратегии Forkop не сможет запустить nfqws2."
            )
        if action == "connection" and not any(
            key in (options or {})
            for key in ("proxy_string", "subscription_url", "interface", "outbound_json", "selector_proxy_links", "urltest_proxy_links")
        ):
            builder.warnings.append(
                "Секция connection создана без источника подключения. "
                "Добавьте подписку/ссылку/интерфейс, иначе reload может отклонить конфиг."
            )
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_tunnel_create(
        section: str,
        name: str,
        kind: str,
        label: str | None = None,
        options: dict[str, Any] | None = None,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Create a Forkop 2.x tunnel child (WARP/WireGuard/OpenVPN/...). Dry-run by default.

        ``kind`` is one of warp, wireguard, amneziawg, tailscale,
        openvpn-client, openconnect, json. Extra backend options are passed
        through; secrets in preview are masked.
        """

        router = router_for(services, target)
        profile = router.profile
        if profile.schema not in {"forkop1", "forkop2"}:
            raise ConfigError("Туннели поддерживаются только Forkop")
        if profile.schema == "forkop2" and kind not in FORKOP2_TUNNEL_KINDS:
            raise ConfigError(f"Неизвестный kind туннеля: {kind!r}")
        config = router.config()
        config.section(section)
        child = _validate_child_name(name)
        payload = dict(options or {})
        for reserved in ("section", "kind", "name", "label"):
            payload.pop(reserved, None)
        detour = payload.get("detour_section")
        if detour and detour not in config.sections:
            raise ConfigError(f"detour_section {detour!r} не существует")
        builder = router.builder("tunnel-create")
        builder.create_section(child, "tunnel")
        builder.set_option(child, "section", section)
        builder.set_option(child, "name", label or name)
        builder.set_option(child, "kind", kind)
        for key, value in payload.items():
            _set_section_option(builder, child, key, value)
        if kind == "warp" and not any(key.startswith("warp_profile_") for key in payload):
            builder.warnings.append(
                "Для kind=warp нет warp_profile_*: профиль можно получить через generate_warp_profile."
            )
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_child_create(
        section: str,
        child_type: str,
        name: str,
        label: str | None = None,
        options: dict[str, Any] | None = None,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Create a generic Forkop 2.x child (urltest/fallback_group/link/interface/json/tunnel_peer).

        This is a low-level escape hatch for new 2.0 entities; domain tools and
        podkop_subscription_add remain the safe high-level paths. Dry-run by default.
        """

        router = router_for(services, target)
        profile = router.profile
        if profile.schema not in {"forkop1", "forkop2"}:
            raise ConfigError("Дочерние секции поддерживаются только Forkop")
        if child_type not in FORKOP2_CHILD_TYPES:
            raise ConfigError(
                f"child_type должен быть одним из {sorted(FORKOP2_CHILD_TYPES)}; "
                "для tunnel используйте podkop_tunnel_create, для subscription_url — podkop_subscription_add"
            )
        config = router.config()
        config.section(section)
        child = _validate_child_name(name)
        payload = dict(options or {})
        for reserved in ("section", "kind", "name", "label"):
            payload.pop(reserved, None)
        builder = router.builder("child-create")
        builder.create_section(child, child_type)
        builder.set_option(child, "section", section)
        if label:
            builder.set_option(child, "name", label)
        for key, value in payload.items():
            _set_section_option(builder, child, key, value)
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_section_update(
        section: str,
        options: dict[str, Any],
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Update selected options of a section (partial update). Dry-run by default.

        Use podkop_domains_add/remove for domain lists: this tool writes raw
        values but does not normalize domain syntax.
        """

        router = router_for(services, target)
        if not options:
            raise ConfigError("options пуст")
        profile = router.profile
        if profile.schema == "forkop2" and "action" in options and str(options["action"]) not in FORKOP2_ACTIONS:
            raise ConfigError(
                f"Forkop 2.0 поддерживает action={sorted(FORKOP2_ACTIONS)}, получено {options['action']!r}"
            )
        router.config().section(section)
        builder = router.builder("section-update")
        for key, value in options.items():
            _set_section_option(builder, section, key, value)
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_section_delete(
        section: str,
        target: str | None = None,
        cascade: bool = True,
        allow_main: bool = False,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Delete a section. Child items are deleted when cascade=true.

        Deleting the main section is refused unless allow_main=true; it is
        usually a configuration error. Dry-run by default.
        """

        router = router_for(services, target)
        if section == "main" and not allow_main:
            raise SafetyError("Удаление секции main запрещено без allow_main=true")
        config = router.config()
        config.section(section)
        builder = router.builder("section-delete")
        if cascade:
            for child_type in CHILD_TYPES:
                for child in config.children(child_type, section):
                    builder.delete_section(child.name)
        builder.delete_section(section)
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_section_enable(
        section: str,
        enabled: bool,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Enable or disable a section without deleting it."""

        router = router_for(services, target)
        router.config().section(section)
        builder = router.builder("section-enable")
        builder.set_option(section, "enabled", "1" if enabled else "0")
        return preview_or_apply(router, builder.build(), apply)

    @mcp.tool()
    @guard
    def podkop_section_reorder(
        name: str,
        position: int | None = None,
        before: str | None = None,
        after: str | None = None,
        target: str | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Move a top-level section to an explicit position in the config file.

        sing-box matches rules from top to bottom and the first matching section
        wins, so the order of ``config section`` blocks in ``/etc/config/<pkg>``
        decides which section catches a domain. Pass exactly one selector:
        ``position`` (1-based final position), ``before`` or ``after`` (name of
        another top-level section). Dry-run by default and returns
        ``old_order``/``new_order``/``changed``; ``apply=true`` creates a backup,
        rewrites the file atomically, reloads the service and restores the backup
        if reload or verification fails. Child blocks move with their parent and
        every ``config`` block stays byte-identical.
        """

        router = router_for(services, target)
        profile = router.profile
        config = router.config()
        resolved = config.resolve_section_name(name.strip())
        try:
            section_obj = config.section(resolved)
        except ConfigError:
            # Кеш мог устареть: окончательно проверяем имя по тексту файла.
            section_obj = None
        if section_obj is not None and section_obj.type != "section":
            raise ConfigError(
                f"{resolved!r} — не top-level секция ({section_obj.type}): "
                "переставлять можно только config section"
            )
        if before is not None:
            before = config.resolve_section_name(before.strip())
        if after is not None:
            after = config.resolve_section_name(after.strip())

        text = router.read_config_text()
        result = reorder_config_text(text, resolved, position=position, before=before, after=after)
        base: dict[str, Any] = {
            "target": router.name,
            "package": profile.package,
            "section": resolved,
            "old_order": result.old_order,
            "new_order": result.new_order,
            "changed": result.changed,
            "uci_export_order": top_level_order(result.text),
            "order_source": "config_file",
            "evaluation": "first matching section wins",
        }
        if not result.changed:
            return {
                **base,
                "applied": False,
                "dry_run": not apply,
                "hint": "Порядок уже совпадает: файл не изменён.",
            }
        if not apply:
            return {
                **base,
                "applied": False,
                "dry_run": True,
                "hint": (
                    "Изменения не применены. Повторите вызов с apply=true, чтобы переписать "
                    "конфиг, перезагрузить сервис и создать бэкап."
                ),
            }
        applied = router.apply_config_text(
            text,
            result.text,
            reason="section-reorder",
            expected_order=result.new_order,
        )
        return {**base, "applied": True, "dry_run": False, **applied}


def _set_section_option(builder: Any, section: str, key: str, value: Any) -> None:
    if isinstance(value, bool):
        builder.set_option(section, key, "1" if value else "0")
    elif isinstance(value, list):
        builder.set_list(section, key, [str(item) for item in value])
    elif value is None:
        builder.delete_option(section, key)
    else:
        builder.set_option(section, key, str(value))
