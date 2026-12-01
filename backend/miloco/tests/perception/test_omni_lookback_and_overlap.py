"""2s 窗口 + 4s omni 回看 + 同相机窗口重叠的定向测试。"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest
from miloco.config.settings import PerceptionSettings
from miloco.perception.collect.stream_buffer import MultiTrackSyncBuffer
from miloco.perception.engine.config import InputConfig, PerceptionConfig
from miloco.perception.engine.pipeline import (
    _build_omni_packet,
    _sample_lookback_frames,
)
from miloco.perception.engine.types import (
    AudioAnalysis,
    AudioType,
    FrameInfo,
    IdentityPacket,
    MotionState,
)
from miloco.perception.inference_admission import InferenceAdmission
from miloco.perception.per_camera_scheduler import PerCameraScheduler
from miloco.perception.schema import CameraConnection, DeviceData
from miloco.perception.types import (
    DeviceSnapshot,
    PerceptionDevice,
    VideoFrame,
    VideoStream,
)


def _frame(marker: int) -> np.ndarray:
    return np.full((8, 8, 3), marker, dtype=np.uint8)


def _video_stream(start_ms: float, step_ms: float, markers: list[int]) -> VideoStream:
    return VideoStream(
        frames=[
            VideoFrame(data=_frame(m), timestamp=start_ms + i * step_ms)
            for i, m in enumerate(markers)
        ],
        width=8,
        height=8,
    )


def test_fast_mode_preset_and_legacy_defaults() -> None:
    # 默认（快速模式关）：保留旧的 4s/batch 行为。
    legacy = PerceptionSettings()
    assert legacy.fast_mode is False
    assert legacy.collect.window_size == 4
    assert legacy.collect.omni_lookback_sec == 0
    assert legacy.schedule.mode == "batch"
    assert legacy.schedule.max_windows_per_camera == 1
    assert InputConfig().period_sec == 4
    assert InputConfig().omni_lookback_sec == 0

    # 快速模式开启：默认窗口 4s / 步长 2s → collect.window_size=2、lookback=4。
    fast = PerceptionSettings(fast_mode=True)
    assert fast.fast_mode is True
    assert (fast.fast_window_sec, fast.fast_step_sec) == (4, 2)
    assert fast.collect.window_size == 2
    assert fast.collect.omni_lookback_sec == 4
    assert fast.schedule.mode == "per_camera"
    assert fast.schedule.max_windows_per_camera == 2

    # 两个旋钮可扩展：窗口 6s / 步长 3s → step 写 window_size、window 写 lookback。
    custom = PerceptionSettings(fast_mode=True, fast_window_sec=6, fast_step_sec=3)
    assert custom.collect.window_size == 3
    assert custom.collect.omni_lookback_sec == 6

    # 步长不能超过窗口。
    with pytest.raises(ValueError, match="fast_step_sec"):
        PerceptionSettings(fast_mode=True, fast_window_sec=2, fast_step_sec=4)


def test_drain_ready_one_returns_oldest_and_peek_range_is_half_open() -> None:
    ready = []
    buf = MultiTrackSyncBuffer(
        ["decoded_video"], window_ms=1000, max_windows=8, on_window_ready=lambda: ready.append(1)
    )
    # window key = floor(wall/1000)*1000；首窗部分窗会被跳过。
    for wall, marker in [(1000, 0), (2000, 1), (3000, 2), (4000, 3), (5000, 4)]:
        buf.put("decoded_video", _frame(marker), stream_ts=wall, wall_ms=wall)

    first = buf.drain_ready_one()
    assert first is not None
    assert [int(f.data[0, 0, 0]) for f in first.tracks["decoded_video"]] == [1]
    second = buf.drain_ready_one()
    assert second is not None
    assert [int(f.data[0, 0, 0]) for f in second.tracks["decoded_video"]] == [2]

    # 半开区间：end 边界上的帧属于下一窗，不能被回看包含。
    # 半开区间：end=3000 的帧属于下一窗，不包含。
    assert [
        int(f.data[0, 0, 0]) for f in buf.peek_range(1000, 3000)["decoded_video"]
    ] == [1]
    assert [
        int(f.data[0, 0, 0]) for f in buf.peek_range(1000, 3001)["decoded_video"]
    ] == [1, 2]


def test_sample_lookback_frames_anchors_last_frame_at_window_end() -> None:
    frames = [
        VideoFrame(data=_frame(i), timestamp=i * 500.0) for i in range(9)
    ]  # 0..4000ms
    out = _sample_lookback_frames(frames, 0.0, 4000.0, 4)
    assert len(out) == 4
    # 末帧必须锚定窗口 end（_latest_bbox 取自末帧，身份/人像注入依赖这条）。
    assert int(out[-1][0, 0, 0]) == 8
    # 4 个目标等距 1s，落在 1000/2000/3000/4000ms。
    assert [int(f[0, 0, 0]) for f in out] == [2, 4, 6, 8]


def _identity_packet(frames: list[np.ndarray]) -> IdentityPacket:
    return IdentityPacket(
        packet_id="p",
        room_name="room",
        timestamp=0.0,
        frame_info=FrameInfo(start_timestamp=0.0, end_timestamp=2000.0, fps=1),
        targets=[],
        scene_motion=MotionState.STATIC,
        frames=[],
        all_frames=frames,
        audio_clip=np.zeros(16000 * 2, dtype=np.int16),
        audio_analysis=AudioAnalysis(
            type=AudioType.SILENCE, is_urgent=False, energy_level=0.0
        ),
        per_frame_track_boxes=[{1: (0, 0, 8, 8)} for _ in frames],
    )


def test_build_omni_packet_uses_4s_lookback_and_keeps_box_mapping() -> None:
    # 本窗 2s：两帧；回看 4s：四帧，末帧与本窗末帧是同一个数组对象。
    window_frames = [_frame(1), _frame(2)]
    lookback_frames = [_frame(0), _frame(1), _frame(2), _frame(3)]
    # 末帧必须是本窗末帧（数组身份一致），中间帧任意。
    lookback_frames[-1] = window_frames[-1]
    snapshot = DeviceSnapshot(
        device=PerceptionDevice(did="cam", name="cam", device_type="camera"),
        start_timestamp=2000.0,
        end_timestamp=4000.0,
        video=_video_stream(2000.0, 1000.0, [1, 2]),
        omni_video=VideoStream(
            frames=[
                VideoFrame(data=f, timestamp=i * 1000.0)
                for i, f in enumerate(lookback_frames)
            ],
            width=8,
            height=8,
        ),
        omni_start_timestamp=0.0,
        omni_end_timestamp=4000.0,
    )
    config = PerceptionConfig(input=InputConfig(fps=3, omni_fps=1, omni_lookback_sec=4))
    packet = _build_omni_packet(_identity_packet(window_frames), snapshot, config)

    assert len(packet.all_frames) == 4
    assert packet.frame_info.fps == 1
    assert (packet.frame_info.start_timestamp, packet.frame_info.end_timestamp) == (
        0.0,
        4000.0,
    )
    assert int(packet.all_frames[-1][0, 0, 0]) == 2  # 本窗末帧
    assert len(packet.per_frame_track_boxes) == 4
    # 末帧与本窗末帧同对象 → 应带出本窗的框；更早的回看帧没有框。
    assert packet.per_frame_track_boxes[-1] == {1: (0, 0, 8, 8)}
    assert packet.per_frame_track_boxes[0] == {}
    # 音频仍是 2s，但为对齐 4s 视频在尾部，前面补了 2s 静音。
    assert len(packet.audio_clip) == 4 * 16000


class _FakeAdapter:
    def __init__(self, windows: list[DeviceData]) -> None:
        self._windows = list(windows)
        self.connection = CameraConnection("cam", 1)

    def ready_connections(self):
        return [self.connection] if self._windows else []

    def is_current_connection(self, connection):
        return connection == self.connection

    def take_ready_windows(self, connection, limit):
        out = self._windows[:limit]
        self._windows = self._windows[limit:]
        return out


@pytest.mark.asyncio
async def test_scheduler_allows_two_inflight_windows_per_camera() -> None:
    device = PerceptionDevice(did="cam", name="cam", device_type="camera")
    windows = [
        DeviceData(meta=device, window_end_ms=1000),
        DeviceData(meta=device, window_end_ms=2000),
        DeviceData(meta=device, window_end_ms=3000),
    ]
    adapter = _FakeAdapter(windows)
    release = asyncio.Event()
    started: list[int] = []

    async def infer(window, can_publish, rules, wait_for_peers):
        started.append(1)
        await release.wait()

    scheduler = PerCameraScheduler(
        adapter, InferenceAdmission(), infer, lambda: None,
        capacity=4, timeout_s=10, max_windows_per_camera=2,
    )
    scheduler.schedule_ready(([], []))
    await asyncio.sleep(0)
    # 同相机最多 2 个在飞；第三个留在 buffer。
    assert started == [1, 1]
    assert len(scheduler._running["cam"]) == 2

    release.set()
    for _ in range(20):
        if not scheduler._running.get("cam"):
            break
        await asyncio.sleep(0)
    assert not scheduler._running.get("cam")


@pytest.mark.asyncio
async def test_window_coordinator_overlaps_send_and_delivers_on_completion() -> None:
    from miloco.perception.engine.window_coordinator import WindowCoordinator

    coord = WindowCoordinator()
    finalize_order: list[str] = []

    async def window(label: str, block: asyncio.Event) -> None:
        session = coord.session("cam")
        await session.enter()
        session.release_for_send()  # 允许下一窗 prep/send
        await block.wait()
        await session.reacquire_for_finalize()
        finalize_order.append(label)
        await session.finish()

    b0, b1 = asyncio.Event(), asyncio.Event()
    t0 = asyncio.create_task(window("earlier", b0))
    t1 = asyncio.create_task(window("later", b1))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # 两窗都已在 send 阶段（HTTP 重叠）。
    assert coord._states["cam"].active == 2

    # 后一窗先返回：不等前一窗，立即 merge/投递。
    b1.set()
    for _ in range(10):
        if finalize_order:
            break
        await asyncio.sleep(0)
    assert finalize_order == ["later"]
    b0.set()
    await asyncio.gather(t0, t1)
    assert finalize_order == ["later", "earlier"]
