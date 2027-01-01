#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Tests for platform-specific command parsing."""

from __future__ import annotations

from common.subprocess import split_command


def test_split_command():
    """Preserve quoted paths, repeated spaces and empty arguments across lines."""
    command = r"""
    "Program Files\ffmpeg.exe"
        -i "Movies\A  Movie (2025).mp4"
        -metadata title="Two  words" ""
    """
    assert split_command(command) == [
        r"Program Files\ffmpeg.exe",
        "-i",
        r"Movies\A  Movie (2025).mp4",
        "-metadata",
        "title=Two  words",
        "",
    ]
    assert split_command("  \n  ") == []
