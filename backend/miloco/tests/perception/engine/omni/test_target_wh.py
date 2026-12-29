# Copyright (C) 2026 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""Omni 视觉目标网格：按比例缩放进 2*short_edge × short_edge 目标框。"""

from miloco.perception.engine.omni.prompt_builder import _encode_target_wh


def test_target_wh_fits_target_box():
    assert _encode_target_wh(853, 480, 512) == (908, 512)
    assert _encode_target_wh(1280, 720, 512) == (910, 512)
    assert _encode_target_wh(3840, 2160, 512) == (910, 512)
    assert _encode_target_wh(720, 1280, 512) == (288, 512)
    # 源比目标框小时也放大到贴住一边
    assert _encode_target_wh(360, 240, 512) == (768, 512)
    # 超宽画面被宽度上限（2×高度）钳住
    assert _encode_target_wh(1920, 216, 512) == (1024, 114)
