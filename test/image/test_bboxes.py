#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Tests of image bbox extraction."""

from __future__ import annotations

from PIL import Image, ImageDraw

from scinoephile.image.bbox import Bbox
from scinoephile.image.bboxes import get_bboxes


def test_get_bboxes_ignores_common_dark_shadow():
    """Keep the gap between two light strokes even when the shadow spans both."""
    img = Image.new("LA", (16, 12), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((2, 2, 14, 10), fill=(33, 255))
    draw.rectangle((3, 3, 5, 8), fill=(218, 255))
    draw.rectangle((9, 3, 11, 8), fill=(218, 255))
    img.putpixel((15, 11), (255, 255))

    assert get_bboxes(img) == [
        Bbox(x1=3, x2=6, y1=3, y2=9),
        Bbox(x1=9, x2=12, y1=3, y2=9),
    ]


def test_get_bboxes_merges_line_components_at_minimum_gap():
    """Test component lines separated by the minimum gap are grouped together."""
    img = _make_mask_img(size=(10, 70), rects=[(2, 0, 7, 4), (2, 10, 7, 64)])

    assert get_bboxes(img) == [Bbox(x1=2, x2=8, y1=0, y2=65)]


def test_get_bboxes_preserves_full_height_lines_at_minimum_gap():
    """Test full-height lines separated by the minimum gap remain separate."""
    img = _make_mask_img(size=(10, 70), rects=[(2, 0, 7, 29), (2, 35, 7, 64)])

    assert get_bboxes(img) == [
        Bbox(x1=2, x2=8, y1=0, y2=30),
        Bbox(x1=2, x2=8, y1=35, y2=65),
    ]


def test_get_bboxes_preserves_chained_small_line_merges():
    """Test chained line merges preserve all accumulated stroke bands."""
    img = _make_mask_img(
        size=(10, 60), rects=[(2, 0, 7, 4), (2, 9, 7, 13), (2, 18, 7, 54)]
    )

    assert get_bboxes(img) == [Bbox(x1=2, x2=8, y1=0, y2=55)]


def test_get_bboxes_preserves_separate_tips_across_faint_stroke():
    """Leave two clear components for the validator to group or separate."""
    img = Image.new("LA", (56, 12), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.line((2, 6, 53, 6), fill=(194, 255))
    draw.rectangle((2, 3, 7, 6), fill=(218, 255))
    draw.rectangle((48, 3, 53, 6), fill=(218, 255))

    assert get_bboxes(img) == [
        Bbox(x1=2, x2=8, y1=3, y2=7),
        Bbox(x1=48, x2=54, y1=3, y2=7),
    ]


def test_get_bboxes_recovers_faint_horizontal_stroke():
    """Measure the full 一 when only the right tip reaches the fill color."""
    img = Image.new("LA", (88, 58), (16, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((2, 3, 10, 54), fill=(218, 255))
    draw.rectangle((77, 3, 85, 54), fill=(218, 255))
    draw.line((12, 26, 17, 26), fill=(194, 0))
    draw.line((18, 26, 69, 26), fill=(194, 255))
    draw.rectangle((63, 24, 68, 26), fill=(218, 255))
    draw.line((19, 29, 71, 29), fill=(33, 255))

    assert get_bboxes(img) == [
        Bbox(x1=2, x2=11, y1=3, y2=55),
        Bbox(x1=18, x2=70, y1=24, y2=27),
        Bbox(x1=77, x2=86, y1=3, y2=55),
    ]


def _make_mask_img(
    size: tuple[int, int], rects: list[tuple[int, int, int, int]]
) -> Image.Image:
    """Build a transparent LA image with white inclusive rectangles.

    Arguments:
        size: image size
        rects: rectangle bounds to draw
    Returns:
        image with white mask rectangles
    """
    img = Image.new("LA", size, (0, 0))
    draw = ImageDraw.Draw(img)
    for rect in rects:
        draw.rectangle(rect, fill=(255, 255))
    return img
