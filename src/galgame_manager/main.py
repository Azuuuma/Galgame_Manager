"""Unified entry point: GUI by default, CLI when a subcommand or `--cli` is passed."""

from __future__ import annotations

import sys
from pathlib import Path

CLI_SUBCOMMANDS = {"inspect", "protons", "list", "import-reg", "install", "-h", "--help", "--version"}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 3 and args[0] == "--fuse-iso":
        from galgame_manager.core.fuse_iso import _run_daemon_cli

        try:
            return _run_daemon_cli(Path(args[1]), Path(args[2]))
        except Exception as exc:
            sys.stderr.write(f"{exc}\n")
            sys.stderr.flush()
            return 1

    if args and (args[0] == "--cli" or args[0] in CLI_SUBCOMMANDS):
        from galgame_manager.cli import run_cli

        cli_args = args[1:] if args[0] == "--cli" else args
        return run_cli(cli_args)

    try:
        from galgame_manager.gui.app import run_gui
    except ImportError as exc:
        print(
            f"Unable to load graphical interface (missing PySide6: {exc}).\n"
            "Run ./install_steamos.sh on SteamOS to install desktop dependencies,\n"
            "or use the zero-dependency CLI mode directly:\n"
            "  python3 -m galgame_manager.main inspect <disc-image>\n"
            "  python3 -m galgame_manager.main install <disc1> <disc2>",
            file=sys.stderr,
        )
        return 1
    return run_gui([sys.argv[0], *args])


if __name__ == "__main__":
    raise SystemExit(main())
