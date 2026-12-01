"""Per-camera prepare/send coordination for scheduled windows.

按相机调度允许同一相机的相邻窗口**重叠 omni HTTP**：N 窗 omni 未返回时，N+1 窗
可以继续采集、gate/identity/tracker 预处理并发出自己的请求。

约束只保留**有状态阶段不能并发写**这一条：
- **prepare**（gate/identity/媒体编码/context/audio tail）持 per-camera 锁，按相机串行；
  tracker/IdentityEngine/gate 基准帧/frame_index 等跨窗状态因此不会互相踩踏。
- **send**（omni HTTP）在 prepare 结束后释放锁，各窗口的请求互不阻塞。
- **finalize**（结果合并、_pending_speech/_last_captions/sugg_table 写入）拿回锁后
  还必须**按窗口顺序**推进：N+1 的 omni 先返回也等 N 合并完再合并/投递，保证规则
  状态机、suggestion 事件链、task 投递都与窗口时间顺序一致。

本模块只做「prepare/finalize 互斥 + send 放行」，不碰引擎业务状态。所有
``asyncio.Condition`` 都懒创建在当前 event loop 上（生产是 InferenceWorker 的持久
loop）；换 loop 时调用 ``reset()``。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager


class _CameraState:
    __slots__ = ("cond", "next_prepare", "next_finalize", "active", "exclusive")

    def __init__(self) -> None:
        self.cond = asyncio.Condition()
        self.next_prepare = 0
        self.next_finalize = 0
        self.active = 0
        self.exclusive = False


class WindowSession:
    """One scheduled window's prepare → send → finalize token."""

    def __init__(self, state: _CameraState) -> None:
        self._state = state
        self.seq = -1
        self._entered = False
        self._released = False
        self._finalize_held = False
        self._finished = False

    async def enter(self) -> None:
        """Wait for exclusive-on-demand to clear, then hold the camera mutex."""
        st = self._state
        await st.cond.acquire()
        try:
            await st.cond.wait_for(lambda: not st.exclusive)
        except BaseException:
            st.cond.release()
            raise
        self.seq = st.next_prepare
        st.next_prepare += 1
        st.active += 1
        self._entered = True

    def release_for_send(self) -> None:
        """Called while holding the mutex: allow other windows to prepare/send."""
        if self._entered and not self._released:
            self._released = True
            self._state.cond.release()

    async def reacquire_for_finalize(self) -> None:
        """Reacquire the mutex and wait for this window's ordered finalize turn."""
        st = self._state
        await st.cond.acquire()
        # wait_for 在取消时也会先重新拿回锁再抛，所以 acquire 成功后就把
        # 「finalize 锁在手」记下，finish 才不会误走「借锁」分支自锁。
        self._finalize_held = True
        await st.cond.wait_for(lambda: st.next_finalize == self.seq)

    async def finish(self) -> None:
        """Decrement active and release the mutex (idempotent)."""
        if self._finished:
            return
        self._finished = True
        st = self._state
        if not self._entered:
            return
        if self._released and not self._finalize_held:
            # send 段被取消 / reacquire 失败：锁不在手，借一下锁推进并通知，
            # 否则 on-demand 的 exclusive 会永远等在这个 active 上。
            await st.cond.acquire()
            try:
                st.next_finalize += 1
                st.active -= 1
                st.cond.notify_all()
            finally:
                st.cond.release()
            return
        # 正常路径：prep 锁未释放，或 finalize 段已重新获取。
        st.next_finalize += 1
        st.active -= 1
        st.cond.notify_all()
        st.cond.release()


class WindowCoordinator:
    """Per-camera prepare/finalize lock registry (best-effort reset on loop changes)."""

    def __init__(self) -> None:
        self._states: dict[str, _CameraState] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._loop is not loop:
            self._loop = loop
            self._states.clear()

    def session(self, did: str) -> WindowSession:
        self._ensure_loop()
        state = self._states.get(did)
        if state is None:
            state = self._states[did] = _CameraState()
        return WindowSession(state)

    def reset(self) -> None:
        self._states.clear()

    @asynccontextmanager
    async def exclusive(self, dids: Iterable[str]) -> AsyncIterator[None]:
        """对给定相机独占：等所有在飞窗口 finish 后进入，退出时放行。

        on-demand 查询用它和按相机实时窗口互斥（gate/tracker/identity 状态）。
        """
        self._ensure_loop()
        ordered = sorted(set(dids))
        states = []
        for did in ordered:
            state = self._states.get(did)
            if state is None:
                state = self._states[did] = _CameraState()
            states.append(state)
        # 按 did 排序固定加锁顺序，避免两个 on-demand 交叉死锁。
        for state in states:
            await state.cond.acquire()
        try:
            for state in states:
                state.exclusive = True
            for state in states:
                await state.cond.wait_for(lambda s=state: s.active == 0)
            yield
        finally:
            for state in states:
                state.exclusive = False
                state.cond.notify_all()
            for state in reversed(states):
                state.cond.release()
