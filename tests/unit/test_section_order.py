"""Порядок секций: разбор файла, перестановка блоков и поле ``order``."""

from __future__ import annotations

from typing import Any

import pytest

from podkop_mcp.errors import ConfigError
from podkop_mcp.section_order import (
    _continuation_quote_state,
    _value_quote_state,
    parse_config_text,
    reorder_config_text,
    top_level_order,
)
from podkop_mcp.uci import parse_uci_export


def _block_texts(text: str) -> list[str]:
    _header, blocks = parse_config_text(text)
    return [block.text for block in blocks]


def test_parse_keeps_multiline_values_in_one_block(forkop2_sections_text: str) -> None:
    _header, blocks = parse_config_text(forkop2_sections_text)
    main = next(block for block in blocks if block.name == "main")
    assert "example.com\nhornet.com" in main.text
    # Следующий блок не «съеден» многострочным значением.
    assert any(block.type == "subscription_url" for block in blocks)


def test_top_level_order_lists_only_sections(forkop2_sections_text: str) -> None:
    assert top_level_order(forkop2_sections_text) == ["exclusion", "main", "tiktok"]


def test_reorder_before_moves_children_with_parent(forkop2_sections_text: str) -> None:
    result = reorder_config_text(forkop2_sections_text, "tiktok", before="main")

    assert result.changed is True
    assert result.old_order == ["exclusion", "main", "tiktok"]
    assert result.new_order == ["exclusion", "tiktok", "main"]
    assert top_level_order(result.text) == result.new_order

    _header, blocks = parse_config_text(result.text)
    # Переезжает только поддерево tiktok: дочерние блоки exclusion остаются на месте.
    assert [block.type for block in blocks] == [
        "settings",
        "section",
        "section",
        "subscription_url",
        "section",
        "subscription_url",
        "urltest",
        "subscription_url",
    ]
    assert [block.name for block in blocks] == [
        "settings",
        "exclusion",
        "tiktok",
        None,
        "main",
        None,
        None,
        None,
    ]
    assert blocks[-1].text == "config subscription_url\n\toption section 'exclusion'\n\toption url 'https://sub.example.com/exclusion'\n"


def test_reorder_position_places_section_last(forkop2_sections_text: str) -> None:
    result = reorder_config_text(forkop2_sections_text, "exclusion", position=3)

    assert result.changed is True
    assert result.new_order == ["main", "tiktok", "exclusion"]
    assert top_level_order(result.text) == result.new_order


def test_reorder_noop_reports_unchanged_and_keeps_text(forkop2_sections_text: str) -> None:
    result = reorder_config_text(forkop2_sections_text, "main", position=2)

    assert result.changed is False
    assert result.old_order == result.new_order
    assert result.text == forkop2_sections_text


def test_reorder_keeps_every_block_byte_identical(forkop2_sections_text: str) -> None:
    original_header, original_blocks = parse_config_text(forkop2_sections_text)
    result = reorder_config_text(forkop2_sections_text, "tiktok", after="exclusion")

    new_header, new_blocks = parse_config_text(result.text)
    assert new_header == original_header
    assert sorted(_collect(original_blocks)) == sorted(_collect(new_blocks))


def _collect(blocks: list[Any]) -> list[str]:
    texts: list[str] = []
    for block in blocks:
        texts.append(block.text)
        texts.extend(_collect(block.children))
    return texts


def test_non_section_blocks_keep_their_slot(forkop2_sections_text: str) -> None:
    result = reorder_config_text(forkop2_sections_text, "exclusion", position=3)

    _header, blocks = parse_config_text(result.text)
    assert blocks[0].type == "settings"
    assert blocks[0].name == "settings"


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"position": 1, "before": "main"},
        {"before": "main", "after": "tiktok"},
    ],
)
def test_requires_exactly_one_selector(forkop2_sections_text: str, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ConfigError, match="ровно один"):
        reorder_config_text(forkop2_sections_text, "tiktok", **kwargs)


def test_unknown_section_is_rejected(forkop2_sections_text: str) -> None:
    with pytest.raises(ConfigError, match="не найдена"):
        reorder_config_text(forkop2_sections_text, "nope", position=1)


def test_unknown_anchor_is_rejected(forkop2_sections_text: str) -> None:
    with pytest.raises(ConfigError, match="не найдена"):
        reorder_config_text(forkop2_sections_text, "tiktok", before="nope")


@pytest.mark.parametrize("position", [0, 4, -1])
def test_position_out_of_range_is_rejected(forkop2_sections_text: str, position: int) -> None:
    with pytest.raises(ConfigError, match="вне диапазона"):
        reorder_config_text(forkop2_sections_text, "tiktok", position=position)


def test_anchor_relative_to_itself_is_rejected(forkop2_sections_text: str) -> None:
    with pytest.raises(ConfigError, match="относительно самой себя"):
        reorder_config_text(forkop2_sections_text, "main", before="main")


# --------------------------------------------------------------------------- order в UciConfig


def test_top_level_order_uses_file_indexes(forkop1_config: Any) -> None:
    """ubus отдаёт ``.index`` — позицию секции в пакете (0-based)."""

    assert forkop1_config.top_level_order() == {
        "AI": 1,
        "youtube": 2,
        "zapret": 3,
        "exclusion": 4,
        "main": 5,
    }


def test_top_level_order_from_export_fallback(forkop2_sections_text: str) -> None:
    config = parse_uci_export(forkop2_sections_text, "forkop")

    assert config.top_level_order() == {"exclusion": 1, "main": 2, "tiktok": 3}


def test_public_dict_exposes_order_for_top_level_sections(forkop1_config: Any) -> None:
    public = forkop1_config.to_public_dict()

    assert public["order_source"] == "config_file"
    assert public["evaluation"] == "first matching section wins"
    assert public["sections"]["main"]["order"] == 5
    assert public["sections"]["AI"]["order"] == 1
    assert "order" not in public["sections"]["@subscription_url[0]"]


def test_comments_and_apostrophes_do_not_break_block_detection() -> None:
    text = (
        "# don't edit by hand\n"
        "package forkop\n\n"
        "config section 'main'\n"
        "\toption label 'it'\\''s'\n"
        "\toption enabled '1'\n\n"
        "config section 'tiktok'\n"
        "\toption enabled '1'\n"
    )

    assert top_level_order(text) == ["main", "tiktok"]
    result = reorder_config_text(text, "tiktok", before="main")
    assert result.new_order == ["tiktok", "main"]
    assert result.text.startswith("# don't edit by hand\npackage forkop\n\n")


def test_top_level_order_podkop(podkop_config: Any) -> None:
    assert podkop_config.top_level_order() == {"main": 1}
    assert podkop_config.to_public_dict()["sections"]["main"]["order"] == 1


def test_anonymous_top_level_section_is_rejected() -> None:
    text = (
        "config section 'a'\n"
        "\toption enabled '1'\n\n"
        "config section\n"
        "\toption enabled '1'\n\n"
        "config section 'b'\n"
        "\toption enabled '1'\n"
    )

    with pytest.raises(ConfigError, match="анонимная"):
        reorder_config_text(text, "b", before="a")


def test_duplicate_section_names_are_rejected() -> None:
    text = (
        "config section 'a'\n\toption enabled '1'\n\n"
        "config section 'a'\n\toption enabled '0'\n\n"
        "config section 'b'\n\toption enabled '1'\n"
    )

    with pytest.raises(ConfigError, match="повторяются"):
        reorder_config_text(text, "b", before="a")


def test_config_without_final_newline_is_rejected() -> None:
    text = "config section 'a'\n\toption enabled '1'\n\nconfig section 'b'\n\toption enabled '1'"

    with pytest.raises(ConfigError, match="переводом строки"):
        reorder_config_text(text, "b", before="a")


@pytest.mark.parametrize(
    "option_line",
    [
        '\toption label "it\'s"',
        "\toption label it's",
        "\toption enabled '1' # don't touch",
    ],
)
def test_apostrophes_outside_single_quoted_values_do_not_break_blocks(option_line: str) -> None:
    text = (
        "config section 'a'\n"
        f"{option_line}\n"
        "\toption enabled '1'\n\n"
        "config section 'b'\n"
        "\toption enabled '1'\n"
    )

    assert top_level_order(text) == ["a", "b"]
    assert reorder_config_text(text, "b", before="a").new_order == ["b", "a"]


def test_top_level_order_falls_back_to_insertion_without_index() -> None:
    from podkop_mcp.uci import parse_ubus_uci

    payload = {
        "b": {".type": "section", "enabled": "1"},
        "a": {".type": "section", "enabled": "1"},
    }
    config = parse_ubus_uci({"values": payload}, "forkop")

    assert config.top_level_order() == {"b": 1, "a": 2}


def test_nested_children_move_with_their_parent() -> None:
    text = (
        "config section 'a'\n\toption enabled '1'\n\n"
        "config section 'b'\n\toption enabled '1'\n\n"
        "config urltest 'auto'\n\toption section 'b'\n\toption name 'auto'\n\n"
        "config link 'l1'\n\toption section 'auto'\n"
    )

    result = reorder_config_text(text, "b", before="a")

    _header, blocks = parse_config_text(result.text)
    assert [block.type for block in blocks] == ["section", "urltest", "link", "section"]
    assert [block.name for block in blocks] == ["b", "auto", "l1", "a"]


def test_multiline_value_with_escaped_apostrophe_keeps_block_boundary() -> None:
    text = (
        "config section 'a'\n"
        "\toption label 'line1\n"
        "it'\\''s\n"
        "config section 'fake'\n"
        "line3'\n\n"
        "config section 'b'\n"
        "\toption enabled '1'\n"
    )

    assert top_level_order(text) == ["a", "b"]
    result = reorder_config_text(text, "b", before="a")
    assert result.new_order == ["b", "a"]


def test_quote_state_understands_shell_escaping() -> None:
    assert _value_quote_state("'it'\\''s'") is False
    assert _value_quote_state("'1' # don't") is False
    assert _value_quote_state('"it\'s"') is False
    assert _continuation_quote_state("it'\\''s") is True
    assert _continuation_quote_state("line3'") is False


def test_mixed_missing_index_uses_parse_order_for_all() -> None:
    from podkop_mcp.uci import parse_ubus_uci

    payload = {
        "settings": {".type": "settings", ".index": 0},
        "b": {".type": "section"},
        "c": {".type": "section", ".index": 1},
        "d": {".type": "section", ".index": 2},
    }
    config = parse_ubus_uci({"values": payload}, "forkop")

    assert config.top_level_order() == {"b": 1, "c": 2, "d": 3}
