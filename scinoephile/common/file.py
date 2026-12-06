#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""General-purpose functions for file interaction and manipulation."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from logging import getLogger
from os import fsync, remove
from pathlib import Path
from shutil import move, rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from time import sleep
from typing import TextIO, cast

__all__ = [
    "create_temp_directory",
    "get_temp_directory_path",
    "get_temp_file_path",
    "open_atomic_text_file",
    "rename_preexisting_output_path",
]

logger = getLogger(__name__)


def create_temp_directory(
    *, parent_dir_path: Path | None = None, prefix: str | None = None
) -> Path:
    """Create a temporary directory with a unique name. The caller owns cleanup.

    Arguments:
        parent_dir_path: parent directory, defaulting to the system temporary directory
        prefix: directory name prefix, defaulting to the system temporary prefix
    Returns:
        path to the new directory
    """
    return Path(mkdtemp(dir=parent_dir_path, prefix=prefix)).resolve()


@contextmanager
def get_temp_directory_path(
    *, parent_dir_path: Path | None = None, prefix: str | None = None
) -> Generator[Path]:
    """Provide path to a temporary directory and remove it once no longer needed.

    Arguments:
        parent_dir_path: parent directory, defaulting to the system temporary directory
        prefix: directory name prefix, defaulting to the system temporary prefix
    Yields:
        path to temporary directory
    """
    temp_dir_path = create_temp_directory(
        parent_dir_path=parent_dir_path, prefix=prefix
    )
    try:
        yield temp_dir_path
    finally:
        rmtree(temp_dir_path)


@contextmanager
def get_temp_file_path(
    suffix: str | None = None, *, parent_dir_path: Path | None = None
) -> Generator[Path]:
    """Provide path to a temporary file and remove it once no longer needed.

    The initially created file is closed and removed before yielding, so callers may
    create their own output at the path. The parent directory must already exist.

    Arguments:
        suffix: suffix of named temporary file
        parent_dir_path: parent directory, defaulting to the system temporary directory
    Yields:
        path to temporary file
    """
    temp_file_path = None
    try:
        temp_file = NamedTemporaryFile(delete=False, suffix=suffix, dir=parent_dir_path)
        temp_file.close()
        temp_file_path = Path(temp_file.name)
        remove(temp_file_path)
        yield temp_file_path
    finally:
        if temp_file_path and temp_file_path.exists():
            try:
                remove(temp_file_path)
            except PermissionError as exc:
                logger.debug(
                    f"temp_file_path encountered PermissionException '{exc}'; "
                    f"temporary file {temp_file_path}, will not be removed."
                )


@contextmanager
def open_atomic_text_file(
    output_path: Path, *, encoding: str = "utf-8"
) -> Generator[TextIO]:
    """Open a temporary text file that atomically replaces an output on success.

    The temporary file is created beside the output so replacement remains on the
    same filesystem. It is flushed and synchronized before replacement, and removed
    if writing fails. Windows access and sharing failures are retried briefly to
    allow concurrent readers or writers to release their handles.

    Arguments:
        output_path: path to replace after writing succeeds
        encoding: text encoding
    Yields:
        writable temporary text file
    Raises:
        BaseException: if the operation fails
    """
    temp_file = NamedTemporaryFile(
        "w",
        delete=False,
        dir=output_path.parent,
        encoding=encoding,
        prefix=f".{output_path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_file.name)
    try:
        with temp_file:
            yield cast(TextIO, temp_file)
            temp_file.flush()
            fsync(temp_file.fileno())
        for attempt in range(7):
            try:
                temp_path.replace(output_path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 6:
                    raise
                sleep(0.01 * 2**attempt)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def rename_preexisting_output_path(output_path: Path):
    """Check if a proposed output file exists, and if so rename the existing file.

    Arguments:
        output_path: Path to proposed output file
    """
    output_path = output_path.resolve()
    if output_path.exists():
        backup_i = 0
        while True:
            backup_path = output_path.with_stem(f"{output_path.stem}_{backup_i:03d}")
            if not backup_path.exists():
                logger.info(f"Moving pre-existing file {output_path} to {backup_path}")
                move(output_path, backup_path)
                break
            backup_i += 1
