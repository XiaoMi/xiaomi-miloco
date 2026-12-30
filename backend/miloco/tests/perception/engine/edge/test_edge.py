"""Tests for Edge Layer — Orchestrator."""

import numpy as np
import pytest
from miloco.perception.engine.config import IdentityConfig, IdentityEngineConfig
from miloco.perception.engine.identity.dispatcher import FusedDispatcher
from miloco.perception.engine.identity.engine import IdentityEngine
from miloco.perception.engine.identity.identity import run_identity
from miloco.perception.engine.identity.library import IdentityLibrary
from miloco.perception.engine.identity.tracking_service import (
    MockTrackingService,
    create_default_mock_response,
    create_mock_response_with_movement,
)
from miloco.perception.engine.types import (
    AudioType,
    GatePacket,
    GateTrigger,
    MotionState,
)


def _make_gate_packet() -> GatePacket:
    frame = np.zeros((600, 800, 3), dtype=np.uint8)
    return GatePacket(
        packet_id="test-gate-1",
        room_name="study-room",
        timestamp=1000.0,
        trigger=GateTrigger(
            visual_changed=True,
            visual_change_score=0.5,
            audio_active=False,
            audio_energy_level=0.0,
        ),
        frames=[frame] * 6,
        audio_clip=np.zeros(16000, dtype=np.int16),
    )


class TestEdgeOrchestrator:
    config = IdentityConfig()

    @pytest.mark.asyncio
    async def test_static_scene(self):
        gp = _make_gate_packet()
        service = MockTrackingService(create_default_mock_response())
        result = await run_identity(gp, self.config, service)

        assert result.room_name == "study-room"
        assert result.scene_motion == MotionState.STATIC
        assert len(result.targets) == 1
        # no identity_engine → person_id defaults to "none"
        assert result.targets[0].person_id == "none"
        assert result.audio_analysis.type == AudioType.SILENCE

    @pytest.mark.asyncio
    async def test_dynamic_scene(self):
        gp = _make_gate_packet()
        service = MockTrackingService(create_mock_response_with_movement())
        result = await run_identity(gp, self.config, service)

        # motion_analyzer 已停用，scene_motion 固定为 STATIC
        assert result.scene_motion == MotionState.STATIC
        assert len(result.targets) == 1


@pytest.fixture
def identity_windows(tmp_path):
    """同一条轨迹跨窗口运行，只有跟踪结果和模型回复用合成数据。"""
    dispatcher = FusedDispatcher()
    config = IdentityEngineConfig(tier_c_verify_enabled=False)
    engine = IdentityEngine(config, IdentityLibrary(tmp_path), dispatcher)
    service = MockTrackingService(create_default_mock_response())
    packet = _make_gate_packet()
    offset = 0

    async def process(elapsed_ms):
        nonlocal offset
        packet.timestamp = 1_700_000_000_000 + elapsed_ms
        result = await run_identity(packet, IdentityConfig(), service, engine, offset)
        offset += len(packet.frames)
        assert result.timestamp == packet.timestamp
        return engine.get_state(result.targets[0].track_id)

    return process, dispatcher


async def test_pending_timeout_uses_seconds(identity_windows):
    process, dispatcher = identity_windows
    for elapsed_ms in (0, 8_000, 40_000, 59_999):
        state = await process(elapsed_ms)
        assert state.status == "pending"
        assert state.inflight
        await dispatcher.deliver_failure("timeout")
        assert not state.inflight
        assert state.stability_count == 0
    assert (await process(60_000)).status == "unknown"


async def test_missing_assignment_preserves_member_votes(identity_windows):
    process, dispatcher = identity_windows
    member = [{"track_id": 1, "person_id": "member", "confidence": 0.75}]
    for i, response in enumerate([member, [], member, member]):
        state = await process(i * 8_000)
        await dispatcher.deliver_response(response)
        assert not state.inflight
    assert state.status == "confirmed"
    assert state.committed_person_id == "member"


async def test_explicit_unknown_still_counts(identity_windows):
    process, dispatcher = identity_windows
    for i in range(3):
        state = await process(i * 8_000)
        await dispatcher.deliver_response([{"track_id": 1, "person_id": None, "confidence": 0.1}])
        assert state.stability_count == i + 1
    assert state.status == "unknown"


@pytest.mark.parametrize("gap", ["missing", "timeout"])
async def test_no_person_requires_consecutive_answers(identity_windows, gap):
    process, dispatcher = identity_windows
    no_person = [{"track_id": 1, "no_person": True}]
    state = await process(0)
    await dispatcher.deliver_response(no_person)
    assert state.no_person_vote_count == 1

    await process(8_000)
    if gap == "missing":
        await dispatcher.deliver_response([])
    else:
        await dispatcher.deliver_failure("timeout")
    assert state.no_person_vote_count == 0

    await process(16_000)
    await dispatcher.deliver_response(no_person)
    assert state.status == "pending"
    await process(24_000)
    await dispatcher.deliver_response(no_person)
    assert state.status == "no_person"
