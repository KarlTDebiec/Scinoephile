#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Tests of OCR validation manager behavior."""

from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image, ImageDraw
from pytest import LogCaptureFixture, MonkeyPatch, mark

from scinoephile.image.bbox import Bbox
from scinoephile.image.bboxes import get_bboxes
from scinoephile.image.ocr.validation import MAX_CHAR_DIM_BBOXES, ValidationManager
from scinoephile.image.ocr.validation.char_cursor import CharCursor
from scinoephile.image.subtitles import ImageSeries, ImageSubtitle


@mark.parametrize("prefix", [(45, 48), (47, 49)], ids=["similar", "exact"])
def test_match_character_prefers_complete_shape_to_prefix(
    tmp_path: Path, prefix: tuple[int, int]
):
    """Keep the right tip of 是 with its body when 什 follows.

    Arguments:
        tmp_path: isolated validation data
        prefix: known shape matching only the first box
    """
    manager = _prepared_manager(tmp_path)
    manager.char_dims_by_n[1]["是"] = {prefix}
    manager.char_dims_by_n[2]["是"] = {(47, 49, 1, 2, 1)}
    manager.char_dims_by_n[3]["什"] = {(17, 52, 14, 4, 51, 9, 6, 3)}
    sub = _series("是什").events[0]
    img = Image.new("LA", (175, 58), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((63, 4, 109, 52), fill=(218, 255))
    img.putpixel((110, 49), (206, 255))
    draw.line((111, 49, 112, 49), fill=(218, 255))
    draw.rectangle((120, 2, 136, 53), fill=(218, 255))
    draw.rectangle((151, 3, 154, 53), fill=(218, 255))
    draw.rectangle((164, 19, 169, 21), fill=(218, 255))
    sub.img = img
    sub.bboxes = get_bboxes(img)
    cursor = CharCursor(sub=sub, sub_idx=0)

    assert manager.match_char_dims(cursor)
    assert cursor.bboxes[0] == Bbox(63, 113, 4, 53)
    assert manager.match_char_dims(cursor)
    assert cursor.bboxes[1] == Bbox(120, 170, 2, 54)
    assert len(cursor.bboxes) == 2
    assert manager.training_revision == 0


@mark.parametrize("connected", [True, False])
def test_match_character_checks_for_faint_trailing_tip(tmp_path: Path, connected: bool):
    """Leave a new stroke tip for review instead of learning a short prefix.

    Arguments:
        tmp_path: isolated validation data
        connected: whether the tiny box continues the first character's stroke
    """
    manager = _prepared_manager(tmp_path)
    manager.char_dims_by_n[1]["是"] = {(45, 48)}
    sub = _series("是什").events[0]
    img = Image.new("LA", (112, 54), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 2, 46, 50), fill=(218, 255))
    if connected:
        img.putpixel((47, 47), (206, 255))
    draw.line((48, 47, 49, 47), fill=(218, 255))
    draw.rectangle((57, 1, 106, 52), fill=(218, 255))
    sub.img = img
    sub.bboxes = get_bboxes(img)
    cursor = CharCursor(sub=sub, sub_idx=0)

    if connected:
        assert not manager.match_char_dims(cursor)
        assert manager.suggest_char_n_bboxes(cursor) == 2
        assert manager.training_revision == 0
    else:
        assert manager.match_char_dims(cursor)
        assert cursor.bbox_idx == 1
        assert cursor.bboxes[1].width == 2


@mark.parametrize(
    ("left_size", "gap", "matches"),
    [((16, 59), 5, True), ((16, 59), 3, False), ((13, 62), 5, False)],
    ids=["different-examples", "unknown-gap", "unmatched-box-shape"],
)
def test_match_character_uses_approved_boxes_and_gaps_independently(
    tmp_path: Path, left_size: tuple[int, int], gap: int, matches: bool
):
    """Match box shapes as pairs and allow the gap to match a different example.

    Arguments:
        tmp_path: temporary directory path
        left_size: measured left box width and height
        gap: measured gap between the boxes
        matches: whether the proposed configuration should be accepted
    """
    manager = _prepared_manager(tmp_path)
    manager.char_dims_by_n[2]["泪"] = {(15, 59, 8, 32, 57), (17, 61, 6, 36, 60)}
    width, height = left_size
    right_start = width + gap
    sub = _series("泪").events[0]
    sub.bboxes = [Bbox(0, width, 0, height), Bbox(right_start, right_start + 33, 0, 57)]
    cursor = CharCursor(sub=sub, sub_idx=0)

    assert manager.match_char_dims(cursor) is matches
    if matches:
        assert cursor.char_idx == cursor.bbox_idx == len(cursor.bboxes) == 1


def test_validate_confident_space_gap_updates_text(
    tmp_path: Path, monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
):
    """Test confident space gap mismatches are corrected without warning.

    Arguments:
        tmp_path: temporary directory path
        monkeypatch: pytest monkeypatch fixture
        caplog: pytest log-capture fixture
    """
    monkeypatch.setattr(
        "scinoephile.image.ocr.validation.validation_manager.get_bboxes",
        lambda img: [Bbox(0, 10, 0, 20), Bbox(18, 28, 0, 20)],
    )
    manager = _prepared_manager(tmp_path)
    series = _series("AB")
    caplog.set_level(logging.WARNING)

    output = manager.validate(series)

    assert output.events[0].text == "A B"
    assert _warning_messages(caplog) == []


def test_validate_confident_adjacent_gap_updates_text(
    tmp_path: Path, monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
):
    """Test confident adjacent gap mismatches are corrected without warning.

    Arguments:
        tmp_path: temporary directory path
        monkeypatch: pytest monkeypatch fixture
        caplog: pytest log-capture fixture
    """
    monkeypatch.setattr(
        "scinoephile.image.ocr.validation.validation_manager.get_bboxes",
        lambda img: [Bbox(0, 10, 0, 20), Bbox(11, 21, 0, 20)],
    )
    manager = _prepared_manager(tmp_path)
    series = _series("A B")
    caplog.set_level(logging.WARNING)

    output = manager.validate(series)

    assert output.events[0].text == "AB"
    assert _warning_messages(caplog) == []


def test_validate_confident_tab_gap_updates_newline_to_tab(
    tmp_path: Path, monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
):
    """Test confident tab gap replaces an OCR newline without warning.

    Arguments:
        tmp_path: temporary directory path
        monkeypatch: pytest monkeypatch fixture
        caplog: pytest log-capture fixture
    """
    monkeypatch.setattr(
        "scinoephile.image.ocr.validation.validation_manager.get_bboxes",
        lambda img: [Bbox(0, 10, 0, 20), Bbox(32, 42, 0, 20)],
    )
    manager = _prepared_manager(tmp_path)
    series = _series("A\\NB")
    caplog.set_level(logging.WARNING)

    output = manager.validate(series)

    assert output.events[0].text == "A    B"
    assert _warning_messages(caplog) == []


def test_validate_ambiguous_gap_warns_without_updating_text(
    tmp_path: Path, monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
):
    """Test ambiguous gaps warn and leave the subtitle text unchanged.

    Arguments:
        tmp_path: temporary directory path
        monkeypatch: pytest monkeypatch fixture
        caplog: pytest log-capture fixture
    """
    monkeypatch.setattr(
        "scinoephile.image.ocr.validation.validation_manager.get_bboxes",
        lambda img: [Bbox(0, 10, 0, 20), Bbox(14, 24, 0, 20)],
    )
    manager = _prepared_manager(tmp_path)
    series = _series("AB")
    caplog.set_level(logging.WARNING)

    output = manager.validate(series)

    assert output.events[0].text == "AB"
    assert _warning_messages(caplog) == [
        "Sub    1 | Char  1 | AB | 'A,B' -> 4 | "
        "question about adjacent or space gap, observed ''"
    ]


@mark.parametrize(
    ("char", "boxes", "expected"),
    [
        (
            "怕",
            [
                Bbox(0, 6, 12, 29),
                Bbox(11, 14, 0, 55),
                Bbox(18, 23, 12, 23),
                Bbox(28, 56, 0, 55),
            ],
            4,
        ),
        ("副", [Bbox(0, 34, 2, 54), Bbox(39, 54, 0, 54), Bbox(65, 122, 0, 55)], 2),
        (
            "人",
            [Bbox(119, 120, 53, 54), Bbox(121, 171, 3, 53), Bbox(179, 185, 40, 50)],
            2,
        ),
        ("人", [Bbox(0, 1, 0, 1), Bbox(2, 52, 1, 51)], 2),
        ("人", [Bbox(0, 1, 0, 1), Bbox(2, 52, 2, 52)], 1),
        (
            "利",
            [
                Bbox(0, 30, 0, 55),
                Bbox(36, 39, 7, 40),
                Bbox(41, 53, 0, 55),
                Bbox(65, 121, 0, 55),
            ],
            3,
        ),
        ("怕", [Bbox(0, 6, 20, 70), Bbox(12, 100, 0, 100), Bbox(120, 220, 0, 100)], 2),
        ("怕", [Bbox(0, 6, 0, 55), Bbox(30, 85, 0, 55)], 1),
        ("怕", [Bbox(0, 6, 0, 55), Bbox(10, 60, 75, 130)], 1),
        ("怕", [Bbox(0, 20, 0, 55), Bbox(25, 70, 0, 55)], 1),
        ("怕", [Bbox(0, 55, 0, 55), Bbox(57, 63, 0, 55)], 1),
        ("A", [Bbox(0, 6, 0, 55), Bbox(8, 55, 0, 55)], 1),
    ],
)
def test_suggest_hanzi_components(
    tmp_path: Path, char: str, boxes: list[Bbox], expected: int
):
    """Suggest components without crossing glyph or line boundaries.

    Arguments:
        tmp_path: temporary directory path
        char: character being reviewed
        boxes: detected component rectangles
        expected: initial number of selected rectangles
    """
    manager = _prepared_manager(tmp_path)
    sub = _series(char).events[0]
    sub.bboxes = list(boxes)
    cursor = CharCursor(sub=sub, sub_idx=0)

    assert manager.suggest_char_n_bboxes(cursor) == expected


@mark.parametrize(
    ("bridge", "expected"), [((165, 255), 3), ((33, 255), 1), ((165, 0), 1)]
)
def test_suggest_hanzi_with_faint_stroke(
    tmp_path: Path, bridge: tuple[int, int], expected: int
):
    """Only a visible horizontal stroke should bridge the wide gaps in 十.

    Arguments:
        tmp_path: isolated validation data
        bridge: grayscale and alpha of the horizontal stroke
        expected: number of proposed boxes
    """
    manager = _prepared_manager(tmp_path)
    sub = _series("十秒").events[0]
    img = Image.new("LA", (110, 52), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.line((0, 21, 49, 21), fill=bridge)
    draw.point((0, 21), fill=(218, 255))
    draw.rectangle((23, 0, 26, 50), fill=(218, 255))
    draw.rectangle((44, 18, 49, 20), fill=(218, 255))
    draw.rectangle((58, 0, 107, 50), fill=(218, 255))
    sub.img = img
    sub.bboxes = get_bboxes(img)

    assert len(sub.bboxes) == 4
    assert manager.suggest_char_n_bboxes(CharCursor(sub=sub, sub_idx=0)) == expected
    assert len(sub.bboxes) == 4
    assert manager.training_revision == 0


def test_suggest_respects_known_narrow_hanzi(tmp_path: Path):
    """Keep an intentionally narrow Hanzi from swallowing the next character.

    Arguments:
        tmp_path: temporary directory path
    """
    manager = _prepared_manager(tmp_path)
    manager.char_dims_by_n[1]["丨"] = {(6, 55)}
    sub = _series("丨怕").events[0]
    sub.bboxes = [Bbox(0, 6, 0, 55), Bbox(8, 55, 0, 55)]

    assert manager.suggest_char_n_bboxes(CharCursor(sub=sub, sub_idx=0)) == 1


def test_validate_groups_at_both_ends(
    tmp_path: Path, monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
):
    """Measure only the external gap between groups, including a final shared box.

    Arguments:
        tmp_path: isolated validation data
        monkeypatch: deterministic box measurements
        caplog: validation warnings
    """
    monkeypatch.setattr(
        "scinoephile.image.ocr.validation.validation_manager.get_bboxes",
        lambda img: [Bbox(0, 16, 0, 20), Bbox(24, 39, 0, 20)],
    )
    manager = _prepared_manager(tmp_path)
    manager.update_char_grp_dims("ff", (16, 20))
    manager.update_char_grp_dims("ffA", (16, 20))
    manager.update_char_grp_dims("Br", (15, 20))
    output = manager.validate(_series("ffABr"))
    assert output.events[0].text == "ffA Br"
    assert _warning_messages(caplog) == []


def _prepared_manager(tmp_path: Path) -> ValidationManager:
    """Create a validation manager prepared for A/B gap tests.

    Arguments:
        tmp_path: pytest temporary directory path
    Returns:
        prepared validation manager
    """
    manager = ValidationManager(validation_data_dir_path=tmp_path / "cache")
    manager.char_dims_by_n = {n: {} for n in range(1, MAX_CHAR_DIM_BBOXES + 1)}
    manager.char_dims_by_n[1]["A"] = {(10, 20)}
    manager.char_dims_by_n[1]["B"] = {(10, 20)}
    manager.char_grp_dims_by_n = {}
    manager.char_pair_gaps = {("A", "B"): (2, 6, 12, 20)}
    return manager


def _series(text: str) -> ImageSeries:
    """Create a one-subtitle image series.

    Arguments:
        text: subtitle text
    Returns:
        one-subtitle image series
    """
    return ImageSeries(
        events=[
            ImageSubtitle(
                start=1000,
                end=2000,
                img=Image.new("LA", (40, 24), (255, 255)),
                text=text,
            )
        ]
    )


def _warning_messages(caplog: LogCaptureFixture) -> list[str]:
    """Get warning messages from a log capture fixture.

    Arguments:
        caplog: pytest log capture fixture
    Returns:
        warning messages
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
