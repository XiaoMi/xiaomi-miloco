# Copyright (C) 2026 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""按摄像头独立的框选变焦：配置校验 + 入口查找优先级。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from miloco.perception.collect import camera_adapter
from miloco.perception.engine.config import InputConfig


def _settings(input_cfg: dict) -> SimpleNamespace:
    return SimpleNamespace(
        perception=SimpleNamespace(engine={"input": input_cfg})
    )


def test_input_config_accepts_per_camera_rects():
    cfg = InputConfig(
        digital_zoom_rects={
            "camA": "0.1,0.2,0.3,0.4",
            "camB": "",
        }
    )
    assert cfg.digital_zoom_rects["camA"] == "0.1,0.2,0.3,0.4"
    assert cfg.digital_zoom_rects["camB"] == ""


@pytest.mark.parametrize(
    "rects",
    [
        {"": "0.1,0.2,0.3,0.4"},
        {"camA": "bad"},
        {"camA": "1.0,0.0,0.1,0.1"},
    ],
)
def test_input_config_rejects_bad_per_camera_rects(rects):
    with pytest.raises(ValueError):
        InputConfig(digital_zoom_rects=rects)


def test_per_camera_rect_overrides_global(monkeypatch):
    cfg = {
        "digital_zoom": 2.0,
        "digital_zoom_x": 0.25,
        "digital_zoom_y": 0.75,
        "digital_zoom_rect": "0.0,0.0,1.0,1.0",
        "digital_zoom_rects": {
            "camA": "0.1,0.2,0.3,0.4",
            "camB": "",
        },
        "video_short_edge": 512,
    }
    monkeypatch.setattr(
        camera_adapter, "get_settings", lambda: _settings(cfg)
    )

    zoom, cx, cy, edge, rect = camera_adapter._zoom_inputs("camA")
    assert (zoom, cx, cy) == (1.0, 0.5, 0.5)
    assert edge == 512
    assert rect == pytest.approx((0.1, 0.2, 0.3, 0.4))

    # 显式空串：该机位不裁切，也不回落到全局中心变焦。
    zoom, cx, cy, _edge, rect = camera_adapter._zoom_inputs("camB")
    assert (zoom, cx, cy) == (1.0, 0.5, 0.5)
    assert rect is None

    # 没有独立条目的机位仍走全局值。
    zoom, cx, cy, _edge, rect = camera_adapter._zoom_inputs("camC")
    assert (zoom, cx, cy) == (2.0, 0.25, 0.75)
    assert rect == (0.0, 0.0, 1.0, 1.0)


def test_per_camera_rect_lookup_uses_physical_did_for_channels(monkeypatch):
    cfg = {
        "digital_zoom_rects": {"camA": "0.1,0.2,0.3,0.4"},
        "video_short_edge": 512,
    }
    monkeypatch.setattr(
        camera_adapter, "get_settings", lambda: _settings(cfg)
    )

    _zoom, _cx, _cy, _edge, rect = camera_adapter._zoom_inputs("camA:ch1")
    assert rect == pytest.approx((0.1, 0.2, 0.3, 0.4))
