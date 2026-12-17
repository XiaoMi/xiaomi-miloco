"""Fused Omni HTTP pool recovery, without a live inference service."""

import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from miloco.perception.engine.omni import omni
from miloco.perception.engine.omni.circuit_breaker import OmniCircuitBreaker


@pytest.fixture
async def transport(monkeypatch):
    clients = []
    handler = AsyncMock()
    real_client = httpx.AsyncClient
    breaker = OmniCircuitBreaker()

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(omni.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(omni, "get_omni_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(omni, "fire_record", Mock())
    monkeypatch.setattr(omni, "push_omni_trace", Mock())
    monkeypatch.setattr(omni, "publish_omni_telemetry", Mock())
    yield clients, handler, breaker
    for client in clients:
        await client.aclose()


async def _call(model="mimo", timeout=120.0):
    cfg = omni.OmniConfig(
        base_url="https://example.invalid/v1",
        api_key="mock",
        model=model,
        timeout=timeout,
    )
    return await omni._call_omni_messages([], cfg)


async def _expect_pool_timeout(model="mimo"):
    with pytest.raises(omni.OmniError) as exc:
        await _call(model)
    assert isinstance(exc.value.original, httpx.PoolTimeout)


def _success(model):
    if model.startswith("qwen"):
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n',
        )
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


@pytest.mark.parametrize("model", ["mimo", "qwen3.5-omni-flash"])
async def test_stuck_pool_recovers_after_successful_probe(transport, model):
    clients, handler, breaker = transport

    async def respond(request):
        if len(clients) == 1:
            raise httpx.PoolTimeout("stuck")
        return _success(model)

    handler.side_effect = respond
    for _ in range(3):
        await _expect_pool_timeout(model)
    assert breaker.snapshot().state == "warn"
    assert clients[0].is_closed
    with pytest.raises(omni.OmniError) as exc:
        await _call(model)
    assert isinstance(exc.value.original, omni.CircuitOpenError)
    assert len(clients) == 1

    await breaker.retry_now()
    await breaker.record_probe_result(True, None)
    result = await _call(model)
    assert result["choices"][0]["message"]["content"] == "ok"
    assert len(clients) == 2
    assert handler.await_count == 4  # No automatic retries.


@pytest.mark.parametrize("model", ["mimo", "qwen3.5-omni-flash"])
async def test_timeouts_use_the_current_call_config(transport, model):
    clients, handler, _ = transport
    for timeout in (120.0, 1.0, 30.0):
        handler.return_value = _success(model)
        await _call(model, timeout)
        limits = handler.call_args.args[0].extensions["timeout"]
        assert limits["pool"] == min(10.0, timeout)
        assert limits["read"] == limits["write"] == timeout
    assert len(clients) == 1


@pytest.mark.parametrize("model", ["mimo", "qwen3.5-omni-flash"])
async def test_healthy_queue_keeps_configured_wait_and_breaker_closed(transport, model):
    clients, handler, breaker = transport
    slots = asyncio.Semaphore(8)
    all_started = asyncio.Event()

    async def respond(request):
        if handler.await_count == 11:
            all_started.set()
        # Eight slow cameras hold the slots. The other three can wait for
        # them within the configured 30 s, but not under a blanket 10 s cap.
        if slots.locked() and request.extensions["timeout"]["pool"] < 30.0:
            raise httpx.PoolTimeout("queue wait cut short")
        async with slots:
            await all_started.wait()
            return _success(model)

    handler.side_effect = respond
    async with asyncio.timeout(5):
        results = await asyncio.gather(
            *(_call(model, timeout=30.0) for _ in range(11)), return_exceptions=True
        )
    assert breaker.snapshot().state == "ok"
    assert all(isinstance(result, dict) for result in results)
    assert len(clients) == 1
    assert not clients[0].is_closed


async def test_intermittent_pool_timeouts_do_not_rotate_client(transport):
    clients, handler, _ = transport
    handler.side_effect = [
        httpx.PoolTimeout("busy"),
        httpx.PoolTimeout("busy"),
        httpx.Response(200, json={}),
        httpx.PoolTimeout("busy"),
    ]
    await _expect_pool_timeout()
    await _expect_pool_timeout()
    await _call()
    await _expect_pool_timeout()
    assert len(clients) == 1
    assert not clients[0].is_closed


async def test_slow_read_does_not_retire_client(transport):
    clients, handler, _ = transport
    handler.side_effect = httpx.ReadTimeout("slow")
    for _ in range(3):
        with pytest.raises(omni.OmniError) as exc:
            await _call()
        assert isinstance(exc.value.original, httpx.ReadTimeout)
    assert len(clients) == 1
    assert not clients[0].is_closed


async def test_saturation_does_not_interrupt_an_in_flight_request(transport):
    clients, handler, breaker = transport
    started, finish = asyncio.Event(), asyncio.Event()

    async def respond(request):
        if started.is_set():
            raise httpx.PoolTimeout("busy")
        started.set()
        await finish.wait()
        return httpx.Response(200, json={"ok": True})

    handler.side_effect = respond
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        slow = group.create_task(_call())
        await started.wait()
        for _ in range(3):
            await _expect_pool_timeout()
        assert not clients[0].is_closed
        finish.set()
    assert slow.result() == {"ok": True}
    await breaker.retry_now()
    await breaker.record_probe_result(True, None)
    await _expect_pool_timeout()
    assert len(clients) == 1
    assert not clients[0].is_closed


async def test_cancelled_call_releases_its_slot(transport):
    clients, handler, _ = transport
    handler.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _call()
    handler.side_effect = httpx.PoolTimeout("stuck")
    for _ in range(3):
        await _expect_pool_timeout()
    assert clients[0].is_closed
