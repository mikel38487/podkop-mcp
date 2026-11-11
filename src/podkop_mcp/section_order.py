"""Порядок секций в файле ``/etc/config/<pkg>``.

sing-box проверяет правила по первому совпадению, а порядок правил равен
порядку top-level секций (``config section``) в файле конфигурации. UCI не
умеет переставлять секции, поэтому файл приходится разбирать на блоки и
собирать заново.

Модуль работает с текстом файла и не знает про SSH: это позволяет
проверять перестановку на фикстурах. Разбор намеренно «байтовый»: блоки
переносятся ровно теми строками, которые были прочитаны, поэтому меняется
только их порядок.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import ConfigError

CONFIG_LINE_RE = re.compile(r"^config[ \t]+(?P<type>\S+)(?:[ \t]+(?P<name>.*?))?[ \t]*$")
OPTION_LINE_RE = re.compile(
    r"^[ \t]*(?P<kind>option|list)[ \t]+(?P<key>[A-Za-z0-9_]+)(?:[ \t]+(?P<value>.*?))?[ \t]*$"
)
PARENT_OPTIONS = ("section", "group")
SECTION_TYPE = "section"


def _unquote(value: str | None) -> str | None:
    """Снимает UCI-кавычки с имени/значения (как ``uci export``)."""

    if value is None:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("'\\''", "'")
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1]
    return value


def _quote_state(text: str, index: int, in_quote: bool) -> bool:
    """Состояние одинарной кавычки после разбора части строки.

    Модель повторяет shell-склейку, которой пользуется ``uci export``:
    ``'it'\\''s'`` — это один токен, поэтому закрывающая кавычка, после
    которой идёт ``\\``, не завершает значение. Токен заканчивается только
    когда кавычка закрыта и дальше пробел, комментарий или конец строки.
    """

    while index < len(text):
        char = text[index]
        if in_quote:
            if char == "'":
                in_quote = False
                index += 1
                if index >= len(text) or text[index] in " \t#":
                    return False
                continue
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "'":
            in_quote = True
            index += 1
            continue
        if char in " \t#":
            return False
        index += 1
    return in_quote


def _value_quote_state(value: str | None) -> bool:
    """Незакрыто ли однокавычечное значение в этой строке.

    Отслеживается только значение самой опции и только если оно начинается с
    одинарной кавычки: апостроф в двойных кавычках, без кавычек или в хвостовом
    комментарии не должен «съедать» следующие блоки.
    """

    if value is None:
        return False
    text = value.strip()
    if not text.startswith("'"):
        return False
    return _quote_state(text, 1, True)


def _continuation_quote_state(line: str) -> bool:
    """Осталось ли значение открытым после строки-продолжения.

    Тот же сканер переносит состояние через строки: ``'\\''`` на стыке
    строк не считается закрывающей кавычкой.
    """

    return _quote_state(line, 0, True)


@dataclass
class ConfigBlock:
    """Один блок ``config <type> ['name']`` вместе со своими строками."""

    type: str
    name: str | None
    lines: list[str] = field(default_factory=list)
    children: list[ConfigBlock] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(self.lines)


@dataclass
class ReorderResult:
    """Результат перестановки блоков."""

    text: str
    old_order: list[str]
    new_order: list[str]
    changed: bool


def parse_config_text(text: str) -> tuple[list[str], list[ConfigBlock]]:
    """Делит файл на header (до первого ``config``) и список блоков.

    Строки сохраняются дословно, включая переводы строк; многострочные
    значения в одинарных кавычках не разрывают блок.
    """

    header: list[str] = []
    blocks: list[ConfigBlock] = []
    current: ConfigBlock | None = None
    in_quote = False

    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if not in_quote:
            match = CONFIG_LINE_RE.match(stripped)
            if match:
                current = ConfigBlock(type=match.group("type"), name=_unquote(match.group("name")) or None)
                current.lines = [line]
                blocks.append(current)
                continue
            if current is None:
                header.append(line)
            else:
                current.lines.append(line)
                option = OPTION_LINE_RE.match(stripped)
                if option is not None:
                    in_quote = _value_quote_state(option.group("value"))
            continue
        # Продолжение многострочного значения: границы блоков здесь не ищем.
        if current is None:  # pragma: no cover - защита от повреждённого состояния
            raise ConfigError("Некорректное состояние разбора конфигурации")
        current.lines.append(line)
        in_quote = _continuation_quote_state(line)

    return header, blocks


def _parent_reference(block: ConfigBlock) -> str | None:
    for line in block.lines[1:]:
        match = OPTION_LINE_RE.match(line.rstrip("\r\n"))
        if match and match.group("key") in PARENT_OPTIONS:
            value = _unquote(match.group("value"))
            if value:
                return value
    return None


def _attach_blocks(blocks: list[ConfigBlock]) -> list[ConfigBlock]:
    """Строит дерево «секция → дочерние блоки» и возвращает top-level блоки.

    Дочерним считается блок, у которого ``option section`` (или ``group``)
    указывает на имя другого блока. Вложенность поддерживается рекурсивно,
    например ``section → urltest → link``.
    """

    by_name: dict[str, ConfigBlock] = {}
    for block in blocks:
        if block.name and block.name not in by_name:
            by_name[block.name] = block

    parent_of: dict[int, ConfigBlock] = {}
    for block in blocks:
        if block.type == SECTION_TYPE:
            # Top-level секции никогда не «принадлежат» другой секции.
            continue
        reference = _parent_reference(block)
        if not reference:
            continue
        parent = by_name.get(reference)
        if parent is None or parent is block:
            continue
        seen = {id(block)}
        ancestor: ConfigBlock | None = parent
        while ancestor is not None:
            if id(ancestor) in seen:  # защита от цикла в повреждённом конфиге
                parent = None
                break
            seen.add(id(ancestor))
            ancestor = parent_of.get(id(ancestor))
        if parent is not None:
            parent_of[id(block)] = parent

    top_level: list[ConfigBlock] = []
    for block in blocks:
        parent = parent_of.get(id(block))
        if parent is None:
            top_level.append(block)
        else:
            parent.children.append(block)
    return top_level


def _render(header: list[str], blocks: list[ConfigBlock]) -> str:
    return "".join(header) + "".join(block.text for block in blocks)


def _subtree(block: ConfigBlock) -> list[ConfigBlock]:
    """Блок и все его дочерние блоки в исходном порядке файла."""

    parts = [block]
    for child in block.children:
        parts.extend(_subtree(child))
    return parts


def top_level_order(text: str) -> list[str]:
    """Имена top-level секций в порядке файла (первое совпадение выигрывает)."""

    _header, blocks = parse_config_text(text)
    top_level = _attach_blocks(blocks)
    return [block.name for block in top_level if block.type == SECTION_TYPE and block.name]


def compute_new_order(
    order: list[str],
    name: str,
    *,
    position: int | None = None,
    before: str | None = None,
    after: str | None = None,
) -> list[str]:
    """Считает новый порядок; проверяет ровно один селектор и его значение."""

    selected = [label for label, value in (("position", position), ("before", before), ("after", after)) if value is not None]
    if len(selected) != 1:
        raise ConfigError("Укажите ровно один из position, before, after")
    if name not in order:
        known = ", ".join(order) or "нет"
        raise ConfigError(f"Секция {name!r} не найдена среди top-level секций. Есть: {known}")

    if position is not None:
        if isinstance(position, bool) or not isinstance(position, int):
            raise ConfigError(f"position должен быть целым числом, получено {position!r}")
        if position < 1 or position > len(order):
            raise ConfigError(f"position вне диапазона 1..{len(order)}: {position}")
        new_order = [item for item in order if item != name]
        new_order.insert(position - 1, name)
        return new_order

    anchor = before if before is not None else after
    assert anchor is not None
    if anchor not in order:
        known = ", ".join(order) or "нет"
        raise ConfigError(f"Секция {anchor!r} не найдена среди top-level секций. Есть: {known}")
    if anchor == name:
        raise ConfigError(f"Нельзя переставить секцию {name!r} относительно самой себя")
    new_order = [item for item in order if item != name]
    index = new_order.index(anchor)
    new_order.insert(index if before is not None else index + 1, name)
    return new_order


def reorder_config_text(
    text: str,
    name: str,
    *,
    position: int | None = None,
    before: str | None = None,
    after: str | None = None,
) -> ReorderResult:
    """Переставляет top-level секцию вместе с её дочерними блоками.

    Переносится только поддерево целевой секции; блоки остальных секций
    остаются на своих местах, поэтому анонимные имена ``@type[N]`` у них не
    меняются.
    """

    header, blocks = parse_config_text(text)
    if text and not text.endswith("\n"):
        raise ConfigError(
            "Файл конфигурации не заканчивается переводом строки: перестановка отменена, "
            "чтобы не склеить соседние блоки."
        )
    original_texts = sorted(block.text for block in blocks)
    top_level = _attach_blocks(blocks)
    anonymous = [block for block in top_level if block.type == SECTION_TYPE and not block.name]
    if anonymous:
        raise ConfigError(
            "В конфиге есть анонимная top-level секция (config section без имени): "
            "перестановка по именам невозможна. Назовите секции через uci и повторите."
        )
    old_order = [block.name for block in top_level if block.type == SECTION_TYPE and block.name]
    if len(old_order) != len(set(old_order)):
        raise ConfigError("В конфиге повторяются имена top-level секций: перестановка неоднозначна")
    new_order = compute_new_order(old_order, name, position=position, before=before, after=after)
    if new_order == old_order:
        return ReorderResult(text=text, old_order=old_order, new_order=new_order, changed=False)

    by_name = {block.name: block for block in top_level if block.type == SECTION_TYPE and block.name}
    target = by_name[name]
    subtree = _subtree(target)
    subtree_ids = {id(block) for block in subtree}
    remaining = [block for block in blocks if id(block) not in subtree_ids]

    index = new_order.index(name)
    if index + 1 < len(new_order):
        anchor = by_name[new_order[index + 1]]
        insert_at = remaining.index(anchor)
    else:
        insert_at = len(remaining)
    new_text = _render(header, [*remaining[:insert_at], *subtree, *remaining[insert_at:]])

    # Обязательная проверка: изменился только порядок блоков.
    new_header, new_blocks = parse_config_text(new_text)
    if new_header != header or sorted(block.text for block in new_blocks) != original_texts:
        raise ConfigError("Внутренняя ошибка: перестановка изменила содержимое конфига; файл не тронут")
    if top_level_order(new_text) != new_order:
        raise ConfigError("Внутренняя ошибка: порядок после перестановки не совпал с ожидаемым; файл не тронут")

    return ReorderResult(text=new_text, old_order=old_order, new_order=new_order, changed=True)
