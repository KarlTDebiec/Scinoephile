#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Regression coverage for the combined default OCR fusion reference corpus."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from scinoephile.core import Language
from scinoephile.core.llms import LLMProvider
from scinoephile.core.subtitles import Series, Subtitle
from scinoephile.workflows.ocr_fusion import fuse_ocr_series


def test_default_traditional_chinese_references_are_usable(tmp_path: Path):
    """Fuse a shared reference using the combined default corpus without an API call.

    Arguments:
        tmp_path: temporary cache directory path
    """
    provider = Mock(
        spec=LLMProvider,
        cache_identity={"implementation": "test"},
        completion_metrics=[],
    )
    lens = Series(events=[Subtitle(start=1000, end=2000, text="誰\n？")])
    paddle = Series(events=[Subtitle(start=1000, end=2000, text="誰？")])
    output = fuse_ocr_series(
        lens,
        paddle,
        language=Language.zho_hant,
        provider=provider,
        cache_root_path=tmp_path,
    )
    assert [subtitle.text for subtitle in output] == ["誰？"]
    provider.chat_completion.assert_not_called()
