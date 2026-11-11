"""Внешняя правка конфига в эмуляторе OpenWrt: следующее чтение её видит.

Проверяется то, что не проверить фейками: настоящий ``uci commit`` меняет
файл ``/etc/config/forkop``, отпечаток файла меняется вместе с ним, и кэш
конфига перечитывается без перезапуска процесса и без ``podkop_doctor``.
"""

from __future__ import annotations

import pytest

from podkop_mcp.router import Router

pytestmark = pytest.mark.docker


def test_out_of_band_uci_change_is_visible_on_next_read(emu, emu_router: Router) -> None:
    first = emu_router.config()
    assert "mcp_external" not in first.sections
    assert first.revision
    assert first.stale is False

    # Правка мимо MCP: обычный uci в прямой сессии, как по SSH руками.
    # Прямые вызовы Router.config() вне tool call проверяют отпечаток каждый раз.
    emu.run_argv("uci", ["set", "forkop.mcp_external=section"], check=True)
    emu.run_argv("uci", ["set", "forkop.mcp_external.enabled=1"], check=True)
    emu.run_argv("uci", ["commit", "forkop"], check=True)

    refreshed = emu_router.config()

    assert "mcp_external" in refreshed.sections
    assert refreshed.revision != first.revision
    assert refreshed.stale is False
    assert refreshed.warning is None


def test_missing_config_file_marks_cached_snapshot_stale(emu, emu_router: Router) -> None:
    cached = emu_router.config()
    assert cached.revision
    emu.run("rm -f /etc/config/forkop", check=True)

    stale = emu_router.config()

    assert stale.stale is True
    assert stale.revision == cached.revision
    assert "main" in stale.sections
    assert "/etc/config/forkop" in stale.warning
