from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in {"issue-a", "issue-b", "issue-c"}:
        return 2
    source_name = sys.argv[1].replace("-", "_") + ".py"
    source = Path("src") / source_name
    return 0 if source.read_text(encoding="utf-8") == "accepted\n" else 1


if __name__ == "__main__":
    raise SystemExit(main())
