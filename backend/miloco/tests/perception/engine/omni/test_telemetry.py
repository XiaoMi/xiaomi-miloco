import asyncio
import json
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from miloco.perception.engine.omni import telemetry


class FakeSocket:
    def __init__(self, data):
        self.data = data

    def getsockopt(self, level, option, size):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class FakeStream:
    def __init__(self, sock):
        self.sock = sock

    def get_extra_info(self, name):
        return self.sock if name == "socket" else None


def test_read_linux_tcp_info_converts_to_milliseconds(monkeypatch):
    monkeypatch.setattr(telemetry.sys, "platform", "linux")
    raw = bytearray(104)
    struct.pack_into("=I", raw, 68, 21_762)
    struct.pack_into("=I", raw, 72, 10_881)
    struct.pack_into("=I", raw, 100, 3)

    assert telemetry.read_tcp_info(FakeStream(FakeSocket(bytes(raw)))) == {
        "status": "ok",
        "srtt_ms": 21.762,
        "rttvar_ms": 10.881,
        "total_retrans": 3,
    }


def test_read_darwin_tcp_connection_info(monkeypatch):
    monkeypatch.setattr(telemetry.sys, "platform", "darwin")
    raw = bytearray(112)
    struct.pack_into("=I", raw, 44, 23)
    struct.pack_into("=I", raw, 48, 7)
    struct.pack_into("=Q", raw, 104, 2)

    assert telemetry.read_tcp_info(FakeStream(FakeSocket(bytes(raw)))) == {
        "status": "ok",
        "srtt_ms": 23,
        "rttvar_ms": 7,
        "total_retrans": 2,
    }


@pytest.mark.parametrize(
    ("platform", "stream", "expected"),
    [
        ("freebsd", FakeStream(FakeSocket(b"")), "unsupported_platform"),
        ("linux", None, "socket_unavailable"),
        ("darwin", FakeStream(FakeSocket(b"short")), "short_tcp_info"),
        ("linux", FakeStream(FakeSocket(OSError())), "read_failed"),
    ],
)
def test_read_tcp_info_unavailable_states(monkeypatch, platform, stream, expected):
    monkeypatch.setattr(telemetry.sys, "platform", platform)
    result = telemetry.read_tcp_info(stream)

    assert result == {
        "status": expected,
        "srtt_ms": None,
        "rttvar_ms": None,
        "total_retrans": None,
    }


def test_ttft_records_first_non_empty_content(monkeypatch):
    times = iter([1.0, 1.05, 1.08])
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: next(times))
    call = telemetry.OmniCallTelemetry(streaming=True)
    call.observe_content("")
    call.observe_content("first")
    call.observe_content("later")

    assert call.to_dict()["ttft_ms"] == pytest.approx(50)


def test_non_streaming_call_has_no_ttft():
    call = telemetry.OmniCallTelemetry(streaming=False, started_at=1.0)

    assert call.to_dict(duration_ms=200)["ttft_ms"] is None


def test_publish_omni_telemetry_writes_traceable_event_without_content(monkeypatch):
    from miloco.observability import context, metrics_client

    class FakeMetricsClient:
        def __init__(self):
            self.events = []

        def publish_event(self, **event):
            self.events.append(event)

    client = FakeMetricsClient()
    monkeypatch.setattr(metrics_client, "get_metrics_client", lambda: client)
    monkeypatch.setattr(
        context,
        "get_device_context",
        lambda: context.DeviceContext(
            device_trace_id="device-trace", device_id="camera-1", room_name="living"
        ),
    )

    telemetry.publish_omni_telemetry(
        model="test-model",
        telemetry={
            "streaming": True,
            "duration_ms": 123.0,
            "ttft_ms": 45.0,
            "http_requests": [],
        },
    )

    assert len(client.events) == 1
    event = client.events[0]
    assert event["event_type"] == "omni_llm_telemetry"
    assert event["source"] == "camera-1"
    assert event["payload"] == {
        "model": "test-model",
        "streaming": True,
        "duration_ms": 123.0,
        "ttft_ms": 45.0,
        "http_requests": [],
    }
    assert not {"prompt", "body", "response"} & event["payload"].keys()


@pytest.mark.parametrize("debug", [True, False])
@pytest.mark.parametrize("thread_loop", [True, False])
def test_cross_thread_telemetry_keeps_metrics_consumer_running(
    tmp_path, debug, thread_loop
):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import asyncio, runpy; "
            f"namespace = runpy.run_path({__file__!r}); "
            "asyncio.run(namespace['_check_cross_thread_telemetry']("
            f"{str(tmp_path / 'obs.db')!r}, {debug!r}, {thread_loop!r}))",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _check_cross_thread_telemetry(
    db_path, debug, thread_loop
):
    from miloco.observability import context, metrics_client
    from miloco.observability.metrics_db import connect

    loop = asyncio.get_running_loop()
    loop.set_debug(debug)
    client = metrics_client.MetricsClient(Path(db_path))
    metrics_client.set_metrics_client(client)
    await client.start()
    await asyncio.sleep(0)

    def publish():
        trace_token = context.set_trace_id("inference-trace")
        device_token = context.set_device_context(
            context.DeviceContext("device-trace", "camera-1", "living")
        )
        try:
            telemetry.publish_omni_telemetry(
                model="test-model", telemetry={"duration_ms": 12.0}
            )
        finally:
            context.reset_device_context(device_token)
            context.reset_trace_id(trace_token)

    async def publish_async():
        publish()

    def publish_from_thread():
        if thread_loop:
            asyncio.run(publish_async())
        else:
            publish()

    try:
        await asyncio.to_thread(publish_from_thread)
        client.publish_event("normal_after", "main-loop", {}, trace_id="main-trace")
        await asyncio.wait_for(client.flush(), timeout=1)
        with connect(db_path) as connection:
            rows = connection.execute(
                "SELECT event_type, trace_id, source, payload FROM events ORDER BY rowid"
            ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("omni_llm_telemetry", "inference-trace", "camera-1"),
            ("normal_after", "main-trace", "main-loop"),
        ]
        assert json.loads(rows[0][3]) == {"model": "test-model", "duration_ms": 12.0}
        await asyncio.wait_for(client.stop(), timeout=1)
    finally:
        metrics_client.set_metrics_client(None)


def test_push_omni_trace_stores_telemetry():
    from miloco.perception.snapshot_context import (
        OmniEventArtifacts,
        event_artifacts_scope,
        push_omni_trace,
    )

    artifacts = OmniEventArtifacts()
    telemetry_data = {
        "streaming": False,
        "duration_ms": 20.0,
        "ttft_ms": None,
        "http_requests": [],
    }
    with event_artifacts_scope(artifacts):
        push_omni_trace(
            request_messages=[{"role": "user", "content": "prompt text"}],
            response_raw={"choices": [{"message": {"content": "response text"}}]},
            latency_ms=20.0,
            error=None,
            model="test-model",
            telemetry=telemetry_data,
        )

    assert artifacts.trace["calls"][0]["telemetry"] == telemetry_data
