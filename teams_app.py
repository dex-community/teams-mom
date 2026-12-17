#!/usr/bin/env python3
"""Single entry point for the packaged app: GUI by default, CLI when a command is given."""
from __future__ import annotations

import sys

import teams_mom

CLI_COMMANDS = {"check", "login", "extract", "mom", "run", "watch", "self-test"}


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--cli":
        argv = argv[1:]
    if argv and argv[0] in CLI_COMMANDS:
        return teams_mom.main(argv)
    if argv and argv[0] in ("-h", "--help"):
        return teams_mom.main(["--help"])
    if argv:
        return teams_mom.main(argv)

    from app_gui import launch_gui

    launch_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
