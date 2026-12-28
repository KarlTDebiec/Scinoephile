#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Validates OCRed subtitle text using source images."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from statistics import median
from threading import RLock

from scinoephile.common import package_root
from scinoephile.common.validation import val_input_dir_path, val_output_dir_path
from scinoephile.core import ScinoephileError
from scinoephile.core.paths import get_runtime_data_root_path
from scinoephile.core.text import RE_HANZI, WHITESPACE_CHARS
from scinoephile.image.bbox import Bbox
from scinoephile.image.bboxes import get_bboxes, get_merged_bbox
from scinoephile.image.colors import (
    get_fill_and_outline_colors,
    get_grayscale_and_alpha_arrs,
)
from scinoephile.image.subtitles import ImageSeries, ImageSubtitle

from .char_cursor import CharCursor
from .char_dims import (
    are_dims_within_tolerance,
    can_auto_approve_char_dims,
    get_dims_tuple,
    load_char_dims,
    save_char_dims,
)
from .char_grp_dims import load_char_grp_dims, save_char_grp_dims
from .char_pair_gaps import (
    get_default_char_pair_cutoffs,
    load_char_pair_gaps,
    save_char_pair_gaps,
)
from .gap_cursor import GapCursor

__all__ = ["MAX_CHAR_DIM_BBOXES", "TrainingChanges", "ValidationManager"]


logger = getLogger(__name__)

MAX_CHAR_DIM_BBOXES = 7
"""Maximum supported bbox count for one character."""


type _Cutoffs = tuple[int, int, int, int]
"""Thresholds separating adjacent, space and tab decisions."""


@dataclass
class TrainingChanges:
    """Rules changed by one edit, including automatic learning during rescans."""

    dimensions: list[tuple[str, tuple[int, ...]]] = field(default_factory=list)
    """New single-character and shared-box measurements."""
    gaps: dict[tuple[str, str], tuple[_Cutoffs | None, _Cutoffs | None]] = field(
        default_factory=dict
    )
    """Effective and user-specific cutoffs before each changed pair's first update."""


class ValidationManager:
    """Validates OCRed subtitle text using source images."""

    char_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
    """Data structure for characters in one or more bboxes.

    First key is the number of bboxes.
    Second key is the character.
    Values are a set of approved bbox width, heights, and gaps for that character.
    """

    char_grp_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
    """Data structure for bboxes containing two or more characters.

    First key is the number of characters in the group.
    Second key is the character group.
    Values are a set of approved bbox width and heights for that character group.
    """

    char_pair_gaps: dict[tuple[str, str], tuple[int, int, int, int]] = {}
    """Data structure for gaps between bboxes.

    Key is a pair of characters.
    Value is a tuple of four ints, representing cutoffs:
      * Upper bound for 'adjacent' characters
      * Lower bound for 'space' characters
      * Upper bound for 'space' characters
      * Lower bound for 'tab' characters
    """

    def __init__(
        self, *, validation_data_dir_path: Path | str | None = None, dev: bool = False
    ):
        """Initialize.

        Arguments:
            validation_data_dir_path: local OCR validation data directory
            dev: whether validation data updates should write to repo data
        Raises:
            ScinoephileError: if the operation fails
        """
        try:
            self._init_data(validation_data_dir_path, dev)
        except (OSError, ValueError) as exc:
            raise ScinoephileError(
                f"Unable to initialize OCR validation data: {exc}"
            ) from exc
        self._training_revision = 0
        self._character_revisions: dict[str, int] = {}
        self._gap_revisions: dict[tuple[str, str], int] = {}
        self._recording: TrainingChanges | None = None
        self.lock = RLock()
        """Serialize training across editors that share this manager."""

    @property
    def training_revision(self) -> int:
        """Revision of the learned character and spacing rules in memory."""
        return self._training_revision

    @contextmanager
    def record_training(self) -> Generator[TrainingChanges]:
        """Record rule edits without copying the full training set.

        Yields:
            changes made during the enclosed action
        """
        changes = TrainingChanges()
        self._recording = changes
        try:
            yield changes
        finally:
            self._recording = None

    def restore_training(self, changes: TrainingChanges, *, undo: bool):
        """Reverse or reapply one recorded edit in memory and on disk.

        Arguments:
            changes: training changes to exchange with the current rules
            undo: whether to remove the learned dimensions or reapply them
        """
        for label, dims in changes.dimensions:
            if undo:
                self._remove_dimensions(label, dims)
            elif len(label) == 1:
                self.update_char_dims(label, dims)
            else:
                self.update_char_grp_dims(label, dims)

        # An absent user override must reveal any underlying packaged rule.
        for pair, (effective, override) in changes.gaps.items():
            changes.gaps[pair] = (
                self.char_pair_gaps.get(pair),
                self.user_char_pair_gaps.get(pair),
            )
            for mapping_gaps, value in (
                (self.char_pair_gaps, effective),
                (self.user_char_pair_gaps, override),
            ):
                if value is None:
                    mapping_gaps.pop(pair, None)
                else:
                    mapping_gaps[pair] = value
            self._training_revision += 1
            self._gap_revisions[pair] = self._training_revision
        if changes.gaps:
            output_gaps = self.user_char_pair_gaps
            if self.dev:
                output_gaps = self.char_pair_gaps
            save_char_pair_gaps(output_gaps, self._char_pair_gaps_path())

    def training_changes_since(
        self, revision: int
    ) -> tuple[set[str], set[tuple[str, str]]]:
        """Find characters and gaps affected by newly learned rules.

        Arguments:
            revision: last training revision already applied
        Returns:
            characters and character pairs that need rechecking
        """
        return (
            {
                char
                for char, changed in self._character_revisions.items()
                if changed > revision
            },
            {
                pair
                for pair, changed in self._gap_revisions.items()
                if changed > revision
            },
        )

    def validate(self, series: ImageSeries) -> ImageSeries:
        """Validate all subtitles in an image series.

        Arguments:
            series: image series to validate
        Returns:
            validated image series
        """
        messages = []
        events = []
        for sub_idx, sub in enumerate(series.events):
            sub_messages = self._validate_sub(sub, sub_idx)
            messages.extend(sub_messages)
            events.append(
                ImageSubtitle(img=sub.img, start=sub.start, end=sub.end, text=sub.text)
            )
        output_series = ImageSeries(events=events)
        for message in messages:
            logger.warning(message)
        return output_series

    def _init_data(  # noqa: PLR0912
        self, validation_data_dir_path: Path | str | None, dev: bool
    ):
        """Initialize OCR validation data.

        Arguments:
            validation_data_dir_path: local OCR validation data directory
            dev: whether validation data updates should write to repo data
        """
        repo_data_dir_path = val_input_dir_path(package_root / "data/ocr")

        # Initialize char_dims_by_n
        self.char_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
        for n in range(1, MAX_CHAR_DIM_BBOXES + 1):
            self.char_dims_by_n[n] = {}
            file_path = repo_data_dir_path / f"char_dims_{n}.csv"
            if file_path.exists():
                self.char_dims_by_n[n] = load_char_dims(file_path)

        # Initialize char_grp_dims_by_n
        self.char_grp_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
        file_path = repo_data_dir_path / "char_grp_dims.csv"
        if file_path.exists():
            self.char_grp_dims_by_n = load_char_grp_dims(file_path)

        # Initialize char_pair_gaps
        self.char_pair_gaps: dict[tuple[str, str], tuple[int, int, int, int]] = {}
        file_path = repo_data_dir_path / "char_pair_gaps.csv"
        if file_path.exists():
            self.char_pair_gaps = load_char_pair_gaps(file_path)

        # If not in dev mode, updates are written to runtime data instead of the repo
        self.dev = dev
        self.user_char_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
        self.user_char_grp_dims_by_n: dict[int, dict[str, set[tuple[int, ...]]]] = {}
        self.user_char_pair_gaps: dict[tuple[str, str], tuple[int, int, int, int]] = {}
        if not self.dev:
            if validation_data_dir_path is None:
                self.validation_data_dir_path = val_output_dir_path(
                    get_runtime_data_root_path(create=False) / "ocr_validation",
                    create=False,
                )
            else:
                self.validation_data_dir_path = val_output_dir_path(
                    validation_data_dir_path, create=False
                )

            # Initialize char_dims_by_n
            for n in range(1, MAX_CHAR_DIM_BBOXES + 1):
                self.user_char_dims_by_n[n] = {}
                file_path = self.validation_data_dir_path / f"char_dims_{n}.csv"
                if file_path.exists():
                    self.user_char_dims_by_n[n] = load_char_dims(file_path)
                    for char, dims_set in self.user_char_dims_by_n[n].items():
                        self.char_dims_by_n[n].setdefault(char, set()).update(dims_set)

            # Initialize char_grp_dims_by_n
            file_path = self.validation_data_dir_path / "char_grp_dims.csv"
            if file_path.exists():
                self.user_char_grp_dims_by_n = load_char_grp_dims(file_path)
                for group_size, char_grp_dims in self.user_char_grp_dims_by_n.items():
                    target_char_grp_dims = self.char_grp_dims_by_n.setdefault(
                        group_size, {}
                    )
                    for char_grp, dims_set in char_grp_dims.items():
                        target_char_grp_dims.setdefault(char_grp, set()).update(
                            dims_set
                        )

            # Initialize char_pair_gaps
            file_path = self.validation_data_dir_path / "char_pair_gaps.csv"
            if file_path.exists():
                self.user_char_pair_gaps = load_char_pair_gaps(file_path)
                self.char_pair_gaps.update(self.user_char_pair_gaps)

    def _remove_dimensions(self, label: str, dims: tuple[int, ...]):
        """Remove a measurement introduced by one approval.

        Arguments:
            label: character or group sharing one box
            dims: accepted dimensions
        """
        if len(label) == 1:
            n = (len(dims) + 1) // 3
            rules = self.char_dims_by_n[n]
            user_rules = self.user_char_dims_by_n.get(n, {})
        else:
            n = len(label)
            rules = self.char_grp_dims_by_n[n]
            user_rules = self.user_char_grp_dims_by_n.get(n, {})
        for mapping in (rules, user_rules):
            if label in mapping:
                mapping[label].discard(dims)
                if not mapping[label]:
                    del mapping[label]
        self._training_revision += 1
        self._character_revisions[label[0]] = self._training_revision
        if len(label) == 1:
            output = user_rules
            if self.dev:
                output = rules
            save_char_dims(output, self._char_dims_path(n))
        else:
            if n == 2:
                self._gap_revisions[(label[0], label[1])] = self._training_revision
            groups = self.user_char_grp_dims_by_n
            if self.dev:
                groups = self.char_grp_dims_by_n
            save_char_grp_dims(groups, self._char_grp_dims_path())

    def _validate_sub(self, sub: ImageSubtitle, sub_idx: int) -> list[str]:
        """Validate per-character bboxes for a subtitle.

        Arguments:
            sub: subtitle to validate
            sub_idx: subtitle index for logging
        Returns:
            validation messages
        """
        sub.bboxes = get_bboxes(sub.img)

        chars = CharCursor(sub=sub, sub_idx=sub_idx)
        char_messages = self._validate_chars(chars)
        if len(char_messages) > 0:
            return char_messages

        original_text = sub.text
        gaps = GapCursor(sub=sub, sub_idx=sub_idx, pending_groups=chars.group_sizes)
        gap_messages = self._validate_gaps(gaps)
        if len(gap_messages) > 0:
            sub.text = original_text

        return char_messages + gap_messages

    def _validate_chars(self, cursor: CharCursor) -> list[str]:
        """Merge bboxes per character and collect validation messages.

        Arguments:
            cursor: character positions and matched groups for this subtitle
        Returns:
            validation messages
        """
        messages = []

        while cursor.char_idx < len(cursor.sub.text_with_newline):
            # No validation to perform for whitespace
            if cursor.char in WHITESPACE_CHARS or cursor.char == "\n":
                cursor.advance(n_chars=1, n_bboxes=0)
                continue

            # Cannot validate without bboxes
            if cursor.bbox_idx >= len(cursor.bboxes):
                messages.append(
                    f"{cursor.intro_msg} | ran out of bboxes at '{cursor.char}'"
                )
                break

            # Check if next bbox matches two or more characters
            matched = self.match_grouped_chars(cursor)
            if matched:
                continue

            # Check if next one or more bboxes matches single character
            matched = self.match_char_dims(cursor)
            if matched:
                continue

            messages.append(
                f"{cursor.intro_msg} | question about bboxes for '{cursor.char}'"
            )
            break

        # Cannot have leftover bboxes
        if cursor.bbox_idx != len(cursor.bboxes):
            messages.append(
                f"{cursor.intro_msg} | "
                f"{len(cursor.bboxes) - cursor.bbox_idx} leftover bboxes"
            )

        return messages

    def match_grouped_chars(self, cursor: CharCursor) -> bool:
        """Match grouped characters against approved dimensions.

        Arguments:
            cursor: character cursor
        Returns:
            whether a match was found
        """
        dims = get_dims_tuple(cursor.bboxes[cursor.bbox_idx])
        fuzzy_match = None
        for n_chars in sorted(self.char_grp_dims_by_n, reverse=True):
            if cursor.char_idx + n_chars > len(cursor.sub.text_with_newline):
                continue
            char_grp = cursor.char_grp(n_chars)
            if any(c in WHITESPACE_CHARS for c in char_grp) or "\n" in char_grp:
                continue
            ok_dims = self.char_grp_dims_by_n[n_chars].get(char_grp, set())

            # Exact match
            if dims in ok_dims:
                cursor.advance(n_chars=n_chars, n_bboxes=1)
                return True

            # Prefer exact matches to a similar shape for a prefix
            if fuzzy_match is None and any(
                are_dims_within_tolerance(dims, ok_dim) for ok_dim in ok_dims
            ):
                fuzzy_match = char_grp
        if fuzzy_match is None:
            return False
        self.update_char_grp_dims(fuzzy_match, dims)
        cursor.advance(n_chars=len(fuzzy_match), n_bboxes=1)
        return True

    def match_char_dims(self, cursor: CharCursor) -> bool:
        """Match each box and internal gap against approved character dimensions.

        Arguments:
            cursor: character cursor
        Returns:
            whether a match was found
        """
        # Keep the shortest exact match unless the image shows a detached stroke tip
        has_tip = _has_trailing_stroke_tip(cursor)
        fuzzy_match = None
        for n_bboxes in sorted(self.char_dims_by_n, reverse=has_tip):
            ok_dims = self.char_dims_by_n[n_bboxes].get(cursor.char)
            if not ok_dims or cursor.bbox_idx + n_bboxes > len(cursor.bboxes):
                continue
            bbox_grp = cursor.bbox_grp(n_bboxes)
            dims = get_dims_tuple(bbox_grp)
            if dims in ok_dims:
                break
            if fuzzy_match is None and can_auto_approve_char_dims(dims, ok_dims):
                fuzzy_match = bbox_grp, dims
        else:
            if fuzzy_match is None:
                return False
            bbox_grp, dims = fuzzy_match
            if len(bbox_grp) == 1 and has_tip:
                return False
            self.update_char_dims(cursor.char, dims)

        cursor.bboxes[cursor.bbox_idx : cursor.bbox_idx + len(bbox_grp)] = [
            get_merged_bbox(bbox_grp)
        ]
        cursor.advance(n_chars=1, n_bboxes=1)
        return True

    def suggest_char_n_bboxes(self, cursor: CharCursor) -> int:
        """Suggest an initial Hanzi selection without approving dimensions.

        Arguments:
            cursor: current character and unmerged bbox candidates
        Returns:
            suggested number of bboxes, defaulting to one when uncertain
        """
        boxes = cursor.bboxes
        if cursor.bbox_idx >= len(boxes) or not RE_HANZI.fullmatch(cursor.char):
            return 1

        # Estimate this subtitle's font size and the current character's width
        font_height = max(box.height for box in boxes)
        if font_height <= 0:
            return 1
        known_widths = [
            sum(dims[::3]) + sum(dims[2::3])
            for char_dims in self.char_dims_by_n.values()
            for dims in char_dims.get(cursor.char, set())
            if 0.8 * font_height <= max(dims[1::3]) <= 1.2 * font_height
        ]
        if known_widths:
            target_width = median(known_widths)
        else:
            full_widths = [
                box.width
                for box in boxes
                if 0.7 * font_height <= box.width <= 1.3 * font_height
            ]
            target_width = float(font_height)
            if full_widths:
                target_width = median(full_widths)
        first = boxes[cursor.bbox_idx]
        if target_width <= 0:
            return 1
        if first.width >= 0.85 * target_width:
            if _has_trailing_stroke_tip(cursor):
                return 2
            return 1

        # Consider only nearby components on the same line, within one glyph
        best_count = 1
        best_distance = abs(first.width - target_width)
        max_count = min(MAX_CHAR_DIM_BBOXES, len(boxes) - cursor.bbox_idx)
        merged = first
        for count in range(2, max_count + 1):
            following = boxes[cursor.bbox_idx + count - 1]
            if following.x2 - first.x1 > 1.25 * target_width:
                break
            if not _can_extend_hanzi(cursor.sub, merged, following, font_height):
                break
            merged = get_merged_bbox([merged, following])
            distance = abs(merged.width - target_width)
            if distance <= 0.25 * target_width and distance < best_distance:
                best_count = count
                best_distance = distance
        return best_count

    def _validate_gaps(self, cursor: GapCursor) -> list[str]:  # noqa: PLR0912, PLR0915
        """Validate gaps between bboxes and collect validation messages.

        Arguments:
            cursor: adjacent boxes and the groups found by the character scan
        Returns:
            validation messages
        """
        messages = []

        while cursor.char_1_idx < len(cursor.sub.text_with_newline) - 1:
            prepared = cursor.prepare_gap()
            if prepared is None:
                if cursor.bbox_1_idx >= len(cursor.bboxes) and cursor.char_1:
                    messages.append(
                        f"{cursor.intro_msg} | ran out of bboxes at '{cursor.char_1}'"
                    )
                elif cursor.bbox_2_idx >= len(cursor.bboxes) and cursor.char_2:
                    messages.append(
                        f"{cursor.intro_msg} | "
                        f"Ran out of bboxes when checking gap between "
                        f"'{cursor.char_1}' and '{cursor.char_2}'"
                    )
                break
            bbox_1, bbox_2 = prepared

            # get gap
            cursor.gap = bbox_2.x1 - bbox_1.x2
            logger.debug(
                f"|{cursor.char_1_idx}|{cursor.char_2_idx}|"
                f"{cursor.bbox_1_idx}|{cursor.bbox_2_idx}| -> |"
                f"{cursor.char_1}|{cursor.char_2}|{cursor.gap}|"
                f"{cursor.gap_chars_escaped}|"
            )

            # If gap is negative, ensure that gap_chars is a newline
            if cursor.gap < 0:
                if cursor.gap_chars != "\n":
                    messages.append(
                        f"{cursor.intro_msg} | {cursor.gap_msg} | "
                        f"expected '\\n' "
                        f"observed '{cursor.gap_chars_escaped}'"
                    )
                cursor.advance()
                continue

            # Validate
            cutoffs = self.char_pair_gaps.get(cursor.char_pair)
            if not cutoffs:
                cutoffs = get_default_char_pair_cutoffs(cursor.char_1, cursor.char_2)
                self.update_pair_gaps(cursor.char_pair, cutoffs)

            # Adjacent
            if cursor.gap <= cutoffs[0]:
                if cursor.gap_chars != "":
                    self._replace_gap_text(cursor, "")
                cursor.advance()
                continue

            # Adjacent or space needs human judgment
            if cutoffs[0] < cursor.gap < cutoffs[1]:
                if cursor.gap == cutoffs[0] + 1 and cursor.gap_chars == "":
                    self.update_pair_gaps(
                        cursor.char_pair,
                        (cursor.gap, cutoffs[1], cutoffs[2], cutoffs[3]),
                    )
                    cursor.advance()
                    continue
                if (
                    cursor.gap == cutoffs[1] - 1
                    and cursor.gap_chars == cursor.expected_space
                ):
                    self.update_pair_gaps(
                        cursor.char_pair,
                        (cutoffs[0], cursor.gap, cutoffs[2], cutoffs[3]),
                    )
                    cursor.advance()
                    continue
                messages.append(
                    f"{cursor.intro_msg} | {cursor.gap_msg} | "
                    f"question about adjacent or space gap, observed "
                    f"'{cursor.gap_chars_escaped}'"
                )
                return messages

            # Space
            if cutoffs[1] <= cursor.gap <= cutoffs[2]:
                if cursor.gap_chars != cursor.expected_space:
                    self._replace_gap_text(cursor, cursor.expected_space)
                cursor.advance()
                continue

            # Space or tab needs human judgment
            if cutoffs[2] < cursor.gap < cutoffs[3]:
                if (
                    cursor.gap == cutoffs[2] + 1
                    and cursor.gap_chars == cursor.expected_space
                ):
                    self.update_pair_gaps(
                        cursor.char_pair,
                        (cutoffs[0], cutoffs[1], cursor.gap, cutoffs[3]),
                    )
                    cursor.advance()
                    continue
                if (
                    cursor.gap == cutoffs[3] - 1
                    and cursor.gap_chars == cursor.expected_tab
                ):
                    self.update_pair_gaps(
                        cursor.char_pair,
                        (cutoffs[0], cutoffs[1], cutoffs[2], cursor.gap),
                    )
                    cursor.advance()
                    continue
                messages.append(
                    f"{cursor.intro_msg} | {cursor.gap_msg} | "
                    f"question about space or tab gap, observed "
                    f"'{cursor.gap_chars_escaped}'"
                )
                return messages

            # Tab
            if cutoffs[3] <= cursor.gap:
                if cursor.gap_chars != cursor.expected_tab:
                    self._replace_gap_text(cursor, cursor.expected_tab)
                cursor.advance()
                continue

        return messages

    def _replace_gap_text(self, cursor: GapCursor, replacement: str):
        """Replace the current gap text in a subtitle.

        Arguments:
            cursor: prepared gap cursor
            replacement: replacement gap text
        """
        replacement_escaped = replacement.replace(chr(10), "\\n")
        logger.info(
            f"{cursor.intro_msg} | {cursor.gap_msg} | corrected gap text from "
            f"'{cursor.gap_chars_escaped}' to '{replacement_escaped}'"
        )
        text = cursor.sub.text_with_newline
        start_idx = cursor.char_1_idx + 1
        end_idx = cursor.char_2_idx
        updated_text = f"{text[:start_idx]}{replacement}{text[end_idx:]}"
        cursor.sub.text = updated_text.replace("\n", "\\N")
        cursor.char_2_idx = start_idx + len(replacement)
        cursor.gap_chars = replacement

    def update_char_dims(self, char: str, dims: tuple[int, ...]):
        """Update char dims and save.

        Arguments:
            char: Character
            dims: Dimensions including width, height, gap values
        """
        n = (len(dims) + 1) // 3
        dims_set = self.char_dims_by_n[n].setdefault(char, set())
        if dims in dims_set:
            return
        dims_set.add(dims)
        if self._recording is not None:
            self._recording.dimensions.append((char, dims))
        self._training_revision += 1
        self._character_revisions[char] = self._training_revision
        logger.info(f"Added ({char}, {dims})")
        if self.dev:
            output_char_dims = self.char_dims_by_n[n]
        else:
            output_char_dims = self.user_char_dims_by_n.setdefault(n, {})
            output_char_dims.setdefault(char, set()).add(dims)
        save_char_dims(output_char_dims, self._char_dims_path(n))

    def update_char_grp_dims(self, group: str, dims: tuple[int, ...]):
        """Save the dimensions of a single box shared by adjacent characters.

        Arguments:
            group: adjacent characters sharing the box
            dims: width and height of the box
        Raises:
            ValueError: if the selection is not one box and multiple adjacent characters
        """
        if len(group) < 2 or any(char.isspace() for char in group) or len(dims) != 2:
            raise ValueError("Select one box and at least two adjacent characters.")
        n = len(group)
        dims_set = self.char_grp_dims_by_n.setdefault(n, {}).setdefault(group, set())
        if dims in dims_set:
            return
        dims_set.add(dims)
        if self._recording is not None:
            self._recording.dimensions.append((group, dims))
        self._training_revision += 1
        self._character_revisions[group[0]] = self._training_revision
        if n == 2:
            self._gap_revisions[(group[0], group[1])] = self._training_revision
        logger.info(f"Added ({group}, {dims})")
        if self.dev:
            output_char_grp_dims = self.char_grp_dims_by_n
        else:
            output_char_grp_dims = self.user_char_grp_dims_by_n
            output_char_grp_dims.setdefault(n, {}).setdefault(group, set()).add(dims)
        save_char_grp_dims(output_char_grp_dims, self._char_grp_dims_path())

    def update_pair_gaps(
        self, char_pair: tuple[str, str], cutoffs: tuple[int, int, int, int]
    ):
        """Update char pair gaps and save.

        Arguments:
            char_pair: character pair
            cutoffs: cutoffs
        """
        previous_cutoffs = self.char_pair_gaps.get(char_pair)
        if previous_cutoffs == cutoffs:
            return
        if self._recording is not None:
            self._recording.gaps.setdefault(
                char_pair, (previous_cutoffs, self.user_char_pair_gaps.get(char_pair))
            )
        if cutoffs == get_default_char_pair_cutoffs(*char_pair):
            self.char_pair_gaps[char_pair] = cutoffs
            if previous_cutoffs is None:
                return
            self._training_revision += 1
            self._gap_revisions[char_pair] = self._training_revision
            if self.dev:
                output_char_pair_gaps = self.char_pair_gaps
            elif char_pair in self.user_char_pair_gaps:
                self.user_char_pair_gaps.pop(char_pair, None)
                output_char_pair_gaps = self.user_char_pair_gaps
            else:
                return
            save_char_pair_gaps(output_char_pair_gaps, self._char_pair_gaps_path())
            return
        self.char_pair_gaps[char_pair] = cutoffs
        self._training_revision += 1
        self._gap_revisions[char_pair] = self._training_revision
        logger.info(f"Added ({char_pair}, {cutoffs})")
        if self.dev:
            output_char_pair_gaps = self.char_pair_gaps
        else:
            self.user_char_pair_gaps[char_pair] = cutoffs
            output_char_pair_gaps = self.user_char_pair_gaps
        save_char_pair_gaps(output_char_pair_gaps, self._char_pair_gaps_path())

    def _char_dims_path(self, n: int) -> Path:
        """Get a character-dimensions CSV path.

        Arguments:
            n: character count represented by the dimensions
        Returns:
            character-dimensions CSV path
        """
        return self._data_output_dir_path() / f"char_dims_{n}.csv"

    def _char_grp_dims_path(self) -> Path:
        """Get the character-group-dimensions CSV path.

        Returns:
            character-group-dimensions CSV path
        """
        return self._data_output_dir_path() / "char_grp_dims.csv"

    def _char_pair_gaps_path(self) -> Path:
        """Get the character-pair-gaps CSV path.

        Returns:
            character-pair-gaps CSV path
        """
        return self._data_output_dir_path() / "char_pair_gaps.csv"

    def _data_output_dir_path(self) -> Path:
        """Get validation data directory to which updates should be written.

        Returns:
            validation data directory
        """
        # If in dev mode, write directly into repo
        if self.dev:
            return val_input_dir_path(package_root / "data/ocr")

        # Otherwise write to runtime data
        self.validation_data_dir_path.mkdir(parents=True, exist_ok=True)
        return self.validation_data_dir_path


def _can_extend_hanzi(
    sub: ImageSubtitle, left: Bbox, right: Bbox, font_height: int
) -> bool:
    """Check whether the next box could be another part of this Hanzi.

    Arguments:
        sub: subtitle containing the original image
        left: combined boxes selected so far
        right: next candidate box
        font_height: estimated character height in pixels
    Returns:
        whether the boxes are close or joined by a faint stroke
    """
    gap = right.x1 - left.x2
    top = min(left.y1, right.y1)
    bottom = max(left.y2, right.y2)
    if gap < 0 or bottom - top > 1.25 * font_height:
        return False

    # Ends are exclusive, so a detached stroke tip can touch the next row
    if (
        gap <= max(2, 0.15 * font_height)
        and right.y1 <= left.y2
        and left.y1 <= right.y2
    ):
        return True

    # A thin stroke can miss the fill mask, leaving only its tips and intersections
    grayscale, alpha = get_grayscale_and_alpha_arrs(sub.img)
    fill, outline = get_fill_and_outline_colors(grayscale, alpha)
    region = (slice(top, bottom), slice(left.x2, right.x1))
    shades = grayscale[region]
    if not shades.size or shades.shape[1] != gap:
        return False
    faint = (alpha[region] > 0) & (shades > (fill + outline) / 2) & (shades < fill)
    return bool(faint.any(axis=0).all())


def _has_trailing_stroke_tip(cursor: CharCursor) -> bool:
    """Check whether a tiny box continues a Hanzi stroke across a faint gap.

    Arguments:
        cursor: current character and unmerged boxes
    Returns:
        whether a visible stroke connects the two boxes on the same row
    """
    boxes = cursor.bbox_grp(2)
    if len(boxes) != 2 or not RE_HANZI.fullmatch(cursor.char):
        return False
    body, tip = boxes
    gap = tip.x1 - body.x2
    if not 0 < gap <= 2 or max(tip.width, tip.height) > 0.15 * body.height:
        return False
    top = max(body.y1, tip.y1)
    bottom = min(body.y2, tip.y2)
    if top >= bottom:
        return False

    # Include one column of each box to distinguish a stroke from nearby punctuation
    grayscale, alpha = get_grayscale_and_alpha_arrs(cursor.sub.img)
    fill, outline = get_fill_and_outline_colors(grayscale, alpha)
    region = (slice(top, bottom), slice(body.x2 - 1, tip.x1 + 1))
    visible = (alpha[region] > 0) & (grayscale[region] > (fill + outline) / 2)
    return visible.shape[1] == gap + 2 and bool(visible.all(axis=1).any())
