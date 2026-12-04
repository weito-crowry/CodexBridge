from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from codex_bridge.workflows.strict_requests import (  # noqa: E402
    StrictWorkflowRequestError,
    StrictWorkflowRequestStore,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=("Explicitly migrate a stopped Workflow request database from schema v1 to v2.")
    )
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--backup-path", required=True, type=Path)
    parser.add_argument(
        "--workers-stopped",
        required=True,
        action="store_true",
        help="confirm Bridge and Workflow workers using this state root are stopped",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        store = StrictWorkflowRequestStore(args.state_root)
        state = store.inspect()
        if state.user_version != 1:
            if state.user_version == 0:
                raise StrictWorkflowRequestError(
                    "schema v0 must first be explicitly migrated to v1"
                )
            raise StrictWorkflowRequestError("migration requires request schema v1")
        store.migrate_v1_to_v2(backup_path=args.backup_path)
        if store.inspect().user_version != 2:
            raise StrictWorkflowRequestError("migration did not publish schema v2")
    except Exception as error:
        print(
            f"Request database migration failed ({type(error).__name__}).",
            file=sys.stderr,
        )
        return 1
    print("Request database schema v1 was migrated to v2 with a verified backup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
