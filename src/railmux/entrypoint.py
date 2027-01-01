"""Platform-safe public console entry point."""
from __future__ import annotations

import os
import sys
from collections.abc import Sequence


def main(
    argv: Sequence[str] | None = None,
    *,
    platform_name: str = os.name,
) -> int:
    """Dispatch before importing modules that require a POSIX terminal."""
    if platform_name == "nt":
        from railmux.windows_bootstrap import main as windows_main

        return windows_main(argv)

    # The native bootstrap probes the versioned MSYS2 app before each launch.
    # Keep that exact read independent of the interactive CLI import graph.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--version"]:
        from railmux import __version__

        print(f"railmux {__version__}")
        return 0

    from railmux.cli import main as posix_main

    return posix_main(arguments if argv is not None else None)
