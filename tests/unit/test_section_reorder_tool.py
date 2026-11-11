"""``podkop_section_reorder``: полный путь через Router, MCP и гейты безопасности."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from typing import Any

import pytest
from fakes import FakeSession, fail, json_ok, make_forkop2_profile, ok
from mcp.server import MCPServer

from podkop_mcp.config import Settings, TargetConfig
from podkop_mcp.errors import BackendError, RemoteCommandError, SSHError
from podkop_mcp.router import Router
from podkop_mcp.section_order import reorder_config_text, top_level_order
from podkop_mcp.tools import config as config_mod
from podkop_mcp.tools import sections as sections_mod


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RouterSession(FakeSession):
    """Фейковая SSH-сессия с состоянием файла ``/etc/config/forkop``."""

    def __init__(
        self,
        text: str,
        *,
        path: str = "/etc/config/forkop",
        uci_changes: str = "",
        reload_ok: bool = True,
        truncate_cat: bool = False,
        write_failure: str = "",
        delta_on_write: bool = False,
        status_running: int | None = 1,
        uci_changes_fails: bool = False,
        mutate_after_write: bool = False,
    ) -> None:
        super().__init__(strict=False)
        self.path = path
        self.text = text
        self.original_text = text
        self.uci_changes = uci_changes
        self.reload_ok = reload_ok
        self.truncate_cat = truncate_cat
        # "after_mv" — запись прошла, но SSH оборвался; "before" — файл не изменён;
        # "rollback" — падает только повторная запись (откат).
        self.write_failure = write_failure
        self.delta_on_write = delta_on_write
        self.status_running = status_running
        self.uci_changes_fails = uci_changes_fails
        self.mutate_after_write = mutate_after_write
        self._mutated = False
        self.write_scripts: list[str] = []

    def run(self, script: str, *, timeout: float | None = None, check: bool = False) -> Any:
        self._record("run", script, timeout, check)
        payload = self._payload(script)
        if check and not payload.ok:
            raise RemoteCommandError(
                f"Команда завершилась с кодом {payload.exit_code}: {payload.tail()}",
                exit_code=payload.exit_code,
                stdout=payload.stdout,
                stderr=payload.stderr,
            )
        return payload

    def _payload(self, script: str) -> Any:
        if "mktemp" in script and "printf '%s'" in script:
            self.write_scripts.append(script)
            start = script.index("printf '%s' ") + len("printf '%s' ")
            end = script.index(' > "$tmp"', start)
            content = shlex.split(script[start:end])[0]
            # Эмулируем встроенный в скрипт гейт uci changes.
            if "uci changes" in script:
                if self.uci_changes_fails:
                    return fail("uci: not found", exit_code=4)
                if self.delta_on_write or self.uci_changes:
                    return fail("uci changes is not empty", exit_code=3)
            if self.write_failure == "before":
                return fail("permission denied", exit_code=1)
            if self.write_failure == "rollback" and len(self.write_scripts) > 1:
                return fail("connection dropped", exit_code=255)
            # Эмулируем sha256-гейты: файл должен быть тем же, что ожидает скрипт.
            expected_target = self._expected_hash(script, 'sha256sum "$target"')
            if expected_target is not None and expected_target != _sha256(self.text):
                return fail("original hash mismatch", exit_code=1)
            expected_tmp = self._expected_hash(script, 'sha256sum "$tmp"')
            if expected_tmp is not None and expected_tmp != _sha256(content):
                return fail("new hash mismatch", exit_code=1)
            self.text = content
            if self.write_failure == "after_mv":
                raise SSHError("SSH connection lost after mv")
            return ok("")
        if script.startswith("cat ") and self.path in script:
            if self.mutate_after_write and self.write_scripts and not self._mutated:
                self.text += "\n# external edit\n"
                self._mutated = True
            return ok(self.text[: -10] if self.truncate_cat else self.text)
        if script.startswith("wc -c <"):
            return ok(str(len(self.text.encode("utf-8"))))
        if "uci changes" in script:
            return ok(self.uci_changes)
        if f"/etc/init.d/{self.path.rsplit('/', 1)[-1]} reload" in script:
            return ok("") if self.reload_ok else fail("reload failed")
        if "cp -f" in script and "uci commit" in script:
            self.text = self.original_text
            return ok("")
        if script.startswith("uci export"):
            return ok(self.text)
        return ok("")

    @staticmethod
    def _expected_hash(script: str, marker: str) -> str | None:
        for line in script.splitlines():
            if marker in line:
                match = re.search(r"'([0-9a-f]{64})'", line)
                if match:
                    return match.group(1)
        return None

    def run_argv(
        self,
        program: str,
        args: Any,
        *,
        timeout: float | None = None,
        check: bool = False,
    ) -> Any:
        text = " ".join([program, *[str(arg) for arg in args]])
        self._record("argv", text, timeout, check, [str(arg) for arg in args])
        if text.endswith("get_status"):
            if self.status_running is None:
                return fail("status unavailable")
            return json_ok({"running": self.status_running, "status": "running"})
        if text.endswith("check_sing_box"):
            return json_ok({"sing_box_installed": 1})
        return ok("")


class RouterServices:
    """``Services``-совместимая обёртка вокруг настоящего Router."""

    def __init__(self, router: Router) -> None:
        self._router = router

    def require_targets(self) -> None:
        return None

    def router(self, name: str | None = None) -> Router:
        return self._router


def make_router(text: str, **session_kwargs: Any) -> Router:
    session = RouterSession(text, **session_kwargs)
    target = TargetConfig(name="router", host="127.0.0.1", port=1)
    settings = Settings(backup_dir="/tmp/podkop-mcp-backups", profile_ttl=0)
    router = Router(session, target, settings, name="router")
    router._profile = make_forkop2_profile()
    return router


def make_mcp(router: Router) -> MCPServer:
    mcp = MCPServer("test")
    services = RouterServices(router)  # type: ignore[arg-type]
    sections_mod.register(mcp, services)  # type: ignore[arg-type]
    config_mod.register(mcp, services)  # type: ignore[arg-type]
    return mcp


def call(mcp: MCPServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async def _run() -> Any:
        try:
            return await mcp.call_tool(name, args)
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


def _tool_error(result: dict[str, Any]) -> str:
    assert "__tool_error__" in result, result
    return result["__tool_error__"]


def test_dry_run_reports_orders_and_writes_nothing(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(make_mcp(router), "podkop_section_reorder", {"name": "tiktok", "before": "main"})

    assert result["old_order"] == ["exclusion", "main", "tiktok"]
    assert result["new_order"] == ["exclusion", "tiktok", "main"]
    assert result["changed"] is True
    assert result["applied"] is False
    assert result["dry_run"] is True
    assert result["uci_export_order"] == result["new_order"]
    assert result["order_source"] == "config_file"
    assert router.session.write_scripts == []  # type: ignore[attr-defined]
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


def test_apply_rewrites_file_atomically_and_reports_backup(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert result["applied"] is True
    assert result["dry_run"] is False
    assert result["backup_id"]
    assert result["new_order"] == ["exclusion", "tiktok", "main"]
    assert top_level_order(router.session.text) == ["exclusion", "tiktok", "main"]  # type: ignore[attr-defined]

    scripts = router.session.write_scripts  # type: ignore[attr-defined]
    assert len(scripts) == 1
    script = scripts[0]
    assert "mktemp" in script
    assert "cp -p" in script
    assert "sha256sum" in script
    assert "mv " in script
    assert "printf '%s'" in script


def test_apply_noop_does_not_write(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "main", "position": 2, "apply": True},
    )

    assert result["changed"] is False
    assert result["applied"] is False
    assert router.session.write_scripts == []  # type: ignore[attr-defined]
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "args",
    [
        {"name": "tiktok"},
        {"name": "nope", "position": 1},
        {"name": "tiktok", "position": 0},
        {"name": "tiktok", "position": 9},
        {"name": "tiktok", "position": 1, "before": "main"},
        {"name": "tiktok", "after": "main", "before": "exclusion"},
        {"name": "tiktok", "before": "nope"},
    ],
)
def test_invalid_input_is_rejected_before_any_write(forkop2_sections_text: str, args: dict[str, Any]) -> None:
    router = make_router(forkop2_sections_text)
    result = call(make_mcp(router), "podkop_section_reorder", {**args, "apply": True})

    _tool_error(result)
    assert router.session.write_scripts == []  # type: ignore[attr-defined]


def test_child_section_cannot_be_reordered(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "@subscription_url[0]", "position": 1},
    )

    assert "top-level" in _tool_error(result)


def test_uncommitted_uci_changes_refuse_rewrite(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, uci_changes="forkop.main.enabled='0'")
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "несохранённые" in _tool_error(result)
    assert router.session.write_scripts == []  # type: ignore[attr-defined]
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


def test_reload_failure_restores_file(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, reload_ok=False)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "Откат: выполнен" in _tool_error(result)
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


def test_sections_list_exposes_order_metadata(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(make_mcp(router), "podkop_sections_list", {})

    assert result["order_source"] == "config_file"
    assert result["evaluation"] == "first matching section wins"
    orders = {section["name"]: section["order"] for section in result["sections"]}
    assert orders == {"exclusion": 1, "main": 2, "tiktok": 3}


def test_section_get_exposes_order(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(make_mcp(router), "podkop_section_get", {"section": "main"})

    assert result["order"] == 2
    assert result["order_source"] == "config_file"


def test_config_get_exposes_order_per_section(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text)
    result = call(make_mcp(router), "podkop_config_get", {})

    sections = result["sections"]
    assert sections["exclusion"]["order"] == 1
    assert sections["main"]["order"] == 2
    assert sections["tiktok"]["order"] == 3
    assert result["order_source"] == "config_file"


def test_truncated_read_refuses_rewrite(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, truncate_cat=True)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "Перестановка отменена" in _tool_error(result)
    assert router.session.write_scripts == []  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- отказы и откат


def test_write_error_after_mv_still_applies(forkop2_sections_text: str) -> None:
    """SSH мог оборваться уже после mv: фактическое состояние файла решает исход."""

    router = make_router(forkop2_sections_text, write_failure="after_mv")
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert result["applied"] is True
    assert result["service"]["reloaded"] is True
    assert top_level_order(router.session.text) == ["exclusion", "tiktok", "main"]  # type: ignore[attr-defined]


def test_write_error_before_mv_reports_unchanged(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, write_failure="before")
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    error = _tool_error(result)
    assert "permission denied" in error  # не AttributeError из exc.tail()
    assert "Файл не изменён" in error
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


def test_rollback_failure_is_reported_honestly(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, reload_ok=False, write_failure="rollback")
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    error = _tool_error(result)
    assert "Откат: НЕ выполнен" in error
    # Файл действительно не восстановлен — это видно в тексте ошибки, успеха нет.
    assert top_level_order(router.session.text) == ["exclusion", "tiktok", "main"]  # type: ignore[attr-defined]


def test_unknown_service_status_requires_running_after_reload(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, status_running=None)
    original = router.session.text  # type: ignore[attr-defined]
    new = reorder_config_text(original, "tiktok", before="main").text

    with pytest.raises(BackendError, match="не поднялся"):
        router.apply_config_text(original, new, reason="test", timeout=0.05)

    assert router.session.text == original  # type: ignore[attr-defined]


def test_delta_appearing_during_write_is_refused(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, delta_on_write=True)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "несохранённые" in _tool_error(result)
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- реальный shell


class LocalShellSession(RouterSession):
    """Выполняет сгенерированные скрипты записи локальным ``sh``.

    Проверяет сам shell-скрипт (mktemp/cp -p/printf/sha256sum/mv/trap), а не
    только подстроки: файл и его права должны остаться целыми.
    """

    def __init__(self, text: str, root: Any, *, uci_stdout: str = "", uci_exit: int = 0) -> None:
        super().__init__(text, path=f"{root}/forkop")
        self.root = root
        # На хосте нет uci: подкладываем заглушку, чтобы гейт в скрипте реально работал.
        self.bin_dir = root / ".bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        stub = self.bin_dir / "uci"
        stub.write_text(
            "#!/bin/sh\n"
            + (f"printf '%s\\n' {shlex.quote(uci_stdout)}\n" if uci_stdout else "")
            + f"exit {uci_exit}\n"
        )
        stub.chmod(0o755)

    def run(self, script: str, *, timeout: float | None = None, check: bool = False) -> Any:
        if "mktemp" in script or script.startswith(("cat ", "wc -c <")):
            self._record("run", script, timeout, check)
            local = script.replace("/etc/config/", f"{self.root}/")
            env = dict(os.environ)
            env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
            completed = subprocess.run(
                ["sh", "-c", local], capture_output=True, text=True, timeout=timeout or 30, env=env
            )
            payload = (
                ok(completed.stdout)
                if completed.returncode == 0
                else fail(completed.stderr or completed.stdout, exit_code=completed.returncode)
            )
            if check and not payload.ok:
                raise RemoteCommandError(
                    f"Команда завершилась с кодом {payload.exit_code}: {payload.tail()}",
                    exit_code=payload.exit_code,
                    stdout=payload.stdout,
                    stderr=payload.stderr,
                )
            return payload
        return super().run(script, timeout=timeout, check=check)


SHELL_TOOLS_AVAILABLE = bool(shutil.which("sh")) and bool(shutil.which("sha256sum"))


def make_shell_router(text: str, root: Any, **session_kwargs: Any) -> tuple[Router, Any]:
    target = root / "forkop"
    target.write_text(text)
    target.chmod(0o640)
    session = LocalShellSession(text, root, **session_kwargs)
    router = Router(
        session,  # type: ignore[arg-type]
        TargetConfig(name="router", host="127.0.0.1", port=1),
        Settings(backup_dir=str(root / "backups"), profile_ttl=0),
        name="router",
    )
    router._profile = make_forkop2_profile()
    return router, target


@pytest.mark.skipif(not SHELL_TOOLS_AVAILABLE, reason="нужны POSIX sh и sha256sum")
def test_real_atomic_write_script_preserves_bytes_and_mode(
    forkop2_sections_text: str, tmp_path: Any
) -> None:
    router, target = make_shell_router(forkop2_sections_text, tmp_path)

    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert result["applied"] is True
    written = target.read_text()
    assert top_level_order(written) == ["exclusion", "tiktok", "main"]
    assert oct(target.stat().st_mode & 0o777) == "0o640"
    assert list(tmp_path.glob(".podkop-mcp-rewrite.*")) == []


@pytest.mark.skipif(not SHELL_TOOLS_AVAILABLE, reason="нужны POSIX sh и sha256sum")
def test_real_shell_gate_refuses_uncommitted_changes(
    forkop2_sections_text: str, tmp_path: Any
) -> None:
    router, target = make_shell_router(
        forkop2_sections_text, tmp_path, uci_stdout="forkop.main.enabled='0'"
    )

    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "несохранённые" in _tool_error(result)
    assert target.read_text() == forkop2_sections_text


@pytest.mark.skipif(not SHELL_TOOLS_AVAILABLE, reason="нужны POSIX sh и sha256sum")
def test_real_shell_gate_reports_uci_failure(
    forkop2_sections_text: str, tmp_path: Any
) -> None:
    router, target = make_shell_router(forkop2_sections_text, tmp_path, uci_exit=1)

    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    error = _tool_error(result)
    assert "uci changes" in error
    assert "Файл не изменён" in error
    assert target.read_text() == forkop2_sections_text


def test_rollback_bypasses_uci_changes_gate(forkop2_sections_text: str) -> None:
    """Откат возвращает исходный текст даже при появившихся uci changes."""

    router = make_router(forkop2_sections_text)
    original = router.session.text  # type: ignore[attr-defined]
    new = reorder_config_text(original, "tiktok", before="main").text
    router.write_config_file(original, new)
    assert "uci changes" in router.session.write_scripts[0]  # type: ignore[attr-defined]
    # Несохранённый delta появился уже после прямой записи.
    router.session.uci_changes = "forkop.main.enabled='0'"  # type: ignore[attr-defined]

    restored, error = router._rollback_config_text(new, original, was_running=False)

    assert restored is True
    assert error is None
    assert router.session.text == original  # type: ignore[attr-defined]
    assert "uci changes" not in router.session.write_scripts[-1]  # type: ignore[attr-defined]


def test_uci_changes_failure_during_write_is_reported(forkop2_sections_text: str) -> None:
    router = make_router(forkop2_sections_text, uci_changes_fails=True)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    error = _tool_error(result)
    assert "uci changes" in error
    assert "Файл не изменён" in error
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]


def test_verification_failure_rolls_back_from_actual_file(forkop2_sections_text: str) -> None:
    """Если после записи файл изменился извне, откат идёт от фактического текста."""

    router = make_router(forkop2_sections_text, mutate_after_write=True)
    result = call(
        make_mcp(router),
        "podkop_section_reorder",
        {"name": "tiktok", "before": "main", "apply": True},
    )

    assert "Откат: выполнен" in _tool_error(result)
    assert router.session.text == forkop2_sections_text  # type: ignore[attr-defined]
