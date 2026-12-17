import argparse
import re

from datetime import UTC, datetime

from .tokens import DIRECTORY, SCOPES, Grant, issue, revoke, set_enabled


def main():
    """Управляет доступом MCP на сервере бота."""
    parser = argparse.ArgumentParser(description="Доступ к Solo MCP")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("enable", "disable", "list", "scopes"):
        commands.add_parser(name)
    create = commands.add_parser("issue")
    create.add_argument("--admin", type=int, required=True)
    create.add_argument("--scopes", nargs="+", required=True)
    create.add_argument("--days", type=int, default=30)
    commands.add_parser("revoke").add_argument("token_id")
    args = parser.parse_args()
    marker = DIRECTORY / "enabled"
    if args.command == "scopes":
        from .catalog import discover

        for tool in discover().values():
            print(tool.scope, "write" if tool.write else "read", tool.name)
    elif args.command in ("enable", "disable"):
        set_enabled(args.command == "enable")
    elif args.command == "issue":
        try:
            from .catalog import discover

            catalog = discover()
            if set(args.scopes).difference(tool.scope for tool in catalog.values()):
                parser.error("Неизвестное право. Список доступен в scopes")
            print(
                issue(
                    args.admin,
                    args.scopes,
                    args.days,
                    tools=sorted(t.name for t in catalog.values() if t.scope in args.scopes),
                )
            )
        except ValueError as exc:
            parser.error(str(exc))
    elif args.command == "revoke":
        if not re.fullmatch("[a-f0-9]{16}", args.token_id):
            parser.error("Нужен ID из list")
        path = DIRECTORY / f"{args.token_id}.json"
        if not path.is_file():
            parser.error("Токен не найден")
        try:
            revoke(args.token_id)
        except FileNotFoundError:
            parser.error("Токен уже отозван")
    else:
        print("MCP включён" if marker.is_file() else "MCP выключен")
        for path in sorted(DIRECTORY.glob("*.json")):
            if not re.fullmatch("[a-f0-9]{16}", path.stem):
                continue
            try:
                grant = Grant.model_validate_json(path.read_bytes())
                print(path.stem, grant.admin, datetime.fromtimestamp(grant.expires, UTC), *grant.scopes)
            except (OSError, ValueError):
                print(path.stem, "недоступен")


if __name__ == "__main__":
    main()
