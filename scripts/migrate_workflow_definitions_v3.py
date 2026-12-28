from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from codex_bridge.workflows.strict_definitions import (  # noqa: E402
    DefinitionRepositoryUnavailable,
    StrictWorkflowDefinitionStore,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Explicitly migrate a Workflow definitions database to schema v3 "
            "with a verified non-overwriting backup."
        )
    )
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--backup-path", required=True, type=Path)
    return parser


def _user_version(database: Path) -> int:
    uri = f"{database.resolve(strict=True).as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=1.0) as connection:
        row = connection.execute("PRAGMA user_version").fetchone()
    if row is None or type(row[0]) is not int:
        raise DefinitionRepositoryUnavailable("workflow definition storage is unavailable")
    return row[0]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        database = args.state_root / "definitions.sqlite"
        version = _user_version(database)
        store = StrictWorkflowDefinitionStore(args.state_root)
        if version == 1:
            store.migrate_v1_to_v3(backup_path=args.backup_path)
        elif version == 2:
            store.migrate_v2_to_v3(backup_path=args.backup_path)
        elif version == 3:
            raise DefinitionRepositoryUnavailable("definitions schema is already v3")
        else:
            raise DefinitionRepositoryUnavailable("definitions schema is not v1 or v2")
        if _user_version(database) != 3:
            raise DefinitionRepositoryUnavailable("migration did not publish schema v3")
    except Exception as error:
        print(
            f"Workflow definitions migration failed ({type(error).__name__}).",
            file=sys.stderr,
        )
        return 1
    print(f"Workflow definitions schema v{version} was migrated to v3 with a verified backup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
