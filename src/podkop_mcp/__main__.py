"""Точка входа ``python -m podkop_mcp`` / ``podkop-mcp``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from . import __version__
from .config import load_settings
from .errors import ConfigError
from .server import create_server

PROG = "podkop-mcp"
log = logging.getLogger(__name__)


def _signal_handler(signum: int, _frame) -> None:
    """Обработчик сигналов завершения (Unix/Linux).
    
    Логирует получение сигнала и вызывает sys.exit(0), что позволяет
    отработать lifespan context manager и выполнить cleanup (services.close()).
    
    На Unix/Linux работает с SIGTERM/SIGINT. На Windows сигналы преобразуются
    в TerminateProcess() и этот handler не срабатывает — для Windows используется
    stdin closure detection.
    """
    signame = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
    log.info(f"Received signal {signame}, initiating graceful shutdown")
    sys.exit(0)


def _watch_stdin_closure() -> None:
    """Следит за закрытием stdin (Windows: DSH/MCP SDK закрывает его перед завершением).
    
    Блокируется на sys.stdin.read() до EOF, затем инициирует graceful shutdown.
    Запускается в отдельном daemon-потоке на Windows, где SIGTERM не работает.
    """
    try:
        sys.stdin.read()  # Блокируется до EOF
        log.info("stdin closed by parent process, initiating graceful shutdown")
        sys.exit(0)
    except Exception as exc:
        log.warning(f"stdin watcher error: {exc}")


def build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов командной строки.

    ``--version`` и ``--help`` обрабатывает сам ``argparse``: процесс
    завершается до загрузки настроек, поэтому сервер не запускается.
    """

    parser = argparse.ArgumentParser(
        prog=PROG,
        description="MCP server for managing Podkop and Forkop on OpenWrt over SSH.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROG} {__version__}",
        help="print the version and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    build_parser().parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    
    # Установить handlers для graceful shutdown
    if sys.platform == "win32":
        # Windows: MCP SDK закрывает stdin перед завершением
        watcher_thread = threading.Thread(target=_watch_stdin_closure, daemon=True)
        watcher_thread.start()
        log.debug("stdin closure watcher started (Windows)")
    else:
        # Unix/Linux: установить signal handlers
        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)
        log.debug("signal handlers installed (Unix/Linux)")
    
    server = create_server(settings)
    server.run()


if __name__ == "__main__":
    main()
