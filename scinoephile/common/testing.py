#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Testing utilities."""

from __future__ import annotations

import sys
from inspect import getfile
from unittest.mock import patch

import __main__

from .cli.command_line_interface import CommandLineInterface
from .subprocess import split_command

__all__ = ["echo_command", "run_cli_with_args"]


def echo_command(*arguments: str) -> list[str]:
    """Build a portable command that echoes arguments without shell expansion.

    Arguments:
        *arguments: arguments to echo
    Returns:
        command argument list
    """
    return [
        sys.executable,
        "-c",
        (
            "import sys; "
            "sys.stdout.reconfigure(encoding='utf-8'); "
            "print(' '.join(sys.argv[1:]))"
        ),
        *arguments,
    ]


def run_cli_with_args(cli: type[CommandLineInterface], args: str = ""):
    """Run a CLI as a Python script with provided command-line arguments.

    Arguments:
        cli: command-line interface to run as a script
        args: command-line arguments to pass
    """
    with (
        patch.object(sys, "argv", split_command(f'"{getfile(cli)}" {args}')),
        patch.object(__main__, "__spec__", None),
    ):
        cli.main()
