"""Self-contained plugin hook & CLI dispatcher for frostbyte."""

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
        if (path / "frostbyte").is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


def main() -> int:
    _bootstrap_path()
    os.environ.setdefault("FROSTBYTE_CLI_SCRIPT", str(Path(__file__).resolve()))
    from frostbyte.cli import main as cli_main
    from frostbyte.hook import (
        main as hook_main,
        post_invocation_main,
        post_tool_use_main,
        pre_invocation_main,
        session_start_main,
    )

    if sys.argv[1:] == ["--session-start"]:
        return session_start_main()
    if sys.argv[1:] == ["--pre-invocation"]:
        return pre_invocation_main()
    if sys.argv[1:] == ["--post-invocation"]:
        return post_invocation_main()
    if sys.argv[1:] == ["--post-tool-use"]:
        return post_tool_use_main()
    if len(sys.argv) > 1:
        return cli_main(sys.argv[1:])
    return hook_main()


if __name__ == "__main__":
    sys.exit(main())
