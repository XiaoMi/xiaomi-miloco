# Copyright (C) 2026 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""数码变焦/入口缩放的纯函数测试（短边对齐）。"""

from __future__ import annotations

import numpy as np
import pytest
from miloco.perception.digital_zoom import apply_digital_zoom, parse_zoom_rect


def _frame(h: int, w: int) -> np.ndarray:
    return np.zeros((h, w, 3), dtype=np.uint8)


def test_high_res_full_frame_aligned_to_short_edge():
    src = _frame(2160, 3840)
    out = apply_digital_zoom(src, zoom=1.0, output_short_edge=480)
    assert out.shape[:2] == (480, 853)
    assert out.flags.c_contiguous
    assert not np.shares_memory(out, src)


def test_zoom_keeps_pipeline_size():
    src = _frame(2160, 3840)
    out = apply_digital_zoom(
        src, zoom=2.0, center_x=0.5, center_y=0.5, output_short_edge=480
    )
    assert out.shape[:2] == (480, 853)


def test_zoom_crop_content_follows_center():
    src = np.zeros((2160, 3840, 3), dtype=np.uint8)
    src[1000:1200, 2000:2200] = 255
    centered = apply_digital_zoom(
        src, zoom=2.0, center_x=0.5, center_y=0.5, output_short_edge=480
    )
    corner = apply_digital_zoom(
        src, zoom=2.0, center_x=0.1, center_y=0.1, output_short_edge=480
    )
    assert centered.any()
    assert not corner.any()


def test_passthrough_when_frame_fits_target_box():
    src = _frame(480, 848)
    out = apply_digital_zoom(src, zoom=1.0, output_short_edge=480)
    assert out is src


def test_low_res_zoom_upscales_short_edge_to_target():
    src = _frame(480, 848)
    out = apply_digital_zoom(src, zoom=2.0, output_short_edge=480)
    # crop 424x240 -> short edge 240 -> upscale 2x -> 848x480
    assert out.shape[:2] == (480, 848)
    assert not np.shares_memory(out, src)


def test_zoom_is_clamped_to_max():
    src = _frame(2160, 3840)
    out = apply_digital_zoom(src, zoom=1e9, output_short_edge=480)
    # crop 240x135 -> short edge 135 -> upscale to 480 -> 853x480
    assert out.shape[:2] == (480, 853)


def test_parse_zoom_rect():
    assert parse_zoom_rect("0.1,0.2,0.3,0.4") == (0.1, 0.2, 0.3, 0.4)
    assert parse_zoom_rect([0, 0, 1, 1]) == (0.0, 0.0, 1.0, 1.0)
    assert parse_zoom_rect("") is None
    assert parse_zoom_rect(None) is None
    assert parse_zoom_rect("0.1,0.2,0.3") is None
    assert parse_zoom_rect("a,b,c,d") is None
    # 越界值被夹到帧内
    assert parse_zoom_rect("0.8,0.8,0.4,0.4") == pytest.approx((0.8, 0.8, 0.2, 0.2))


def test_rect_crop_content_and_size():
    src = np.zeros((2160, 3840, 3), dtype=np.uint8)
    src[1080:1200, 1920:2040] = 255  # inside the centre-half rect
    out = apply_digital_zoom(
        src, rect=(0.25, 0.25, 0.5, 0.5), output_short_edge=480
    )
    assert out.shape[:2] == (480, 853)
    assert out.any()
    outside = apply_digital_zoom(
        src, rect=(0.0, 0.0, 0.2, 0.2), output_short_edge=480
    )
    assert not outside.any()


def test_rect_keeps_arbitrary_aspect():
    src = np.zeros((2160, 3840, 3), dtype=np.uint8)
    out = apply_digital_zoom(
        src, rect=(0.1, 0.2, 0.2, 0.4), output_short_edge=480
    )
    # crop 768x864, target box 960x480 -> height-limited -> 427x480
    assert out.shape[:2] == (480, 427)


def test_wide_rect_keeps_aspect():
    src = np.zeros((2160, 3840, 3), dtype=np.uint8)
    out = apply_digital_zoom(
        src, rect=(0.0, 0.4, 0.5, 0.1), output_short_edge=480
    )
    # crop 1920x216, target box 960x480 -> width-limited -> 960x108
    assert out.shape[:2] == (108, 960)
