"""Command-line entry points for setup and desktop startup."""

import argparse
from dataclasses import asdict
import json
from getpass import getpass
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from ticketing import __version__
from ticketing.application.auth import AuthService
from ticketing.application.context import ApplicationError, Database
from ticketing.application.diagnostics import environment_report
from ticketing.domain.common import DomainError
from ticketing.infrastructure.config import ConfigurationError, load_database_settings
from ticketing.infrastructure.database import (
    DatabaseUnavailable,
    check_database,
    create_database_engine,
)
from ticketing.infrastructure.schema import (
    SchemaConflict,
    initialize_schema,
    inspect_schema,
    mysql_ddl,
    upgrade_schema,
)
from ticketing.infrastructure.privacy import initialize_keys


def make_parser() -> argparse.ArgumentParser:
    """Create a parser without loading configuration or connecting to the database."""
    parser = argparse.ArgumentParser(description="票遇 · 实验三工程")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=Path("config.local.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="检查Python及依赖，不读取数据库密码")
    commands.add_parser("db-check", help="读取本地配置并执行只读数据库检查")
    commands.add_parser("schema-init", help="在空实验库建立基础表；匹配版本可重复执行")
    commands.add_parser("schema-status", help="只读查看基础表和版本标记")
    commands.add_parser("schema-upgrade", help="保留原有数据，增量升级已核验的基础结构")
    commands.add_parser("init-security", help="生成本机私有密钥并绑定指纹，不显示密钥")
    serve = commands.add_parser("serve", help="启动仅127.0.0.1可访问的本地验证接口")
    serve.add_argument("--port", type=int, default=8765)
    commands.add_parser("maintain", help="执行一轮持久化任务恢复，不启动界面")
    admin = commands.add_parser("init-admin", help="本机首次预置管理员；交互输入密码")
    admin.add_argument("--username", required=True)
    export = commands.add_parser("schema-export", help="导出供审查的MySQL建表SQL，不连接数据库")
    export.add_argument("--output", type=Path, required=True)
    gui = commands.add_parser("gui", help="启动活动票务桌面应用")
    gui.add_argument("--smoke-test", action="store_true", help="隐藏窗口初始化后退出")
    return parser


def database_command(args: argparse.Namespace) -> int:
    """Keep database failures sanitized and dispose every pool."""
    engine = None
    try:
        settings = load_database_settings(args.config)
        if args.command == "db-check":
            result = check_database(settings)
        else:
            engine = create_database_engine(settings)
            operation = {
                "schema-init": initialize_schema,
                "schema-upgrade": upgrade_schema,
                "schema-status": inspect_schema,
            }[args.command]
            result = operation(engine)
    except (ConfigurationError, DatabaseUnavailable, SchemaConflict) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False))
        return 2
    except SQLAlchemyError:
        print(
            json.dumps(
                {"ok": False, "message": "数据库操作失败，请检查连接、建表权限和结构。"},
                ensure_ascii=False,
            )
        )
        return 2
    finally:
        if engine is not None:
            engine.dispose()
    print(json.dumps({"ok": True, **asdict(result)}, ensure_ascii=False))
    return 0


def initialize_admin(args: argparse.Namespace) -> int:
    """No password command-line argument or default credential is provided."""
    engine = None
    try:
        password = getpass("设置初始管理员密码：")
        if getpass("再次输入密码：") != password:
            raise ApplicationError("两次密码不一致。")
        engine = create_database_engine(load_database_settings(args.config))
        if not inspect_schema(engine).initialized:
            raise ApplicationError("请先执行schema-init初始化基础表。")
        AuthService(Database(engine)).bootstrap_admin(args.username, password)
        print("初始管理员已创建，请在桌面界面登录。")
        return 0
    except (ApplicationError, DomainError, ConfigurationError) as exc:
        print(str(exc))
        return 2
    except (SQLAlchemyError, EOFError):
        print("初始化失败，请检查数据库连接、结构及交互式终端。")
        return 2
    finally:
        if engine is not None:
            engine.dispose()


def initialize_security(args: argparse.Namespace) -> int:
    """Private key material stays in an ignored local file, outside the database."""
    engine = None
    try:
        engine = create_database_engine(load_database_settings(args.config))
        initialize_keys(Database(engine), args.config.parent / "security.local.toml")
        print("本机密钥已就绪，数据库仅保存指纹；未显示或覆盖原密钥。")
        return 0
    except (ApplicationError, ConfigurationError) as exc:
        print(str(exc))
        return 2
    finally:
        if engine is not None:
            engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Return an exit status suitable for scripts and CI."""
    args = make_parser().parse_args(argv)
    if args.command == "doctor":
        print(json.dumps(environment_report(), ensure_ascii=False, indent=2))
        return 0
    if args.command in {"db-check", "schema-init", "schema-status", "schema-upgrade"}:
        return database_command(args)
    setup_commands = {"init-security": initialize_security, "init-admin": initialize_admin}
    if args.command in setup_commands:
        return setup_commands[args.command](args)
    if args.command in {"serve", "maintain"}:
        return run_local_service(args)
    if args.command == "schema-export":
        try:
            args.output.write_text(
                "-- Generated for review; install with schema-init.\n" + mysql_ddl(),
                encoding="utf-8",
            )
        except OSError:
            print("无法写入SQL文件，请检查输出目录和权限。")
            return 2
        print("SQL_EXPORTED")
        return 0
    # Import Tk only for the GUI command so command-line checks work without a display.
    from ticketing.ui.desktop import launch_desktop  # pylint: disable=import-outside-toplevel

    launch_desktop(args.config, smoke_test=args.smoke_test)
    return 0


def run_local_service(args: argparse.Namespace) -> int:
    """This local adapter supports reproducible HTTP checks, with no external deployment mode."""
    from threading import Event, Thread  # pylint: disable=import-outside-toplevel
    from ticketing.api import LocalServer  # pylint: disable=import-outside-toplevel
    from ticketing.application.runtime import Services  # pylint: disable=import-outside-toplevel

    services, server = None, None
    stopped = Event()
    try:
        services = Services.load(args.config)
        if args.command == "maintain":
            result = services.maintain()
            print(json.dumps(result, ensure_ascii=False))
            return 2 if "retry" in result.values() else 0
        if not 0 <= args.port <= 65535:
            raise ApplicationError("端口须在0～65535；0表示由系统分配本机端口。")
        server = LocalServer(services, args.port)

        def maintain():
            """Maintain."""
            while not stopped.wait(1):
                services.maintain()

        Thread(target=maintain, daemon=True).start()
        print(f"LOCAL_API_READY: http://127.0.0.1:{server.server_port}/api/events", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (ConfigurationError, ApplicationError) as exc:
        print(str(exc))
        return 2
    except (OSError, SQLAlchemyError):
        print("本地服务启动失败，请检查端口、配置和数据库。")
        return 2
    finally:
        stopped.set()
        if server:
            server.server_close()
        if services:
            services.engine.dispose()
    return 0
