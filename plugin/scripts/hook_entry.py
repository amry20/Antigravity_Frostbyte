"""Self-contained plugin hook & CLI dispatcher for frozenbyte."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _bootstrap_path() -> None:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "_pkg",
        here.parent.parent / "src",
    ]
    for path in candidates:
        if (path / "frozenbyte").is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


def main() -> int:
    _bootstrap_path()
    os.environ.setdefault("FROZENBYTE_CLI_SCRIPT", str(Path(__file__).resolve()))
    from frozenbyte.cli import main as cli_main
    from frozenbyte.hook import main as hook_main

    if len(sys.argv) > 1:
        return cli_main(sys.argv[1:])
    return hook_main()


if __name__ == "__main__":
    sys.exit(main())
