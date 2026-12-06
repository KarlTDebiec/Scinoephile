#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Tests of common.file.open_atomic_text_file."""

from __future__ import annotations

from pathlib import Path

import common.file as common_file
from common.file import open_atomic_text_file
from pytest import MonkeyPatch, mark, raises


@mark.parametrize("failure_kind", ["transient", "persistent", "ordinary_permission"])
def test_atomic_replacement_handles_windows_locks(
    tmp_path: Path, monkeypatch: MonkeyPatch, failure_kind: str
):
    """Recover from transient Windows locks and preserve output on lasting failures.

    Arguments:
        tmp_path: temporary directory path
        monkeypatch: pytest monkeypatch fixture
        failure_kind: filesystem failure to simulate
    Raises:
        PermissionError: if the simulated replacement fails
    """
    output_path = tmp_path / "output.txt"
    output_path.write_text("original", encoding="utf-8")
    original_replace = Path.replace
    error = PermissionError("destination is locked")
    if failure_kind != "ordinary_permission":
        monkeypatch.setattr(error, "winerror", 5, raising=False)
    attempts = 0
    delays: list[float] = []

    def replace(temp_path: Path, destination_path: Path) -> Path:
        """Simulate the operating system rejecting a replacement.

        Arguments:
            temp_path: temporary file to publish
            destination_path: destination to replace
        Returns:
            replacement file path
        Raises:
            PermissionError: if the simulated lock remains
        """
        nonlocal attempts
        attempts += 1
        if attempts == 1 or failure_kind != "transient":
            raise error
        return original_replace(temp_path, destination_path)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(common_file, "sleep", delays.append, raising=False)
    if failure_kind == "transient":
        with open_atomic_text_file(output_path) as temp_file:
            temp_file.write("replacement")
        assert output_path.read_text(encoding="utf-8") == "replacement"
        assert delays
    else:
        with raises(PermissionError, match="destination is locked"):
            with open_atomic_text_file(output_path) as temp_file:
                temp_file.write("replacement")
        assert output_path.read_text(encoding="utf-8") == "original"
        if failure_kind == "persistent":
            assert 1 < attempts < 10
            assert sum(delays) < 1
        else:
            assert attempts == 1
            assert not delays
    assert list(tmp_path.glob(".output.txt.*.tmp")) == []


def test_open_atomic_text_file_replaces_output_on_success(tmp_path: Path):
    """Test output is replaced only after the context exits successfully.

    Arguments:
        tmp_path: temporary directory path
    """
    output_path = tmp_path / "output.txt"
    output_path.write_text("original", encoding="utf-8")

    with open_atomic_text_file(output_path) as temp_file:
        temp_file.write("replacement")
        assert output_path.read_text(encoding="utf-8") == "original"

    assert output_path.read_text(encoding="utf-8") == "replacement"
    assert list(tmp_path.glob(".output.txt.*.tmp")) == []


def test_open_atomic_text_file_preserves_output_on_failure(tmp_path: Path):
    """Test failed writes preserve output and remove the temporary file.

    Arguments:
        tmp_path: temporary directory path
    Raises:
        OSError: if a filesystem operation fails
    """
    output_path = tmp_path / "output.txt"
    output_path.write_text("original", encoding="utf-8")

    with raises(OSError, match="write failed"):
        with open_atomic_text_file(output_path) as temp_file:
            temp_file.write("incomplete")
            raise OSError("write failed")

    assert output_path.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.glob(".output.txt.*.tmp")) == []
