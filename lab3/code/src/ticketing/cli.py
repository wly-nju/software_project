"""Command-line entry points for setup and desktop startup."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path

from ticketing import __version__
from ticketing.application.diagnostics import environment_report
from ticketing.infrastructure.config import ConfigurationError, load_database_settings
from ticketing.infrastructure.database import DatabaseUnavailable, check_database


def make_parser() -> argparse.ArgumentParser:
    """Create a parser without loading configuration or connecting to the database."""
    parser = argparse.ArgumentParser(description="票遇 · 实验三工程")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=Path("config.local.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="检查Python及依赖，不读取数据库密码")
    commands.add_parser("db-check", help="读取本地配置并执行只读数据库检查")
    gui = commands.add_parser("gui", help="启动桌面工程壳")
    gui.add_argument("--smoke-test", action="store_true", help="隐藏窗口初始化后退出")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Return an exit status suitable for scripts and CI."""
    args = make_parser().parse_args(argv)
    if args.command == "doctor":
        print(json.dumps(environment_report(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "db-check":
        try:
            result = check_database(load_database_settings(args.config))
        except (ConfigurationError, DatabaseUnavailable) as exc:
            print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps({"ok": True, **asdict(result)}, ensure_ascii=False))
        return 0
    # Import Tk only for the GUI command so command-line checks work without a display.
    from ticketing.ui.desktop import launch_desktop  # pylint: disable=import-outside-toplevel

    launch_desktop(args.config, smoke_test=args.smoke_test)
    return 0
