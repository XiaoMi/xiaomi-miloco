# Copyright (C) 2026 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""窗口 ready 的可选轨道：拾音关闭时 audio 不参与等待。"""

from __future__ import annotations

from miloco.perception.collect.stream_buffer import MultiTrackSyncBuffer


def test_video_only_required_tracks_skips_audio_settle():
    buf = MultiTrackSyncBuffer(
        ["video", "audio"],
        window_ms=100,
        window_settle_ms=500,
        required_tracks=lambda: {"video"},
    )
    # 窗口 0 是 video 的首个 partial 窗口，会被跳过。
    buf.put("video", b"v", 10, 10)
    # 窗口 100 只有 video，没有 audio。
    buf.put("video", b"v", 110, 110)
    # 210 已过窗口 100 的 end=200；required={"video"} 应立即可 ready。
    buf.put("video", b"v", 210, 210)
    assert buf.ready_count == 1


def test_default_required_tracks_still_waits_for_audio():
    buf = MultiTrackSyncBuffer(
        ["video", "audio"],
        window_ms=100,
        window_settle_ms=500,
    )
    buf.put("video", b"v", 10, 10)
    buf.put("video", b"v", 110, 110)
    buf.put("video", b"v", 210, 210)
    # 默认要求 video+audio；audio 没来，必须等 settle(500ms)。
    assert buf.ready_count == 0
    buf.put("video", b"v", 710, 710)
    assert buf.ready_count >= 1


def test_dynamic_required_tracks_can_reenable_audio():
    required = {"video"}
    buf = MultiTrackSyncBuffer(
        ["video", "audio"],
        window_ms=100,
        window_settle_ms=500,
        required_tracks=lambda: required,
    )
    buf.put("video", b"v", 10, 10)
    buf.put("video", b"v", 110, 110)
    buf.put("video", b"v", 210, 210)
    assert buf.ready_count == 1

    # 拾音重新打开后，后续窗口必须同时有 audio；这里不再 put audio，
    # 下一个窗口只能等 settle。
    required = {"video", "audio"}
    buf.put("video", b"v", 310, 310)
    buf.put("video", b"v", 410, 410)
    before = buf.ready_count
    buf.put("video", b"v", 910, 910)
    assert buf.ready_count > before
