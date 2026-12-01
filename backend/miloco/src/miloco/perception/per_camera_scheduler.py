"""Run each camera's ready windows independently.

同相机允许最多 ``max_windows_per_camera`` 个窗口在飞：N 窗 omni 未返回时，N+1 窗
可以继续采集/预处理并发出自己的请求（真正的 HTTP 重叠与有状态阶段的顺序由引擎侧
的 per-camera coordinator 保证）。不同相机之间仍受 ``max_concurrent_cameras`` 约束。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from miloco.perception.engine.api import rule_selects_device
from miloco.utils.common import safe_log

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from miloco.perception.inference_admission import InferenceAdmission
    from miloco.perception.schema import (
        CameraConnection,
        CameraExitWait,
        CameraExitWaitFactory,
        CameraWindowSource,
        DeviceData,
    )

logger = logging.getLogger(__name__)
RealtimeRules = tuple[list[dict], list[str]]
_OR_EXIT_WAIT_S = 3.0


@dataclass
class _CameraJob:
    connection: CameraConnection
    rule_ids: frozenset[str]
    settled: asyncio.Future[None]
    started: bool = False

    def settle(self) -> None:
        if not self.settled.done():
            self.settled.set_result(None)


class PerCameraScheduler:
    def __init__(
        self,
        adapter: CameraWindowSource,
        admission: InferenceAdmission,
        infer: Callable[
            [DeviceData, Callable[[], bool], RealtimeRules, CameraExitWaitFactory],
            Awaitable[None],
        ],
        wake: Callable[[], None],
        *,
        capacity: int,
        timeout_s: float,
        max_windows_per_camera: int = 1,
    ) -> None:
        self._adapter = adapter
        self._admission = admission
        self._infer = infer
        self._wake = wake
        self._capacity = capacity
        self._timeout_s = timeout_s
        self._max_windows_per_camera = max(1, max_windows_per_camera)
        self._ready: dict[str, CameraConnection] = {}
        # did -> 在飞窗口（按启动顺序）；同相机可并行，最多 max_windows_per_camera 个。
        self._running: dict[str, list[_CameraJob]] = {}
        self._windows_through: dict[str, int] = {}
        self._epoch = 0

    def retire_results(self) -> None:
        self._epoch += 1
        self._ready.clear()
        for jobs in self._running.values():
            for job in jobs:
                job.settle()

    def schedule_ready(self, rules: RealtimeRules) -> None:
        if not self._admission.accepting:
            return
        for jobs in self._running.values():
            for job in jobs:
                if not self._adapter.is_current_connection(job.connection):
                    job.settle()
        ready = {source.did: source for source in self._adapter.ready_connections()}
        self._ready = {did: ready.pop(did) for did in self._ready if did in ready}
        self._ready.update(ready)
        for did, connection in tuple(self._ready.items()):
            jobs = self._running.get(did, ())
            slots = self._max_windows_per_camera - len(jobs)
            if slots <= 0:
                continue
            # 现有语义：capacity 是「同时在跑的相机数」；单相机多窗由 slots 控制。
            if did not in self._running and len(self._running) >= self._capacity:
                continue
            windows = self._adapter.take_ready_windows(connection, slots)
            if not windows:
                continue
            del self._ready[did]
            for window in windows:
                if window.window_end_ms <= self._windows_through.get(did, -1):
                    continue
                self._windows_through[did] = window.window_end_ms
                self._start_window(connection, window, rules)

    def _start_window(
        self,
        connection: CameraConnection,
        window: DeviceData,
        rules: RealtimeRules,
    ) -> None:
        epoch = self._epoch
        deadline = time.monotonic() + self._timeout_s
        loop = asyncio.get_running_loop()
        job = _CameraJob(
            connection,
            frozenset(
                rule["id"] for rule in rules[0]
                if rule_selects_device(
                    rule["condition"]["perceive_device_ids"], connection.did
                )
            ),
            loop.create_future(),
        )

        def can_publish() -> bool:
            return (
                epoch == self._epoch and time.monotonic() < deadline
                and self._adapter.is_current_connection(connection)
            )

        def timed_out() -> None:
            job.settle()
            if epoch == self._epoch:
                logger.warning("Camera window timed out | did=%s", safe_log(connection.did))

        def finish(task: asyncio.Task[None]) -> None:
            deadline_report.cancel()
            job.settle()
            jobs = self._running.get(connection.did)
            if jobs is not None:
                try:
                    jobs.remove(job)
                except ValueError:
                    pass
                if not jobs:
                    del self._running[connection.did]
            self._wake()
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error(
                    "Camera window inference failed | did=%s",
                    safe_log(connection.did), exc_info=error,
                )

        # 在启动时冻结「本窗开始时其他相机的在飞窗口」：同相机多窗时，等待集合
        # 不能把本窗启动后才开的 peer 窗也算进来，否则互相 wait_for_peers 会互等
        # （虽有 _OR_EXIT_WAIT_S 兜底，仍会拖慢规则退出）。
        peer_jobs_at_start = [
            (peer, peer.rule_ids)
            for did, jobs in self._running.items()
            if did != connection.did
            for peer in jobs
            if not peer.settled.done()
            and self._adapter.is_current_connection(peer.connection)
        ]

        def wait_for_peers(rule_id: str) -> CameraExitWait | None:
            peers = [
                peer.settled
                for peer, peer_rules in peer_jobs_at_start
                if peer.started and rule_id in peer_rules
                and not peer.settled.done()
            ]
            if not peers:
                return None
            wait_until = loop.time() + _OR_EXIT_WAIT_S

            async def wait() -> bool:
                await asyncio.wait(peers, timeout=max(0, wait_until - loop.time()))
                return epoch == self._epoch

            return wait

        async def infer() -> None:
            job.started = True
            await self._infer(window, can_publish, rules, wait_for_peers)

        self._running.setdefault(connection.did, []).append(job)
        deadline_report = loop.call_later(self._timeout_s, timed_out)
        # The slot belongs to the operation until the worker returns, even after the deadline.
        task = self._admission.start(infer)
        task.add_done_callback(finish)
