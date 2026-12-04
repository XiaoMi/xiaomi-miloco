# Copyright (C) 2025 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""
MiOT service module
"""

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from miot.types import (
    MIoTActionParam,
    MIoTCameraInfo,
    MIoTDeviceInfo,
    MIoTGetPropertyParam,
    MIoTManualSceneInfo,
    MIoTSetPropertyParam,
    MIoTUserInfo,
)

from miloco.config import get_settings
from miloco.database.kv_repo import (
    AuthConfigKeys,
    DeviceInfoKeys,
    ScopeConfigKeys,
)
from miloco.database.person_repo import PersonRepo
from miloco.middleware.exceptions import (
    BusinessException,
    MiotAuthUnavailableError,
    MiotOAuthException,
    MiotServiceException,
    ResourceNotFoundException,
    ValidationException,
)
from miloco.miot.client import MiotProxy, build_sub_device_names
from miloco.miot.filter import (
    MAX_CAMERA_PROMPT_LEN,
    MAX_ENABLED_CAMERAS,
    allowed_home_ids,
    camera_prompts,
    clear_camera_prompt,
    crop_denied_camera_dids,
    denied_camera_dids,
    denied_channels_of,
    filter_by_home,
    is_camera_connected,
    is_home_allowed,
    physical_camera_did,
    select_active_camera_dids,
    set_camera_prompt,
    set_cameras_channels_in_use,
    set_cameras_crop_in_use,
    set_cameras_voice_in_use,
    set_homes_in_use,
    synthetic_camera_did,
    voice_allowed_camera_dids,
)
from miloco.miot.iid import try_parse_iid
from miloco.miot.lru import LRUStore
from miloco.miot.message_dedup import MessageDeduper
from miloco.miot.result_codes import summarize_results
from miloco.miot.schema import (
    CameraChannel,
    CameraImgSeq,
    CameraInfo,
    DeviceControlRequest,
    DeviceInfo,
    SceneInfo,
)
from miloco.utils.common import safe_log
from miloco.utils.logger import cam_tag

logger = logging.getLogger(__name__)

# 容器里这一笔的来源标记。切换清空与对齐、推送分开记，dump 里一眼能看出是谁动的
SCOPE_SWITCH_SOURCE = "scope_switch"

# 持有后台 task 引用，避免 CPython GC 回收 fire-and-forget task。
_background_tasks: set[asyncio.Task] = set()
_AUTH_RESTART_SYNC_WAIT_S = 5.0
_AUTH_RESTART_DRAIN_TIMEOUT_S = 60.0

#: 解绑收尾固定等 1s 再退出，尽量让响应先写出（不是严格绑定）；非 0 退出码
#: 触发 launchd/supervisord 重拉。
_RESTART_AFTER_UNBIND_DELAY_S = 1.0


def _schedule_backend_restart(reason: str, delay: float = _RESTART_AFTER_UNBIND_DELAY_S) -> None:
    """让进程退出一次，由 supervisor 以干净状态拉起（回收泄漏的原生相机实例）。"""
    logger.error("重启后端以回收原生相机资源: %s", reason)
    asyncio.get_running_loop().call_later(delay, os._exit, 1)


def _parse_prop_iid(iid: str) -> tuple[int, int]:
    """Parse 'prop.{siid}.{piid}' → (siid, piid)."""
    parsed = try_parse_iid(iid, "prop")
    if parsed is None:
        raise ValidationException(
            f"Invalid property iid format: '{iid}', expected prop.{{siid}}.{{piid}}"
        )
    return parsed


def _parse_action_iid(iid: str) -> tuple[int, int]:
    """Parse 'action.{siid}.{aiid}' → (siid, aiid)."""
    parsed = try_parse_iid(iid, "action")
    if parsed is None:
        raise ValidationException(
            f"Invalid action iid format: '{iid}', expected action.{{siid}}.{{aiid}}"
        )
    return parsed


def _truncate_value_len(value_json: str | None) -> int:
    """日志用:value_json 长度(不记内容,防 TTS 全文 / secrets 落日志)。"""
    return len(value_json) if value_json else 0


def _request_value_json(request: "DeviceControlRequest") -> str | None:
    """把控制请求的尝试参数归一成 value_json(成功/异常路径共用)。

    失败动作是排查时最有价值的场景——异常路径的台账也必须能看到 agent 当时
    具体试图设置什么值 / 播什么 TTS / 调用什么参数,不能只落 error。
    """
    try:
        if request.type == "set_property":
            return json.dumps(request.value, ensure_ascii=False)
        if request.type == "set_properties":
            return json.dumps(
                {p.iid: p.value for p in (request.properties or [])},
                ensure_ascii=False,
            )
        return json.dumps(request.params or [], ensure_ascii=False)
    except Exception:
        return None  # 参数本身不可序列化时不反噬审计主体


def _request_iid(request: "DeviceControlRequest") -> str | None:
    """把控制请求归一成台账 iid 列(成功/异常路径共用)。

    set_properties 不填顶层 iid(iid 在 properties 各项里),其台账行落逗号
    拼接的复数 iid——异常路径若直接取 request.iid 会恒落 NULL,按 iid 检索
    失败动作时就会漏行,故与成功路径同构地按 type 重建。
    """
    try:
        if request.type == "set_properties":
            return ",".join(p.iid for p in (request.properties or [])) or None
        return request.iid
    except Exception:
        return None  # 与 value_json 同口径:归一失败不反噬审计主体


def _auth_state_of(miot_proxy) -> str | None:
    """取当前米家授权状态，供台账标记。

    fail-open：拿不到就留 None（老库同样是 NULL）。审计维度缺失不该拖垮控制调用。

    降级态下的行数不会很多——失效之后下发就被拒了，写进来的是「被拒」这一行。
    """
    try:
        return miot_proxy.auth_health.state.value
    except Exception:
        return None


def _action_timing_detail(
    result: object, started_at: float | None, finished_at: float | None = None
) -> dict[str, Any]:
    if started_at is None:
        return {}
    if finished_at is None:
        finished_at = time.monotonic()
    detail: dict[str, Any] = {
        "control_total_ms": round(max(0.0, (finished_at - started_at) * 1000), 3),
    }
    if isinstance(result, dict):
        for result_key, detail_key in (
            ("source", "miot_transport"),
            ("latency", "miot_rtt_ms"),
            ("exe_time", "device_exe_time_ms"),
            ("net_cost", "net_cost_ms"),
        ):
            value = result.get(result_key)
            if value is not None:
                detail[detail_key] = value
    return detail


async def _write_action_ledger(
    miot_proxy: MiotProxy,
    *,
    action_type: str,
    did: str,
    iid: str | None,
    value_json: str | None,
    result_code: int | None,
    result_msg: str | None,
    success: bool,
    error: str | None,
    source: str = "cli",
    source_id: str | None = None,
    home_id: str | None = None,
    phase: str | None = None,
    trigger_event_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """落一行 action_ledger + 打一条 INFO 结果日志。**fail-open**:

    ``source`` 区分触发源:``cli``(control_device 路径,含 manual CLI 与 agent-via-CLI,
    后者由 trace_id 区分)/ ``rule``(RuleRunner 直控,``source_id`` 写 rule_id)。

    ``phase`` / ``trigger_event_id`` 是链路两列:前者标这条动作属于触发支还是
    退出支,后者指向触发它的事件行。只有规则直控路径知道这两样,人工 / agent
    直控与场景触发留空。

    整体裹 try/except,任何异常只 warning,绝不影响调用方的控制结果。
    device_name / room 从内存 device cache 解析(便宜),解析失败留 None。
    日志行不含 secrets:TTS / set 值只记 value_json 长度,全文只进 DB。
    """
    try:
        from miloco.observability.metrics_client import get_metrics_client
        from miloco.observability.types import ActionLedgerRecord

        device_name: str | None = None
        room: str | None = None
        try:
            if miot_proxy.is_operational:
                dev = (await miot_proxy.get_devices()).get(did)
                if dev is None and home_id is None:
                    # 摄像头只在 camera cache(control_device 的家庭校验同样两级查):
                    # 不回落会让摄像头动作 home_id=NULL,经查询侧 NULL 放行串到所有家。
                    # MIoTCameraInfo 继承 MIoTDeviceInfo,name/room_name/home_id 同字段。
                    # 仅在 home_id 未显式传入时才回落——get_cameras() cache miss 会触发
                    # 网络刷新,scene_trigger(did=scene_id、home 已传)不该为此买单。
                    dev = ((await miot_proxy.get_cameras()) or {}).get(did)
            else:
                # 降级态下这两个取数口都会为一行台账去打一趟注定 401 的云端，而
                # 缓存又填不回来——每一次被拒都重来一遍，还各自漏出一条
                # WARNING / ERROR，把这条路径刻意压成 INFO 的噪声抬回去。只读手上
                # 已有的，与 _degraded_scene_home 同一口径；那两级本来就填不回来，
                # 所以命中率不会更差，省掉的纯粹是必然失败的那趟请求。
                dev = miot_proxy.cached_devices.get(did)
                if dev is None and home_id is None:
                    dev = miot_proxy.get_cached_camera(did)
            if dev is not None:
                device_name = getattr(dev, "name", None)
                room = getattr(dev, "room_name", None)
                if home_id is None:
                    # 未显式传入才从 cache 补。scene_trigger 的 did 是
                    # scene_id,cache 必 miss——那条路径由调用方带场景所属家传入。
                    home_id = getattr(dev, "home_id", None)
        except Exception as e:  # noqa: BLE001 - 解析失败不影响审计主体
            logger.debug("action_ledger device lookup failed: %s", safe_log(e))
        if home_id is None:
            # 降级态下上面那两级缓存都填不回来——填它们要走云端，而那正是被拒的
            # 原因。缺了这一列的行会被查询侧的 NULL 放行捞进**每一个**家的合流页，
            # 别家的设备号与「那个家授权坏了」就此跨家可见。
            #
            # 单独一段、不放在上面那个 try 里：那个 except 会把整段解析吞掉，兜底
            # 若在里面就跟着被跳过，而设备表解析失败恰恰是最需要兜底的时候。这一层
            # 读的是本地 KV，与设备表是两个独立的失败面。
            try:
                home_id = _sole_enabled_home(miot_proxy)
            except Exception as e:  # noqa: BLE001 - 问不出归属也不该拖掉这一行审计
                logger.debug("sole-enabled-home fallback failed: %s", safe_log(e))

        client = get_metrics_client()
        if client is not None:
            client.record_action(
                ActionLedgerRecord(
                    id=str(uuid.uuid4()),
                    timestamp=int(time.time() * 1000),
                    action_type=action_type,
                    did=did,
                    device_name=device_name,
                    room=room,
                    iid=iid,
                    value_json=value_json,
                    result_code=result_code,
                    result_msg=result_msg,
                    success=success,
                    error=error,
                    source=source,
                    source_id=source_id,
                    home_id=home_id,
                    # 下发当时的授权状态。失效后下发会被直接拒绝、请求不再发出；
                    # 不记这一维，事后就分不清「设备真的没响应」和「当时授权已
                    # 失效、根本没发」。
                    auth_state=_auth_state_of(miot_proxy),
                    phase=phase,
                    trigger_event_id=trigger_event_id,
                    detail=detail,
                )
            )

        logger.info(
            "action_ledger device=%s(did=%s room=%s) type=%s iid=%s success=%s "
            "reason=%s value_len=%d",
            safe_log(device_name or "?"),
            safe_log(did),
            safe_log(room or "?"),
            safe_log(action_type),
            safe_log(iid),
            safe_log(success),
            safe_log(result_msg or error or "ok"),
            _truncate_value_len(value_json),
        )
    except Exception as e:  # noqa: BLE001 —— 审计 fail-open,绝不拖垮控制调用
        logger.warning("action_ledger write failed (did=%s): %s", safe_log(did), safe_log(e))


def _sole_enabled_home(miot_proxy: MiotProxy) -> str | None:
    """问不出归属时的兜底：**只启用了一个家**的话，归属没有歧义。

    不在启用家里的设备与场景本来就会被白名单挡掉，所以此时不会认错。多家同时启用
    时仍然返回空——那一档要彻底堵住得改查询侧那条 NULL 放行的语义（给迁移前的老行
    加标记列，只对带标记的行放行），会动一条已经稳定的查询语义，不在本次范围内。
    """
    enabled = allowed_home_ids(miot_proxy._kv_repo)
    return next(iter(enabled)) if len(enabled) == 1 else None


def _refusal_ledger_reason(miot_proxy: MiotProxy) -> str:
    """被拒那一行台账的原因列。与拒绝文案同一道分档。

    没绑定时写成「凭据已失效」是自相矛盾的：同一行的授权状态列取的是健康度，
    而解绑会把它复位成全新的正常态——两列对不上，网页那个失效角标又恰好按状态列
    判，于是住户看到的是一条毫无解释的失败记录。
    """
    if not miot_proxy.is_authenticated:
        return "refused: mi home account is not bound"
    return "refused: mi home authorization no longer valid"


def _degraded_scene_home(miot_proxy: MiotProxy, scene_id: str) -> str | None:
    """降级态下尽力问出这个场景属于哪个家：读**已经在手**的那份场景表。

    刻意不走会触发刷新的那个取数口：降级态下那一次注定拿无效令牌打一趟云端、401
    之后缓存依然为空，而住户每点一次场景就多一次。问不出时返回空，由台账函数那边
    的兜底再接一手。
    """
    return getattr(miot_proxy.cached_scenes.get(scene_id), "home_id", None)


async def _trigger_scene(
    miot_proxy: MiotProxy,
    scene_id: str,
    *,
    source: str = "cli",
    source_id: str | None = None,
    phase: str | None = None,
    trigger_event_id: str | None = None,
) -> bool:
    """触发一个米家手动场景并落台账。

    模块级而非 MiotService 方法:RuleRunner 只持有 miot_proxy,直控路径要走同一
    份家庭白名单校验和同一份台账口径(和 ``_write_action_ledger`` 一样的复用方
    式)。``source``/``source_id`` 让规则触发的场景在台账里能回指到具体 rule,
    不再和人工 CLI 混成一堆;``phase``/``trigger_event_id`` 同理,由规则直控
    路径带上、人工触发留空。
    """
    scenes: dict = {}
    # 异常路径也要能看到"当时想触发什么"(失败审计完整性)——scene_name
    # 在校验通过后、执行前就归一好,成功/异常两路复用。
    scene_value_json: str | None = None
    # 授权失效排在下面所有前置检查之前判。降级态下拉场景列表本身就会被云端拒绝，
    # 重启之后本地那份缓存是空的——先判存在性的话，住户点一个明明还在的场景，拿到
    # 的是「场景不存在」，而真正的原因是需要重新授权。这与命令行体检把失效判定排在
    # 「未绑定」之前是同一道理：前置检查抢在授权检查之前，会把真实原因盖掉。
    if not miot_proxy.is_operational:
        # 被拒的动作与真正失败的动作同样值得审计——与控制那条路同一口径。原因写在
        # error 列、result_msg 留空：下游取「result_msg or error」，那一列有值就
        # 再也看不到「被拒」。
        #
        # 家庭标识必须尽力带上，且不能靠台账函数的设备缓存回落——这条路的 did 是
        # 场景号，那个回落必然 miss。查询侧对空家庭标识有一条刻意的放行（迁移前的
        # 老行没有标记，严格等值会让它们在任何家的视图里蒸发），于是漏传的行会被
        # 捞进**每一个**家的合流页：住户在自家台账里看到别家的场景号，以及「那个家
        # 授权坏了」这件事。
        await _write_action_ledger(
            miot_proxy,
            action_type="scene_trigger",
            did=scene_id, iid=scene_id, value_json=None,
            result_code=None, result_msg=None,
            success=False,
            error=_refusal_ledger_reason(miot_proxy),
            source=source, source_id=source_id,
            home_id=_degraded_scene_home(miot_proxy, scene_id),
            # 链路两列与同函数其余三处写入同一口径。被拒的行同样要挂得回触发它的
            # 事件：漏传时 source 写着 rule、两列却是 NULL，而折叠视图只在两列有值
            # 时才认父子，这条会被兜底读成「没有触发源」（人手直控 / 动态槽）——
            # 规则触发的事实恰好在这一档上被抹掉。
            phase=phase, trigger_event_id=trigger_event_id,
        )
        # 措辞取代理层那一处：它把「从未绑定 / 刚解绑」与「绑着但凭据废了」分开
        # 说，这里自己拼一份的话，没绑定的机器上会让住户去「重新绑定」一个他没绑
        # 过的账号。
        raise MiotAuthUnavailableError(
            miot_proxy.refusal_reason("execute scene")
            or "execute scene refused: Mi Home authorization is no longer valid."
        )
    try:
        scenes = (await miot_proxy.get_all_scenes()) or {}
        if scene_id not in scenes:
            raise ResourceNotFoundException(f"Scene '{scene_id}' not found")
        if not is_home_allowed(
            miot_proxy._kv_repo, getattr(scenes[scene_id], "home_id", None)
        ):
            raise ValidationException(f"Scene '{scene_id}' is not in an allowed home")
        # 场景无 did:用 scene_id 占 did/iid。scene_name 落 value_json 便于回看。
        # home_id 显式传场景所属家——did 是 scene_id,device cache 解析必 miss,
        # 不传的话场景台账恒 NULL、经查询侧 NULL 放行会串入他家合流页。
        scene_name = getattr(scenes[scene_id], "scene_name", None)
        scene_value_json = json.dumps({"scene_name": scene_name}, ensure_ascii=False)
        ok = await miot_proxy.execute_miot_scene(scene_id)
        await _write_action_ledger(
            miot_proxy,
            action_type="scene_trigger",
            did=scene_id,
            iid=scene_id,
            value_json=scene_value_json,
            result_code=None,
            result_msg=None if ok else "场景触发失败",
            success=bool(ok),
            error=None,
            source=source,
            source_id=source_id,
            home_id=getattr(scenes[scene_id], "home_id", None),
            phase=phase,
            trigger_event_id=trigger_event_id,
        )
        return ok
    except (ResourceNotFoundException, ValidationException) as e:
        # 场景被删 / 不在允许家庭是最常见的两种生产失败,也是最该留痕的两种
        # (后者还是越权信号)。不落台账的话,持久审计上一行都没有。
        await _write_action_ledger(
            miot_proxy,
            action_type="scene_trigger",
            did=scene_id,
            iid=scene_id,
            value_json=scene_value_json,
            result_code=None,
            result_msg=None,
            success=False,
            error=str(e),
            source=source,
            source_id=source_id,
            home_id=getattr(scenes.get(scene_id), "home_id", None),
            phase=phase,
            trigger_event_id=trigger_event_id,
        )
        raise
    except Exception as e:
        logger.error("Failed to trigger scene %s: %s", safe_log(scene_id), safe_log(e))
        await _write_action_ledger(
            miot_proxy,
            action_type="scene_trigger",
            did=scene_id,
            iid=scene_id,
            # 执行前已归一(校验没过就是 None——那种失败本来无参可记)
            value_json=scene_value_json,
            result_code=None,
            result_msg=None,
            success=False,
            error=str(e),
            source=source,
            source_id=source_id,
            # scenes 取列表阶段就炸时为空 dict → .get 兜底 None
            home_id=getattr(scenes.get(scene_id), "home_id", None),
            phase=phase,
            trigger_event_id=trigger_event_id,
        )
        raise MiotServiceException(f"Failed to trigger scene: {str(e)}") from e


class MiotService:
    """MiOT service class"""

    def __init__(
        self,
        miot_proxy: MiotProxy,
        person_repo: PersonRepo | None = None,
    ):
        self._miot_proxy = miot_proxy
        self._person_repo = person_repo
        self._lru = LRUStore(miot_proxy._kv_repo.db_connector)
        # 相同通知文案的短窗去重兜底（窗口来自 config.json / settings.yaml
        # notify.dedup_window_sec）。防住 agent 顺序循环里同一条文案被反复重发、
        # 1:1 透传成一串重复推送（真实事故：单会话内顺序调用）。check→await→record
        # 结构不覆盖真正的并发双发，兜底不为此加锁。
        self._notify_deduper = MessageDeduper(
            window_sec=get_settings().notify.dedup_window_sec
        )
        # 切换编排的串行锁。都在一个 event loop 上只保证没有数据竞争，不保证不交错 ——
        # 编排里每个 await 都是让出点，两次切换并发进来时，旧的那次完全可能在新的那次
        # 写完之后才执行它那一步清空，把新作用域的树抹掉
        self._scope_switch_lock = asyncio.Lock()

    async def lru_snapshot(self) -> dict:
        return self._lru.load()

    @property
    def _kv_repo(self):
        """Shortcut to the shared KVRepo (for filter / scope reads & writes)."""
        return self._miot_proxy._kv_repo

    async def _assert_did_in_allowed_home(self, did: str) -> None:
        """Raise ValidationException if did belongs to a home outside the allowed set.

        Checks both ``_device_info_dict`` and ``_camera_info_dict`` because cameras
        live in a separate dict in :class:`MiotProxy`.

        """
        allow = allowed_home_ids(self._kv_repo)
        if not allow:
            # list_homes 兜底会自动选第一个家庭，这里再调一次确保 KV 已更新
            await self.list_homes()
            allow = allowed_home_ids(self._kv_repo)
        devices = await self._miot_proxy.get_devices()
        info = devices.get(did)
        if info is None:
            cameras = await self._miot_proxy.get_cameras()
            info = cameras.get(did) if cameras else None
        if info is None:
            raise ResourceNotFoundException(f"Device '{did}' not found")
        if not is_home_allowed(self._kv_repo, getattr(info, "home_id", None)):
            raise ValidationException(f"Device '{did}' is not in an allowed home")

    def _safe_lru_touch(self, did: str, iids: list[str]) -> None:
        """Best-effort LRU 写入；任何异常只 warning，不让控制返回受影响。

        语义是「用户意图」而非「操作成功」——上游 set_device_properties 即使
        云端返回 code != 0（设备离线 / 只读 / 限流）也不抛异常，调用方仍会触发
        本函数。这是有意为之：用户表达过的关注点应进入 LRU 占据展示槽位，
        以便下次目录注入时优先呈现，与控制是否真正生效无关。
        """
        try:
            for iid in iids:
                self._lru.touch(did, iid)
        except Exception as e:
            logger.warning("LRU touch failed for did=%s iids=%s: %s", safe_log(did), safe_log(iids), safe_log(e))

    async def _cancel_running_alignment(self) -> None:
        """取消上一轮状态对齐，并等它真的停下来。

        只 cancel 不等的话，它可能在容器清空之后才写完最后一笔。作用域代号那道闸能
        兜住这种情况，但两道一起才不依赖单点。
        """
        from miloco.manager import get_manager

        task = get_manager().state_align_task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # 这个 CancelledError 是上一行 cancel() 自己引发的，不是外面在取消我们
            pass
        except Exception as e:
            logger.warning("上一轮状态对齐是带着异常结束的: %s", e)

    async def _reset_state_scope(
        self,
        rebuild: Callable[[], Awaitable[None]] | None = None,
        *,
        realign: bool = True,
    ) -> None:
        """切换账号或家庭时重建状态容器。切换入口统一走这里。

        `rebuild` 是各入口自己的中段：建立启用集、刷新设备 / 相机 / 场景。它跑在锁内
        且必须排在对齐之前 —— 对齐读的是设备缓存，缓存还没换就对齐，等于把旧家庭的
        设备写进新作用域。

        `realign=False` 给解绑用：解绑之后没有账号，起新对齐只会拿不到设备、白打一轮
        日志。属性订阅那道门因为「这一代没对齐过」天然关着，不需要额外挡。

        锁只包这个方法，不包整个入口方法：asyncio.Lock 不可重入，而入口方法之间存在
        调用关系。锁一拿住，本轮代号在编排跑完之前不会变，所以编排内部不再逐步校验。
        """
        from miloco.manager import get_manager

        manager = get_manager()
        async with self._scope_switch_lock:
            manager.begin_scope_switch()
            await self._cancel_running_alignment()
            manager.state_store.clear(source=SCOPE_SWITCH_SOURCE)
            if rebuild is not None:
                await rebuild()
            if realign:
                manager.start_state_alignment()

    def _mark_info_stale(self) -> None:
        """换号后作废旧账号的「已加载」标记。

        与 ``_reset_cloud_backoff`` 同样用 ``getattr``：测试里的替身 proxy 不带
        这个方法，而缺了它只意味着「下次读取多回源一次」，不该让换号流程失败。
        """
        mark = getattr(self._miot_proxy, "mark_info_stale", None)
        if callable(mark):
            mark()

    def _reset_cloud_backoff(self) -> None:
        """用户主动刷新时打破网络层退避（绑定 / 切家庭 / refresh 接口专用）。

        ``getattr`` 是给测试里的替身 proxy 留的余地：退避是可选能力，缺了它
        不该让整条刷新路径失败。
        """
        reset = getattr(self._miot_proxy, "reset_cloud_backoff", None)
        if callable(reset):
            reset()

    async def _refresh_all_caches(self) -> None:
        """把设备 / 相机 / 场景缓存换成新作用域的。单个失败不拖垮另外两个。

        调用方是绑定 / 换号 / 切家庭这类用户动作，允许打破退避——否则刚被限流
        过一次，住户切家庭后看到的会是一份空缓存。
        """
        self._reset_cloud_backoff()
        results = await asyncio.gather(
            self._miot_proxy.refresh_devices(),
            self._miot_proxy.refresh_cameras(),
            self._miot_proxy.refresh_scenes(),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, Exception)]
        if errors:
            logger.warning("作用域切换时刷新缓存部分失败: %s", errors)
        try:
            await self._sync_camera_adapter()
        except Exception as e:
            logger.warning("作用域切换时同步相机 adapter 失败: %s", e)

    def _schedule_scope_reset(
        self, rebuild: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """把编排丢到后台。给 HTTP 入口用 —— 刷新和对齐都要打云端，等不起。

        串行仍由编排自己的锁保证，丢后台不会让两次切换交错。
        """

        async def _run() -> None:
            try:
                await self._reset_state_scope(rebuild)
            except Exception as e:
                logger.warning("作用域切换编排失败: %s", e, exc_info=True)

        task = asyncio.create_task(_run())
        # 防御性持有引用，避免 task 在 await 挂起期间被 GC 回收。
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    def _schedule_cache_refresh(self) -> None:
        """只在后台重拉三份缓存，不碰作用域。

        与 `_schedule_scope_reset` 的区别是这里不推进代号、不清容器、不重跑对齐 ——
        给「作用域没变但该刷一遍」的入口用。
        """

        async def _run() -> None:
            try:
                await self._refresh_all_caches()
            except Exception as e:
                logger.warning("后台刷新缓存失败: %s", e, exc_info=True)

        task = asyncio.create_task(_run())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    def _clear_account_scope_state(self) -> None:
        """Clear service-layer scope residue (called on account switch)."""
        self._kv_repo.delete(ScopeConfigKeys.HOME_WHITE_LIST_KEY)
        self._kv_repo.delete(ScopeConfigKeys.CAMERA_BLACK_LIST_KEY)
        self._kv_repo.delete(ScopeConfigKeys.CAMERA_VOICE_ALLOW_LIST_KEY)
        self._kv_repo.delete(ScopeConfigKeys.CAMERA_PROMPT_MAP_KEY)
        # 裁切关闭集同样按合成 did 逐路存、绑在当前账号的相机 did 上：换账号后旧 did 既读不到
        # 也删不掉(读侧只遍历现账号相机)；同账号解绑重绑时 did 不变,不清就会让上一轮的关闭态
        # 越过"回到出厂默认"这一步存活下来,而它对终端用户几乎不可见(网页前端未消费
        # crop_in_use;唯一的运行时痕迹是那行回退日志,debug 级、默认 log_level=info 下
        # grep 不到 —— 它本身是带 device_id 的,见 _maybe_encode_adaptive)。
        # **本清单是手写的:每加一项 per-camera 配置都要往这里补一行**,
        # 由 test_clear_account_scope_state_clears_all_scope_keys 钉住。
        self._kv_repo.delete(ScopeConfigKeys.CAMERA_CROP_DENY_LIST_KEY)
        self._lru.clear()
        # 去重键是纯文案、不带账号维度:不清的话「A 刚发过同一句 → 切到 B → B 再发」
        # 会命中去重,send_notify 打一条 skipped 日志后正常返回,用户永远收不到。
        self._notify_deduper.clear()

    def _current_uid_from_kv(self) -> str | None:
        """读当前（=授权前的旧）账号 uid，不发网络请求。

        两个来源都试：``USER_INFO_KEY`` 存完整 user_info，``MIOT_TOKEN_INFO_KEY``
        里也嵌了一份。任何异常都返回 None——拿不到 uid 时调用方会退回「无条件
        清理」，这是安全的方向。
        """
        raw = self._kv_repo.get(DeviceInfoKeys.USER_INFO_KEY)
        if raw:
            try:
                uid = json.loads(raw).get("uid")
                if uid:
                    return str(uid)
            except Exception as e:
                logger.warning("Failed to read uid from USER_INFO_KEY: %s", e)
        raw = self._kv_repo.get(AuthConfigKeys.MIOT_TOKEN_INFO_KEY)
        if raw:
            try:
                uid = (json.loads(raw).get("user_info") or {}).get("uid")
                if uid:
                    return str(uid)
            except Exception as e:
                logger.warning("Failed to read uid from MIOT_TOKEN_INFO_KEY: %s", e)
        return None

    @property
    def miot_client(self):
        """Get the MIoTClient instance."""
        return self._miot_proxy.miot_client

    #: 「换票前那份令牌还没读到」的哨兵。用它而不是 ``None``：库里本来没有令牌
    #: （首次绑定）时读出来就是 ``None``，那种情况下换票成功同样要走清理。
    _TOKEN_UNREAD = object()

    async def authorize_with_code(self, code: str, state: str) -> dict:
        """
        Exchange the OAuth authorization code (provided by user after redirect)
        for an access token, then refresh runtime state.

        绑回**同一个**小米账号时保留每摄像头的启用 / 拾音 / 感知须知配置。
        home_id 与 did 都是云端全局记录 id，与 token 生命周期无关，同账号重新
        授权后语义完全有效；而清掉它们的代价很实：摄像头停用集是「默认启用」
        语义，清空等于把用户特意关掉的相机重新打开投喂。

        因此清理必须发生在**令牌交换之后**——交换之前拿不到新账号身份，无从
        比对。旧 uid 则必须在交换**之前**读走：交换内部会覆写 USER_INFO_KEY
        与 MIOT_TOKEN_INFO_KEY，晚一步读到的就是新 uid，判定会恒真。

        Returns:
            dict: ``{"account_changed": bool, "scope_preserved": bool}``——命令行
            与 web 都据此决定要不要再跑一遍选家流程（它是「唯一启用」语义，会
            覆写家庭白名单），并据此告知住户配置是保留了还是重置了。
        """
        prev_token: object = self._TOKEN_UNREAD
        # `_rebuild` 里算出、在下面两处读：成功分支的返回值，以及异常出口的
        # fail-closed 兜底。闭包内赋值要 nonlocal 才传得出来。
        same_account: bool = False
        try:
            # state 是请求体里的自由字符串、没有字符集约束，而这一行打在
            # check_state_async 校验它**之前**——不剥换行的话，调用方塞一个含换行
            # 的值进来，日志里就多出一整行格式完全正常的记录。
            logger.info(
                "authorize_with_code state=%s code=%s…",
                safe_log(state),
                safe_log(code[:8]),
            )

            async def _rebuild() -> None:
                nonlocal prev_token, same_account
                # 必须早于交换：交换会覆写两处 uid 副本
                prev_uid = self._current_uid_from_kv()
                # 换票内部在落库之后还要取账号身份，而授权这条路上那一步刻意不兜异常
                # （见 get_access_token_async 的说明）。于是「新账号的令牌已经落库、
                # 而身份未知」是可能的，下面那道比对会整个跑不到。先记下换票前库里
                # 那份令牌，异常出口据此判断换票是否已经生效。
                prev_token = self._kv_repo.get(AuthConfigKeys.MIOT_TOKEN_INFO_KEY)
                # Account switch: delete the previous account's local cert and reset
                # the virtual did (still the old uid here, before the new token is
                # fetched) so the new account gets a clean central-hub identity.
                await self._miot_proxy.reset_central_identity_async()
                try:
                    oauth_info = await self._miot_proxy.get_miot_auth_info(
                        code=code, state=state
                    )
                except Exception:
                    # 换号失败(OAuth code 短时效:粘错/过期/token 交换网络抖动)而**旧账号
                    # 的 token 仍然有效**:上一句已经把旧账号的中枢协调器拆掉了,而能重建它
                    # 的路径只有"再次登录成功 / deinit+init / 进程重启"(token 刷新只更新
                    # token 不建 hub)。不补这一手,用户留在旧账号且云端一切正常,却
                    # can_control 恒 False —— 所有控制无限期走云端,日志里只有一条
                    # authorize 失败。与 Zirconi 那条首登不刷 scope 的 P1 同族。
                    try:
                        await self._miot_proxy.miot_client.setup_central_hub_async()
                    except Exception as restore_err:
                        logger.warning(
                            "restore central hub after failed account switch: %s",
                            restore_err,
                        )
                    raise

                # 只认交换本身带回来的身份。刻意**不**退回读 KV：KV 里此刻可能还是
                # 旧 uid（refresh_miot_info 对各项是吞异常的，落库未必成功），拿它去
                # 比对会把「新身份未知」判成「同账号」，正好是最不该出错的方向。
                new_uid = getattr(getattr(oauth_info, "user_info", None), "uid", None)
                new_uid = str(new_uid) if new_uid else None

                # fail-closed：只有两边都拿到且相等才敢跳过清理。读不到 uid 一律照旧
                # 全清——跨账号残留的拾音白名单若在新账号下命中，会让住户从未授权的
                # 摄像头麦克风直接生效，这是唯一「误命中 = 隐私泄露」的键。
                same_account = bool(prev_uid) and bool(new_uid) and prev_uid == new_uid
                if same_account:
                    logger.info(
                        "Re-authorized the same Mi account; keeping home / camera scope"
                    )
                else:
                    logger.info(
                        "Account changed (prev=%s new=%s); clearing home / camera scope",
                        "set" if prev_uid else "unknown",
                        "set" if new_uid else "unknown",
                    )
                    self._clear_account_scope_state()
                    # 旧账号的「已加载」标记对新账号无效：旧账号空列表时，
                    # 新账号的读取入口否则不会再自刷新。
                    self._mark_info_stale()

                # 建立启用集必须排在刷新和对齐之前：上一行在换账号时把启用集删了，而
                # is_home_allowed 对空启用集一律返回假 —— 这时候刷新，所有摄像头
                # 被跳过、managers 建不出来；这时候对齐，空作用域会按「零可读属性
                # 算成功」被标成已对齐，属性订阅的门就开在一个空作用域上。
                # 走 _ensure_home_selected 而不是 list_homes：后者会再触发一轮编排，
                # 而我们此刻正拿着编排锁，asyncio.Lock 不可重入
                _, home_changed = await self._ensure_home_selected()
                # 会话重置跟着「作用域确实换了」走，两个来源都算：换了账号，或启用集
                # 被这一趟兜底改写（原启用集与可见家庭没有交集，且这一趟至少看到一个
                # 家）。两个条件缺一不可——一个家都看不到时兜底没有可选项、不动手，
                # home_changed 仍是假，此时只剩「换了账号」那半边能触发。后一半是 main
                # 在 list_homes 的兜底选家分支里原有的行为，改调 _ensure_home_selected
                # 之后那条路断了，必须在这里自己补 —— 不补的话上一轮的设备 / 房间 /
                # 习惯会串进新作用域。同账号重绑且家庭没换时不重置：那正是住户要保住
                # 的上下文，白白丢掉只是损失。
                if home_changed or not same_account:
                    self._schedule_agent_session_reset()
                # 同样，中枢 scope 刷新也在 list_homes 的兜底选家分支里有一份，走
                # _ensure_home_selected 之后这条路同样断了，必须在这里自己补——不补的话
                # 首登/换号时 _owned_group_ids 还停留在旧/空集，mDNS 发现的网关会被跳过，
                # 本地控制不生效直到手动切家或重启（Zirconi 那条 P1）。
                try:
                    await self._miot_proxy.refresh_central_hub_scope_async()
                except Exception as e:
                    logger.warning(
                        "authorize_with_code central hub scope refresh failed: %s", e
                    )
                # 换账号那一支里，换票内部那次刷新跑在旧启用集下（新账号的相机会被
                # 跳过），这里按新启用集重来一遍；同账号那一支它是幂等的 —— 除非上面
                # 那趟兜底把启用集改了：那时内部那次刷新也是跑在旧集下，这一遍才把新
                # 家的相机建起来。
                await self._refresh_all_caches()

            await self._reset_state_scope(_rebuild)

            # Restart perception engine so camera adapters can re-register
            # frame callbacks now that camera_img_managers exist.
            await self._restart_perception_engine()

            # 授权 + list_homes 自动选家已完成 → 首次安装在这里就能触发主动
            # onboarding 邀请，无需等下次重启。fire-and-forget：邀请失败/条件
            # 不满足都不影响授权主流程（幂等判定收在 maybe_trigger 内）。
            self._kick_onboarding_trigger()

            return {
                "account_changed": not same_account,
                "scope_preserved": same_account,
            }

        except Exception as e:
            # 换票已经把新账号的令牌落了库、而其后某一步失败时，上面那道 fail-closed
            # 比对整个跑不到——库里于是是「新账号的令牌 + 旧账号的家庭与摄像头范围」，
            # 而状态接口此后会报「已连」（令牌是新的、云端校验能过），家庭白名单却
            # 指向一个已不属于当前账号的家。身份未知一律按「换了账号」处理，与那道
            # 比对同向：跨账号残留的拾音白名单若在新账号下命中，会让住户从未授权的
            # 摄像头麦克风直接生效，那是唯一「误命中等于隐私泄露」的键。
            # `same_account` 为真 = 身份**已经比对过且相等**，不属于上面说的「身份
            # 未知」那一档。此时再清，会把刚刚刻意保住的接入配置抹掉，与「同账号
            # 重绑保留配置」直接相反——而摄像头停用集是「默认启用」语义，清掉等于
            # 把住户特意关掉的相机重新打开投喂，他看到的却只是一句「授权处理失败」。
            # 换账号那一支在上面已经清过一次，这个出口真正唯一有价值的场景，是
            # 「换票已成功、但身份还没比出来就抛了」。
            if (
                not same_account
                and prev_token is not self._TOKEN_UNREAD
                and self._kv_repo.get(AuthConfigKeys.MIOT_TOKEN_INFO_KEY) != prev_token
            ):
                logger.warning(
                    "Authorization failed after the new token was already persisted; "
                    "clearing home / camera scope fail-closed"
                )
                self._clear_account_scope_state()
                # 与上面换账号那一支同一个理由：这个出口的语义就是「按换了账号
                # 处理」。作用域清了而会话不清，等于留着上一个账号的房间名与设备名
                # 去答新账号的话——住户问「客厅的灯开着吗」，会话拿旧家的设备名应答，
                # 而白名单里已经一台都不剩。
                self._schedule_agent_session_reset()
            logger.error("Failed to process Xiaomi MiOT authorization code: %s", e)
            raise MiotServiceException(
                f"Failed to process Xiaomi MiOT authorization code: {str(e)}"
            ) from e

    def _kick_onboarding_trigger(self) -> None:
        """授权成功后异步触发一次 onboarding 主动邀请检查（不阻塞、不抛错）。"""
        try:
            from miloco.manager import get_manager

            task = asyncio.create_task(get_manager().onboarding_trigger.maybe_trigger())
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
        except Exception:  # noqa: BLE001
            logger.warning("onboarding 主动邀请触发失败(忽略)", exc_info=True)

    async def _restart_perception_engine(self):
        """Restart perception engine after auth to pick up newly available cameras."""
        try:
            from miloco.manager import get_manager
            from miloco.perception.engine_state import is_perception_enabled
            from miloco.perception.inference_admission import (
                InferenceAdmissionClosed,
                InferenceDrainDeferred,
            )

            perception_service = get_manager().perception_service
            # 尊重用户「休息」意图：被手动暂停时重新授权不自动拉起引擎，
            # 否则重新授权会绕开开机门控、无视暂停继续烧 token。
            def should_start() -> bool:
                return is_perception_enabled(self._kv_repo)

            async def restart() -> None:
                try:
                    await perception_service.restart_after_auth(
                        should_start, wait_seconds=_AUTH_RESTART_DRAIN_TIMEOUT_S,
                    )
                except InferenceDrainDeferred:
                    logger.warning("授权后感知排空超时，引擎未重启")
                except InferenceAdmissionClosed:
                    logger.info("感知正在关机，结束授权后的重启等待")
                except Exception:
                    logger.exception("授权后感知引擎重启失败")

            # 令牌已持久化。授权回调只短暂等待，同一次排空可在后台继续。
            task = asyncio.create_task(restart())
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            _, pending = await asyncio.wait({task}, timeout=_AUTH_RESTART_SYNC_WAIT_S)
            if pending:
                logger.info("授权后感知引擎继续在后台等待在途推理结束")
        except Exception as e:
            # 有意不 re-raise：感知引擎重启失败不应导致授权本身失败，
            # token 已持久化，用户可手动重启服务恢复摄像头。
            logger.error("Failed to restart perception engine: %s", e)

    async def refresh_miot_all_info(self) -> dict:
        """
        Refresh MiOT all information

        Returns:
            dict: Dictionary containing result of each refresh operation
        """
        self._reset_cloud_backoff()
        try:
            return await self._miot_proxy.refresh_miot_info()
        except Exception as e:
            logger.error("Failed to refresh MiOT all information: %s", e)
            raise MiotServiceException(
                f"Failed to refresh MiOT all information: {str(e)}"
            ) from e

    async def refresh_camera_online(self) -> bool:
        """轻量刷新相机在线状态(只更新缓存元数据,不扰 watch 流)。

        见 client.refresh_camera_online_status——专给前端「列相机」前调,解决相机重新
        上线后 is_online 不自愈,而又不像 refresh_miot_cameras 那样会瞬时卡流。
        """
        # 不打破退避：这个接口由前端「打开相机列表」自动调用（force 标志只在前端
        # 用于绕 8s 节流，传不到这里），自动路径不能清窗口。
        result = await self._miot_proxy.refresh_camera_online_status()
        return result is not None

    async def refresh_miot_cameras(self):
        """
        Refresh MiOT camera information
        """
        self._reset_cloud_backoff()
        try:
            result = await self._miot_proxy.refresh_cameras()
            if not result:
                raise MiotServiceException("Failed to refresh MiOT cameras")
            return True
        except Exception as e:
            logger.error("Failed to refresh MiOT cameras: %s", e)
            raise MiotServiceException(
                f"Failed to refresh MiOT cameras: {str(e)}"
            ) from e

    async def refresh_miot_scenes(self):
        """
        Refresh MiOT scene information
        """
        self._reset_cloud_backoff()
        try:
            result = await self._miot_proxy.refresh_scenes()
            # None means call failed; an empty dict just means no scenes available and should not be treated as an error
            if result is None:
                raise MiotServiceException("Failed to refresh MiOT scenes")
            return True
        except Exception as e:
            logger.error("Failed to refresh MiOT scenes: %s", e)
            raise MiotServiceException(
                f"Failed to refresh MiOT scenes: {str(e)}"
            ) from e

    async def refresh_miot_user_info(self):
        """
        Refresh MiOT user information
        """
        self._reset_cloud_backoff()
        try:
            result = await self._miot_proxy.refresh_user_info()
            if not result:
                raise MiotServiceException("Failed to refresh MiOT user info")
            return True
        except Exception as e:
            logger.error("Failed to refresh MiOT user info: %s", e)
            raise MiotServiceException(
                f"Failed to refresh MiOT user info: {str(e)}"
            ) from e

    async def refresh_miot_devices(self):
        """
        Refresh MiOT device information
        """
        self._reset_cloud_backoff()
        try:
            result = await self._miot_proxy.refresh_devices()
            if not result:
                raise MiotServiceException("Failed to refresh MiOT devices")
            return True
        except Exception as e:
            logger.error("Failed to refresh MiOT devices: %s", e)
            raise MiotServiceException(
                f"Failed to refresh MiOT devices: {str(e)}"
            ) from e

    def get_mips_status(self) -> dict:
        """Cloud MQTT (mips_cloud) subscription status snapshot.

        Used by /api/miot/mips_status to check whether real-time device-bind
        detection is currently working — see MipsStatusResponse for fields.
        """
        return self._miot_proxy.get_mips_status()

    async def get_miot_bind_status(self) -> dict:
        """
        Get MIoT bind status

        Returns:
            dict: Dictionary containing is_bound and user_info (if bound)
        """
        try:
            is_token_valid = await self._miot_proxy.check_token_valid()
            # 授权健康度独立于 is_bound：令牌续期已被云端拒绝、但手上的 access_token
            # 还没到期时，check_token_valid 仍会返回 True。只看 is_bound 的话，面板
            # 会在授权其实已经失效的情况下显示「一切正常」——当晚就是这样。
            health = self._miot_proxy.auth_health
            auth_fields = {
                "auth_state": health.state.value,
                "auth_degraded_since": health.since_ts,
                "auth_error_code": health.error_code,
                "auth_last_success": health.last_success_ts,
            }
            # max_enabled_cameras 随状态一并下发，作为前端「最多投喂几路」的唯一来源
            # （front 不再各自硬编码上限）。绑定与否都带，未绑时前端也能拿到上限。
            if not is_token_valid:
                return {
                    "is_bound": False,
                    "max_enabled_cameras": MAX_ENABLED_CAMERAS,
                    **auth_fields,
                }
            user_info = await self._miot_proxy.get_user_info()
            result: dict = {
                "is_bound": True,
                "max_enabled_cameras": MAX_ENABLED_CAMERAS,
                **auth_fields,
            }
            if user_info:
                result["user_info"] = user_info
            return result
        except Exception as e:
            logger.error("Failed to check MIoT bind status: %s", e)
            raise MiotServiceException(
                f"Failed to check MIoT bind status: {str(e)}"
            ) from e

    async def bind_miot(self) -> dict:
        """
        Bind MIoT: Create a new OAuth URL for user authorization.

        Returns:
            dict: Dictionary containing oauth_url
        """
        try:
            oauth_url = await self._miot_proxy.get_miot_login_url()
            return {"oauth_url": oauth_url}
        except Exception as e:
            logger.error("Failed to bind MIoT: %s", e)
            raise MiotServiceException(f"Failed to bind MIoT: {str(e)}") from e

    async def _stop_perception_for_teardown(self) -> None:
        """拆除前先停感知：让相机流在相机实例销毁之前断开。

        感知同步循环此刻可能正在 connect_device（起原生 start）或重建 manager，
        与这边的 destroy/free 并发会 use-after-free。先停引擎，把在飞的连接收掉。
        重新绑定时 ``_restart_perception_engine`` 会按用户的休息意图再拉起。
        """
        try:
            from miloco.manager import get_manager

            await get_manager().perception_service.stop_engine()  # 未运行时是 no-op
        except Exception as e:  # noqa: BLE001 - 停不下来也不该挡住解绑
            logger.warning("解绑前停止感知引擎失败: %s", e)

    async def unbind_miot(self) -> None:
        """
        Unbind MIoT: fully clean up MIoT state and reinitialize to a clean state.
        """
        native_leaked = False
        try:

            async def _rebuild() -> None:
                nonlocal native_leaked
                # 必须先停感知：否则同步循环会与相机拆除并发，重建出新的 manager。
                await self._stop_perception_for_teardown()
                self._clear_account_scope_state()
                # Logout: drop the local central-hub identity (cert + virtual did)
                # before tearing down; the re-init below rebuilds with a fresh did.
                await self._miot_proxy.reset_central_identity_async()
                try:
                    await self._miot_proxy.deinit()
                finally:
                    # deinit 自己抛错也要读：标记是粘滞的，晚一步读会被 init()
                    # 复位，永不再触发重启。
                    native_leaked = (
                        getattr(self._miot_proxy, "camera_native_leaked", False)
                        is True
                    )
                # deinit 已清空 _camera_info_dict 和 token；init 重建 client 但无
                # 有效 token，refresh_cameras 大概率静默失败（返回 None）。
                # 仍调用一次：若 token 残留则清掉旧摄像机 managers；失败无副作用。
                await self._miot_proxy.init()
                await self._miot_proxy.refresh_cameras()
                await self._sync_camera_adapter()

            # 解绑之后没有账号，不起新对齐：只会拿不到设备、白打一轮日志
            await self._reset_state_scope(_rebuild, realign=False)
        except Exception as e:
            logger.error("Failed to unbind MIoT: %s", e)
            # 感知引擎在拆除第一步就停了；若失败发生在清凭据之前，账号其实还
            # 绑着，不拉回来就再没有自动路径会启动采集。
            if getattr(self._miot_proxy, "is_authenticated", False):
                try:
                    await self._restart_perception_engine()
                except Exception as err:  # noqa: BLE001 - 不掩盖原始解绑错误
                    logger.warning("解绑失败后恢复感知引擎失败: %s", err)
            raise MiotServiceException(f"Failed to unbind MIoT: {str(e)}") from e
        finally:
            # 泄漏检测在 deinit 之后；后面的 init/refresh 抛异常也必须重启，
            # 否则安全网失效，重试时新 client 的标记已归 False，永不再触发。
            if native_leaked:
                _schedule_backend_restart("相机 start 未返回，原生实例已泄漏")

    async def get_miot_login_status(self) -> dict:
        """
        Get MiOT login status

        Returns:
            dict: Dictionary containing status and message (if not logged in)

        Raises:
            MiotOAuthException: When user is not logged in or login status check fails
        """
        try:
            is_token_valid = await self._miot_proxy.check_token_valid()
            if not is_token_valid:
                return {
                    "is_logged_in": False,
                    "message": "请调用 miloco-cli account bind 进行登录",
                }
            return {"is_logged_in": True}

        except Exception as e:
            logger.error("Failed to check MiOT login status: %s", e)
            raise MiotOAuthException(
                f"Failed to check MiOT login status: {str(e)}"
            ) from e

    async def get_miot_user_info(self) -> MIoTUserInfo:
        """
        Get MiOT user information

        Returns:
            dict: User information dictionary

        Raises:
            ResourceNotFoundException: When unable to get user information
            ExternalServiceException: When external service call fails
        """
        try:
            user_info = await self._miot_proxy.get_user_info()

            if not user_info:
                raise ResourceNotFoundException("No logged in user information found")

            return user_info
        except Exception as e:
            logger.error("Failed to get MiOT user info: %s", e)
            raise MiotServiceException(f"Failed to get MiOT user info: {str(e)}") from e

    async def get_miot_camera_list(self) -> list[CameraInfo]:
        """
        Get MiOT camera list

        Returns:
            List[CameraInfo]: Camera information list

        Raises:
            MiotServiceException: When getting camera list fails
        """
        try:
            camera_dict: (
                dict[str, MIoTCameraInfo] | None
            ) = await self._miot_proxy.get_cameras()
            if not camera_dict:
                raise MiotServiceException("Failed to get MiOT camera list")

            camera_dict = filter_by_home(self._kv_repo, camera_dict)

            camera_list = [
                CameraInfo.model_validate(camera_info.model_dump())
                for camera_info in camera_dict.values()
            ]

            return camera_list
        except MiotServiceException:
            raise
        except Exception as e:
            logger.error("Failed to get MiOT camera list: %s", e)
            raise MiotServiceException(
                f"Failed to get MiOT camera list: {str(e)}"
            ) from e

    async def get_miot_device_list(self) -> list[DeviceInfo]:
        try:
            device_dict: dict[
                str, MIoTDeviceInfo
            ] = await self._miot_proxy.get_devices()
            if not device_dict:
                raise MiotServiceException("Failed to get MiOT device list")
            device_dict = filter_by_home(self._kv_repo, device_dict)
            device_list = []
            for device_info in device_dict.values():
                data = device_info.model_dump()
                sub_names = build_sub_device_names(device_info)
                data["sub_devices"] = sub_names or None
                device_list.append(DeviceInfo.model_validate(data))
            return device_list
        except MiotServiceException:
            raise
        except Exception as e:
            logger.error("Failed to get MiOT device list: %s", e)
            raise MiotServiceException(
                f"Failed to get MiOT device list: {str(e)}"
            ) from e

    async def get_miot_cameras_img(
        self, camera_dids: list[str], vision_use_img_count: int
    ) -> list[CameraImgSeq]:
        logger.info("get_miot_cameras_img, camera_dids: %s", ", ".join(camera_dids))
        try:
            all_camera_info: dict[
                str, MIoTCameraInfo
            ] = await self._miot_proxy.get_cameras()
            if not all_camera_info:
                return []

            selected_camera_info: list[MIoTCameraInfo] = [
                info for info in all_camera_info.values() if (info.did in camera_dids)
            ]

            camera_channels: list[CameraChannel] = []
            for camera_info in selected_camera_info:
                for channel in range(camera_info.channel_count or 1):
                    camera_channels.append(
                        CameraChannel(did=camera_info.did, channel=channel)
                    )

            camera_img_seqs = []
            for camera_channel in camera_channels:
                camera_img_seq = self._miot_proxy.get_recent_camera_img(
                    camera_channel.did, camera_channel.channel, vision_use_img_count
                )
                if not camera_img_seq:
                    logger.error(
                        "get_miot_cameras_img, get recent camera img failed, "
                        "camera: %s",
                        cam_tag(camera_channel.did, camera_channel.channel),
                    )
                    continue

                camera_img_seqs.append(camera_img_seq)
            return camera_img_seqs
        except Exception as e:
            logger.error("Failed to get MiOT camera images: %s", e)
            raise MiotServiceException(
                f"Failed to get MiOT camera images: {str(e)}"
            ) from e

    async def get_miot_scene_list(self) -> list[SceneInfo]:
        """
        Get all MiOT scenes

        Returns:
            dict: Scene information dictionary

        Raises:
            MiotServiceException: When getting scenes fails
        """
        try:
            scenes: (
                dict[str, MIoTManualSceneInfo] | None
            ) = await self._miot_proxy.get_all_scenes()

            if scenes is None:
                raise MiotServiceException("Failed to get MiOT scene list")

            scenes = filter_by_home(self._kv_repo, scenes)

            scene_info_list = [
                SceneInfo(
                    scene_id=scene_info.scene_id, scene_name=scene_info.scene_name
                )
                for scene_info in scenes.values()
            ]

            return scene_info_list
        except MiotServiceException:
            raise
        except Exception as e:
            logger.error("Failed to get MiOT scene list: %s", e)
            raise MiotServiceException(
                f"Failed to get MiOT scene list: {str(e)}"
            ) from e

    async def send_notify(self, notify: str) -> None:
        """Send notification.

        Identical text seen again within ``notify.dedup_window_sec`` is skipped
        (returns ok without hitting MiHome) — a safety net so an agent loop can't
        turn into a burst of duplicate pushes. The window is recorded only on a
        successful send, so a failed attempt stays retryable.
        """
        key = notify.strip()
        if self._notify_deduper.is_duplicate(key):
            logger.info("send_notify skipped: identical message within dedup window")
            return
        try:
            notify_id = await self._miot_proxy.get_miot_app_notify_id(notify)
            if not notify_id:
                raise ValidationException(
                    "MiOT app notification content is inappropriate, please re-enter"
                )
            result = await self._miot_proxy.send_app_notify(notify_id)
            if not result:
                raise BusinessException("Failed to send notification")
        except MiotAuthUnavailableError:
            # 授权失效原样上抛，不包成通用的「发送失败」——住户要看到的是
            # 「需要重新授权」，包一层之后他只知道推送没成功，不知道该做什么。
            raise
        except Exception as e:
            logger.error("Failed to send notification: %s", str(e))
            raise BusinessException(f"Failed to send notification: {str(e)}") from e
        self._notify_deduper.record(key)

    async def start_audio_stream(self, camera_id: str, channel: int, callback):
        """Start audio stream."""
        try:
            logger.info(
                "Starting audio stream: camera_id=%s, channel=%s", safe_log(camera_id), safe_log(channel)
            )
            await self._miot_proxy.start_camera_raw_audio_stream(
                camera_id, channel, callback
            )
        except Exception as e:
            logger.error("Failed to start audio stream: %s", e)
            raise MiotServiceException(f"Failed to start audio stream: {str(e)}") from e

    async def stop_audio_stream(self, camera_id: str, channel: int):
        """Stop audio stream."""
        try:
            logger.info("Stopping audio stream: camera_id=%s", safe_log(camera_id))
            await self._miot_proxy.stop_camera_raw_audio_stream(camera_id, channel)
        except Exception as e:
            logger.error("Failed to stop audio stream: %s", e)
            raise MiotServiceException(f"Failed to stop audio stream: {str(e)}") from e

    def get_audio_codec(self, camera_id: str, channel: int) -> str:
        """Get detected audio codec for a camera channel."""
        return self._miot_proxy.get_audio_codec(camera_id, channel)

    async def start_video_stream(self, camera_id: str, channel: int, callback) -> int:
        """Subscribe to *decoded* video frames for live transcode.

        Returns the SDK ``reg_id`` (needed by :meth:`stop_video_stream`).
        The callback receives BGR ndarrays produced by the SDK's PyAV
        decoder, shared with perception via ``multi_reg=True`` — decode
        happens once per camera regardless of how many subscribers.
        """
        try:
            logger.info(
                "Starting decoded video stream: camera_id=%s, channel=%s",
                safe_log(camera_id),
                safe_log(channel),
            )
            if callback is None:
                logger.info(
                    "No callback function, skipping registration: camera_id=%s",
                    safe_log(camera_id),
                )
                return -1
            return await self._miot_proxy.start_camera_decode_video_stream(
                camera_id, channel, callback
            )
        except Exception as e:
            logger.error("Failed to start video stream: %s", e)
            raise MiotServiceException(f"Failed to start video stream: {str(e)}") from e

    async def stop_video_stream(self, camera_id: str, channel: int, reg_id: int):
        """Unsubscribe from the decoded video stream (paired with start)."""
        try:
            logger.info(
                "Stopping decoded video stream: camera_id=%s, reg_id=%s",
                safe_log(camera_id),
                safe_log(reg_id),
            )
            await self._miot_proxy.stop_camera_decode_video_stream(
                camera_id, channel, reg_id
            )
        except Exception as e:
            logger.error("Failed to stop video stream: %s", e)
            raise MiotServiceException(f"Failed to stop video stream: {str(e)}") from e

    async def get_home_info(self, *, refresh: bool = False) -> dict:
        """Get home info。refresh=True 时先刷新云端数据。"""
        try:
            if refresh:
                # refresh=True 只来自用户主动操作（CLI `device refresh` / 面板刷新），
                # 允许它打破退避；自动轮询走不到这里。
                self._reset_cloud_backoff()
                await asyncio.gather(
                    self._miot_proxy.refresh_devices(),
                    self._miot_proxy.refresh_scenes(),
                    self._miot_proxy.refresh_cameras(),
                )
            data = await self._miot_proxy.get_home_info_data()

            # 家庭过滤：data 内的 devices/scenes 不带 home_id，借助原始 dict 反查
            allow = allowed_home_ids(self._kv_repo)
            if allow:
                allowed_dids = set(
                    filter_by_home(
                        self._kv_repo, await self._miot_proxy.get_devices()
                    ).keys()
                )
                allowed_scene_ids = set(
                    filter_by_home(
                        self._kv_repo, await self._miot_proxy.get_all_scenes() or {}
                    ).keys()
                )
                data["devices"] = [
                    d for d in data.get("devices", []) if d.get("did") in allowed_dids
                ]
                data["scenes"] = [
                    s
                    for s in data.get("scenes", [])
                    if s.get("scene_id") in allowed_scene_ids
                ]
                data["areas"] = [
                    {"name": a}
                    for a in sorted(
                        {d.get("room") for d in data["devices"] if d.get("room")}
                    )
                ]
            else:
                # 未选择家庭：清空 devices/scenes/areas
                data["devices"] = []
                data["scenes"] = []
                data["areas"] = []
            # home_name 选举:仅在 allow 非空(住户已选家庭)时挑唯一家;
            # allow 为空表示未选择家庭,此时 data["devices"]/scenes
            # 为空集,home_name 显式置 None。
            home_id_to_name = data.get("home_id_to_name") or {}
            if not allow:
                data["home_name"] = None
            else:
                # 只从设备/相机缓存反查家庭名。此前这里在缓存缺失时会 fallback 调
                # list_homes（一次 gethome），而 /api/miot/home 是前端 30s 轮询的
                # ——「选中的家庭里没有设备/相机」这种常驻状态下就变成每 30s 一次
                # 云端请求。删掉之后，空家庭在这里没有名字（Web 的家庭名走
                # /api/miot/scope/homes，不受影响；CLI 的 device list 只是少一行
                # 「# home=」表头），不在轮询路径上回源。
                home_name: str | None = None
                if home_id_to_name:
                    sorted_hids = sorted(home_id_to_name.keys())
                    pick_hids = [h for h in sorted_hids if h in allow]
                    if pick_hids:
                        home_name = home_id_to_name[pick_hids[0]]
                data["home_name"] = home_name
            # home_id_to_name 是 backend 内部用的中转，前端不需要。
            # client.py::get_home_info_data 每次 build 新 dict（dict literal 现构造），
            # 这里 pop 不会污染上游 cache。
            data.pop("home_id_to_name", None)

            if self._person_repo:
                persons = self._person_repo.get_all()
                data["persons"] = [p.model_dump() for p in persons]
            return data
        except Exception as e:
            logger.error("Failed to get home info: %s", e)
            raise MiotServiceException(f"Failed to get home info: {str(e)}") from e

    async def get_device_spec(self, did: str) -> dict:
        """Get single device spec (轻量，不刷新云端数据)。"""
        dev = (await self._miot_proxy.get_devices()).get(did)
        if dev is None:
            raise ValidationException(f"did '{did}' not found")
        sub_names = build_sub_device_names(dev)
        spec = await self._miot_proxy._fetch_device_spec(dev.urn, sub_names) or {}
        return {
            "did": dev.did,
            "name": dev.name,
            "home": dev.home_name,
            "model": dev.model,
            "room": dev.room_name,
            "online": dev.online,
            "category": dev.urn.split(":")[3] if ":" in dev.urn else None,
            "spec": spec,
        }

    async def control_device(self, did: str, request: DeviceControlRequest) -> dict:
        """Control device: set_property / set_properties / call_action."""
        # 尝试参数先归一好,成功/异常路径共用——SDK/网络抛异常时台账也能看到
        # agent 当时试图设置什么值 / 播什么 TTS / 什么参数。
        attempted_value_json = _request_value_json(request)
        control_started_at: float | None = None
        try:
            # 授权失效排在家庭校验之前判。那道校验靠两份纯内存的设备缓存，而填满
            # 它们要走云端——降级态下重启一次，缓存是空的且填不回来，先判归属的话
            # 住户点一台明明还在的设备，拿到的是「设备不存在」，而真正的原因是需要
            # 重新授权。与触发场景那条入口同一口径。
            #
            # 抛在 try 之内而不是之前：下面那个专门的 except 已经在落被拒的台账并
            # 原样上抛，走它就不必再写第二处台账。代理层的闸门在别的调用路径上照样
            # 会抛同一个异常，两者由同一个分支收口。
            if not self._miot_proxy.is_operational:
                raise MiotAuthUnavailableError(
                    self._miot_proxy.refusal_reason("device control")
                    or "device control refused: Mi Home authorization is no "
                    "longer valid."
                )
            await self._assert_did_in_allowed_home(did)

            if request.type == "set_property":
                if not request.iid:
                    raise ValidationException("iid is required for set_property")
                siid, piid = _parse_prop_iid(request.iid)
                params = [
                    MIoTSetPropertyParam(
                        did=did, siid=siid, piid=piid, value=request.value
                    )
                ]
                control_started_at = time.monotonic()
                results = await self._miot_proxy.set_device_properties(params)
                control_finished_at = time.monotonic()
                self._safe_lru_touch(did, [request.iid])
                success, code, msg = summarize_results(results)
                await _write_action_ledger(
                    self._miot_proxy,
                    action_type="set_property",
                    did=did,
                    iid=request.iid,
                    value_json=attempted_value_json,
                    result_code=code,
                    result_msg=msg,
                    success=success,
                    error=None,
                    detail=_action_timing_detail(
                        results, control_started_at, control_finished_at
                    ),
                )
                return {"results": results}

            if request.type == "set_properties":
                if not request.properties:
                    raise ValidationException(
                        "properties is required for set_properties"
                    )
                params = []
                for prop in request.properties:
                    siid, piid = _parse_prop_iid(prop.iid)
                    params.append(
                        MIoTSetPropertyParam(
                            did=did, siid=siid, piid=piid, value=prop.value
                        )
                    )
                control_started_at = time.monotonic()
                results = await self._miot_proxy.set_device_properties(params)
                control_finished_at = time.monotonic()
                self._safe_lru_touch(did, [p.iid for p in request.properties])
                success, code, msg = summarize_results(results)
                await _write_action_ledger(
                    self._miot_proxy,
                    action_type="set_properties",
                    # 复数 iid 逗号拼接;value_json 存 {iid: value} 全集
                    iid=_request_iid(request),
                    did=did,
                    value_json=attempted_value_json,
                    result_code=code,
                    result_msg=msg,
                    success=success,
                    error=None,
                    detail=_action_timing_detail(
                        results, control_started_at, control_finished_at
                    ),
                )
                return {"results": results}

            # call_action
            if not request.iid:
                raise ValidationException("iid is required for call_action")
            siid, aiid = _parse_action_iid(request.iid)
            param = MIoTActionParam(
                did=did, siid=siid, aiid=aiid, in_=request.params or []
            )
            control_started_at = time.monotonic()
            result = await self._miot_proxy.call_device_action(param)
            control_finished_at = time.monotonic()
            self._safe_lru_touch(did, [request.iid])
            success, code, msg = summarize_results(result)
            # call_action 的 in_params 存 value_json —— speaker play-text 的 TTS 全文落这里
            await _write_action_ledger(
                self._miot_proxy,
                action_type="call_action",
                did=did,
                iid=request.iid,
                value_json=attempted_value_json,
                result_code=code,
                result_msg=msg,
                success=success,
                error=None,
                detail=_action_timing_detail(
                    result, control_started_at, control_finished_at
                ),
            )
            return {"result": result}

        except MiotAuthUnavailableError:
            # 授权已失效要**原样抛出**，别包成通用的「控制失败」——包了之后住户
            # 只看到「设备没反应」，不知道是要重新授权。留痕仍要落一行：被拒的
            # 动作和真正失败的动作同样值得审计。
            await _write_action_ledger(
                self._miot_proxy,
                action_type=getattr(request, "type", None) or "call_action",
                did=did, iid=_request_iid(request),
                value_json=attempted_value_json,
                result_code=None, result_msg=None,
                success=False,
                error=_refusal_ledger_reason(self._miot_proxy),
                detail=(
                    _action_timing_detail(None, control_started_at)
                    if control_started_at is not None else None
                ),
            )
            raise
        # 兜底：原写法 `except A, B:` 是 Python 2 语法，在 Python 3 上为 SyntaxError，
        # 会导致本模块在 3.x 解释器下整个无法加载。修正为 Python 3 规范的元组捕获语法。
        except (ValidationException, ResourceNotFoundException):
            raise
        except Exception as e:
            logger.error("Failed to control device %s: %s", safe_log(did), safe_log(e))
            # 异常路径也落一行:success=0 + error + 尝试参数(失败审计完整性)
            await _write_action_ledger(
                self._miot_proxy,
                action_type=getattr(request, "type", None) or "call_action",
                did=did,
                iid=_request_iid(request),
                value_json=attempted_value_json,
                result_code=None,
                result_msg=None,
                success=False,
                error=str(e),
                detail=(
                    _action_timing_detail(None, control_started_at)
                    if control_started_at is not None else None
                ),
            )
            raise MiotServiceException(f"Failed to control device: {str(e)}") from e

    async def get_device_status(self, did: str, iids: list[str] | None) -> dict:
        """Get device property values. iids is list of 'prop.{siid}.{piid}' strings."""
        try:
            devices = await self._miot_proxy.get_devices()
            if did not in devices:
                raise ResourceNotFoundException(f"Device '{did}' not found")
            if not is_home_allowed(
                self._kv_repo, getattr(devices[did], "home_id", None)
            ):
                raise ValidationException(f"Device '{did}' is not in an allowed home")

            # 用户主动指定 iids = 「这次确实关心这些 prop」→ 写 LRU；
            # 不传 iids 走全量可读冷查询，不算"用过"，不写。
            user_specified = bool(iids)
            if not iids:
                iids = await self._miot_proxy.get_readable_prop_iids(did)
                if not iids:
                    return {"properties": []}

            params = [
                MIoTGetPropertyParam(did=did, siid=siid, piid=piid)
                for siid, piid in (_parse_prop_iid(iid) for iid in iids)
            ]
            results = await self._miot_proxy.get_device_properties(params)
            properties = [
                {
                    "iid": f"prop.{r['siid']}.{r['piid']}",
                    "value": r.get("value"),
                    "code": r.get("code", 0),
                }
                for r in results
            ]
            if user_specified:
                self._safe_lru_touch(did, iids)
            return {"properties": properties}

        # 兜底：同上，Python 2 的 `except A, B:` 语法在 Python 3 下是 SyntaxError。
        except (ValidationException, ResourceNotFoundException):
            raise
        except Exception as e:
            logger.error("Failed to get device status %s: %s", safe_log(did), safe_log(e))
            raise MiotServiceException(f"Failed to get device status: {str(e)}") from e

    # ─── scope: 家庭 / 相机接入范围 ──────────────────────────────────────────

    async def list_homes(self) -> list[dict]:
        """列出账号下全部家庭（绕过过滤），每项含 in_use 标记。

        启用集是被这一趟改过的话，顺带重置会话 —— 自动选家和用户显式切家一样换掉了
        当前家庭，旧家庭的上下文不清会串进新家庭。
        """
        homes, changed = await self._ensure_home_selected()
        if changed:
            self._schedule_agent_session_reset()

            async def _rebuild() -> None:
                # 与 switch_home 同构：刷新放编排锁内 + 后台执行。refresh_scope_async
                # 是完整 deinit/init（含逐台串行 mTLS），既不该让 HTTP 响应等，也不能
                # 与显式切家的 rebuild 交错 —— 它自身无重入门禁，锁是唯一串行化手段。
                try:
                    await self._miot_proxy.refresh_central_hub_scope_async()
                except Exception as e:
                    logger.warning(
                        "list_homes auto-select central hub scope refresh failed: %s", e
                    )
                await self._refresh_all_caches()

            self._schedule_scope_reset(_rebuild)
        return homes

    async def _ensure_home_selected(self) -> tuple[list[dict], bool]:
        """拉家庭全集，并保证启用集里至少有一个还看得见的家庭。

        返回 `(家庭列表, 启用集有没有被这一趟改过)`。**副作用只有写 KV** —— 要不要
        因此重置会话、清容器，是调用方按自己的场景决定的，不在这里做：`switch_home`
        紧接着就要把启用集改成用户点的那个家，在这里先编排一轮等于白清一次。

        优先调米家 SDK ``get_homes_async()`` 拿用户真全集（含没设备 / 设备全离线
        的家），失败兜底到从 cached devices/cameras 反推。Union devices 与 cameras
        两个 dict 的 home_id —— 「家里只装了一台摄像头、无其他设备」这种单看
        device dict 会漏。

        兜底：启用集为空时自动选第一个家庭。
        """
        allow = allowed_home_ids(self._kv_repo)
        seen: dict[str, dict] = {}
        changed = False

        # 主路径：米家 user-level API 拿全集
        try:
            home_infos = await self._miot_proxy.miot_client.get_homes_async(
                fetch_share_home=True,
            )
            for hid, info in home_infos.items():
                seen[hid] = {
                    "home_id": hid,
                    "home_name": info.home_name,
                    "in_use": hid in allow,
                }
        except Exception as e:
            logger.warning("get_homes_async failed, fallback to device cache: %s", e)

        # 兜底 / 补集：device + camera cache 推断(防 SDK 漏 / SDK 调用失败)。
        # 如果主路径返了某 hid 但 home_name=None(米家偶尔会这样),fallback 路径
        # 这边的设备 home_name 可能有真值,补上去——不能简单 continue 把 hid 跳过。
        # 包 except:主路径 get_homes_async 失败时 fallback 大概率也是同一个 SDK 异常
        # (token 过期 / 网络断 / SDK rate limit),不包就把整个 list_homes 干 500 →
        # 前端 HomeSwitcher 不渲染住户连切家入口都没,得重启 backend。
        try:
            devices = await self._miot_proxy.get_devices() or {}
            cameras = await self._miot_proxy.get_cameras() or {}
        except Exception as e:
            logger.warning("list_homes fallback get_devices/cameras failed: %s", e)
            devices, cameras = {}, {}
        for info in list(devices.values()) + list(cameras.values()):
            hid = getattr(info, "home_id", None)
            if not hid:
                continue
            n = getattr(info, "home_name", None)
            if hid in seen:
                # falsy 判断兜空串——米家 SDK 偶尔返空字符串而非 None。
                if not seen[hid]["home_name"] and n:
                    seen[hid]["home_name"] = n
                continue
            seen[hid] = {
                "home_id": hid,
                "home_name": n,
                "in_use": hid in allow,
            }
        # 兜底：启用集为空，或启用集与可见家庭无交集（选中的家已失效）
        # → 自动选第一个家庭并清掉失效旧 id，避免 UI 伪装「已选」而感知全黑。
        visible = set(seen.keys())
        if seen and not (allow & visible):
            first = sorted(visible)[0]
            set_homes_in_use(self._kv_repo, [first], True)
            stale = [h for h in allow if h not in visible]
            if stale:
                set_homes_in_use(self._kv_repo, stale, False)
            allow = {first}
            logger.info("启用集与可见家庭无交集，自动启用首个家庭 %s（兜底）", first)
            for h in seen.values():
                h["in_use"] = h["home_id"] in allow
            changed = True

        # 按 home_id 字典序排序——米家 SDK 返回顺序受设备活跃度等影响不稳定，
        # 不排 HomeSwitcher 列表会在两次 reload 之间跳。
        return sorted(seen.values(), key=lambda h: h["home_id"]), changed

    def _schedule_agent_session_reset(self) -> None:
        """切换家庭后后台 best-effort 重置 openclaw 里的 miloco session，清掉旧家庭
        遗留的上下文（设备 / 房间 / 习惯），避免串入新家庭。

        显式 `switch_home` 与 `list_homes` 兜底自动切换共用此入口。fire-and-forget：
        openclaw 不可达 / 删除失败只 WARN、不上抛，绝不阻塞或打断切换本身。
        """

        async def _bg():
            from miloco.dispatch.dispatcher import MILOCO_SESSION_ROUTES
            from miloco.utils.agent_client import reset_agent_sessions

            try:
                await reset_agent_sessions(MILOCO_SESSION_ROUTES)
            except Exception as e:
                logger.warning("reset agent sessions failed: %s", e)

        reset_task = asyncio.create_task(_bg())
        # 防御性持有引用，避免 task 在 await 挂起期间被 GC 回收。
        _background_tasks.add(reset_task)
        reset_task.add_done_callback(_background_tasks.discard)

    async def switch_home(self, home_id: str) -> list[dict]:
        """切换到指定家庭（唯一启用），其余自动停用。

        原子操作：先 add target 再 remove others，单事务完成无半态。
        返回切换后的全量家庭列表。刷新设备/摄像头/场景放到后台异步完成，
        避免让 HTTP 响应等待云端 API 调用。
        """
        # 启用集在校验之前先读：_ensure_home_selected 可能顺手自动选了首个家庭，
        # 读晚了就把那次自动选当成"切换前的状态"，用户点的那次反而看着没变化
        prev_allow = allowed_home_ids(self._kv_repo)
        # 走 _ensure_home_selected 而不是 list_homes：后者会为自动选家先重置一次会话，
        # 而这里紧接着就要切到用户点的那个家，白重置一次
        homes, _ = await self._ensure_home_selected()
        known = {h["home_id"] for h in homes}
        if home_id not in known:
            raise ValidationException(
                f"Unknown home_id {home_id!r}; valid: {sorted(known)}"
            )
        # 先把目标加进在用集合,再把其余移出。
        target_list, _ = set_homes_in_use(self._kv_repo, [home_id], True)
        others = [h for h in target_list if h != home_id]
        if others:
            target_list, _ = set_homes_in_use(self._kv_repo, others, False)

        # KV 已写入，本地更新 in_use 标记后立即返回，不等待 refresh 完成。
        # 两件事都放后台：刷新和对齐都要打云端，让 HTTP 响应等它们会卡住几秒
        allow = allowed_home_ids(self._kv_repo)
        if allow != prev_allow:

            async def _rebuild() -> None:
                # 启用集变了才重置本地中枢：让它按新家庭重连（收口的归属过滤在
                # 连接时按 live 白名单生效）。切家庭本就要重拉设备表，这里同类开销。
                try:
                    await self._miot_proxy.refresh_central_hub_scope_async()
                except Exception as e:
                    logger.warning(
                        "switch_home central hub scope refresh failed: %s", e
                    )
                await self._refresh_all_caches()

            self._schedule_scope_reset(_rebuild)
            self._schedule_agent_session_reset()
        else:
            # 前端家庭列表里当前那个家也是可点的，点它语义上什么都没换：作用域重置会为
            # 这一下清空整棵容器、把属性推送关在对齐闸外好几秒、还把补拉计次归零，而会话
            # 那边会白丢热上下文。刷新不在此列 —— 它是幂等的，前端也拿这一下当强制刷新
            self._schedule_cache_refresh()
        for h in homes:
            h["in_use"] = h["home_id"] in allow
        return homes

    async def list_cameras_with_state(self) -> list[dict]:
        """列出当前启用家庭下的相机，每项含三态可用性 + in_use / voice_in_use / connected。

        可用性拆成三个正交指标（替代旧的一把揉 is_online）：
          - ``cloud_online``：米家云端在线
          - ``lan_reachable``：局域网可达（能拉流的前提）
          - ``awake``：镜头开关。True=镜头开启 / False=镜头关闭(隐私·遮挡) /
            None=该机型无开关属性或读取失败（未知）。走 cache_only 只读 refresh_camera_online_status
            已填的缓存，不单独打云；缓存空时为 None（未知），刷新后自愈。
        ``in_use``=**当下真正开启**（= 该相机在 select_active 的活跃集里：默认开·未拉黑 +
        三态满足 + 上限≤4）——离线/不可达/镜头关的相机 in_use=false，不显示为开；超上限的
        也不算开。兼容字段 ``is_online`` = ``cloud_online and lan_reachable``（纯连通性）。
        ``voice_in_use`` 是**存储的拾音偏好**（在拾音白名单即 True，**默认 False**），与
        ``in_use`` 正交；「生效态」= ``in_use and voice_in_use`` 由前端派生，此处不合并。
        ``crop_in_use`` 是**存储的 Smart Crop 偏好**（不在关闭集即 True，**默认 True**），
        逐通道给（按合成 did，同 ``perception_prompt``）；``crop_effective`` 是**生效态**
        （= ``in_use`` AND 全局双闸 ``crop_enhance.enabled`` / ``user_enabled``
        AND ``crop_in_use``）——不在活跃集的相机根本没在投喂，不可能在裁。
        这里合并而 ``voice_in_use`` 不合并，是因为拾音的生效态有前端在派生，而裁切没有
        任何消费方——不在此合并就没有单一来源能回答"这台的三道闸有没有全开"。

        本字段用 ``in_use``（是否被选中）而**不是** ``connected``（流是否真订阅上）：
        选中但没订阅上时本字段仍为 True，而该路根本没进感知窗、裁切判定一次都没跑——那一层
        要看同一行的 ``connected``（口径同说明书与 CLI help 里给的排查第一跳）。

        注意本字段**只覆盖配置层**，**不含**逐窗内容判定：闸全开之后，裁切区域面积超/不足
        上下限、区域退化、本窗无帧、候选框换算失败、编码或 JPEG 产物过短等都会回退全景，
        而本字段仍为 True。上面这几项是举例、**不是全集**；全集只维护在一处——
        omni/prompt_builder._maybe_encode_adaptive 的 docstring（含每项对应的 reason= 取值），
        排查时以那份为准，别在此处复制它的子集。也就是说 ``crop_effective=True`` 不等于"这一窗真的裁了"；那一层只能
        看日志 ``event=adaptive_crop_fallback`` 的 ``reason=``。
        """
        voice_allowed = voice_allowed_camera_dids(self._kv_repo)
        prompt_map = camera_prompts(self._kv_repo)
        crop_denied = crop_denied_camera_dids(self._kv_repo)
        # Smart Crop 全局双闸，用于派生 crop_effective。延迟导入（同 admin/router
        # _perception_config_payload 的先例）——miot 层不在模块级依赖感知引擎。
        # 读失败按**关闭**处理：crop_enhance_config_from_settings 内部对坏配置就是
        # fail-closed 退默认（enabled=user_enabled=False，即不裁），这里跟它同向，
        # 免得列表显示"在裁"而引擎实际没裁。
        try:
            from miloco.perception.engine.omni.crop_enhance import (
                crop_enhance_config_from_settings,
            )

            _ce = crop_enhance_config_from_settings()
            crop_global_on = bool(_ce.enabled) and bool(_ce.user_enabled)
        except Exception:  # noqa: BLE001
            logger.warning(
                "event=crop_global_gate_read_failed 列表按全局关闭派生 crop_effective",
                exc_info=True,
            )
            crop_global_on = False
        connected = self._connected_camera_dids()
        cameras = filter_by_home(
            self._kv_repo, await self._miot_proxy.get_cameras() or {}
        )
        # 过滤已从账号删除的摄像头：_camera_info_dict 是内存缓存，
        # 设备删除后不会自动清除，需要用 _device_info_dict 做交集校验。
        devices = await self._miot_proxy.get_devices()
        cameras = {did: info for did, info in cameras.items() if did in devices}
        # awake：只读缓存（云读收在 refresh_camera_online_status，前端列表前必调）。
        awake_map = await self._miot_proxy.read_cameras_awake(
            list(cameras.keys()), cache_only=True
        )
        # in_use = 活跃集：与拉流/投喂同一口径（select_active：未拉黑 + home + 三态 + 上限）。
        active = set(
            select_active_camera_dids(self._kv_repo, cameras, awake_map=awake_map)
        )
        out: list[dict] = []
        for did, info in cameras.items():
            cloud_online = bool(getattr(info, "online", False))
            device_connected = is_camera_connected(info)
            # 已连上的相机即视为局域网可达（直连掐死 OTU 保活令 lan_online 掉 False，
            # 但连都连上了、可达是显然的），口径与 select_active / toggle gate 一致。
            lan_reachable = bool(getattr(info, "lan_online", False)) or device_connected
            # 跨网段 + 探测可达 + 拉流一直连不上 → 明确提示 NAT 类型限制，而不是让
            # 用户干等一个永远连不上的"连接中"。可达探测走**固定控制口 54321**
            # （lan.py OT_PORT，收包侧 __socket_read_handler 的第一道过滤就是
            # `addr[1] != OT_PORT` 直接丢，所以回包只可能来自这个源口），而媒体流走
            # 的是握手时协商出来的另一组端口；客户端侧路由器若是严格 conntrack
            # （非全锥 NAT），媒体口方向没有"先出后进"的映射可复用，于是控制口探测
            # 通、媒体流恒超时。
            # ⚠️ 别把成因写成"回包源口是动态口"：那与上面那道固定源口过滤直接冲突，
            # 按那个说法跨网段相机的每个回包都会被丢掉、lan_online 恒 False，整条
            # cross_subnet_nat 诊断会是永不触发的死代码——而它是实测生效的。
            # 「当下是否连着」由 stream_nat_blocked 内部按连接起始时间戳判——那是状态
            # 回调的实时信号（CONNECTED 时被 pop）。这里不能再叠一道 device_connected：
            # 那是同一个信号的第二次表达——原生状态回调已实时写回 _camera_info_dict
            # （见 client.py _on_camera_status_changed），叠上去只是把判据分成两处、
            # 让列表接口与播放页看门狗有机会各说一套，收益为零。
            stream_error = (
                "cross_subnet_nat" if self._miot_proxy.stream_nat_blocked(did) else None
            )
            channel_count = getattr(info, "channel_count", None) or 1
            lens_awake = awake_map.get(did) or {}
            # 全拆后每路是独立一等相机：``did`` 仍是物理 did（会话/拾音按整台），``channel``
            # 区分通道；``awake`` / ``in_use`` / ``connected`` 逐通道给。单通道 channel=0、
            # 各字段按裸 did，与旧行为一致，仅多带 channel。
            base = {
                "did": did,
                "name": getattr(info, "name", None),
                # 透 room_name 让前端能在多摄像头家庭显示"客厅 / 卧室"区分——
                # 米家默认相机名常是"小米智能摄像机 2 代"等泛称，光看 name 难辨。
                "room_name": getattr(info, "room_name", None),
                # 通道总数：判「多通道相机」的权威信号（channel_count>1），前端/CLI 据此
                # 决定是否拼合成 did、显镜头标签——与后端 select_active 同口径，别再用「行数」代理。
                "channel_count": channel_count,
                "cloud_online": cloud_online,
                "lan_reachable": lan_reachable,
                # 兼容旧字段：纯连通性(云端+局域网)，不含镜头开关维度。
                "is_online": cloud_online and lan_reachable,
                # 附加诊断字段，默认 None；目前只有 "cross_subnet_nat" 一种取值。
                "stream_error": stream_error,
                # 存储偏好：在拾音白名单 = 拾音开启（**默认关闭**，opt-in）。拾音按整台存
                # （只球机/ch0 有 mic），前端在无 mic 的通道上隐藏该开关。
                "voice_in_use": did in voice_allowed,
            }
            for ch in range(channel_count):
                syn_did = synthetic_camera_did(did, ch, channel_count)
                out.append(
                    {
                        **base,
                        "channel": ch,
                        # per-lens 镜头态（None=未知/机型无开关）
                        "awake": lens_awake.get(ch),
                        # per-channel 启用（活跃集按合成 did）+ per-channel 真投喂
                        "in_use": syn_did in active,
                        "connected": syn_did in connected,
                        # 每摄像头的自定义「感知须知」prompt（无则 ""）。
                        # 按合成 did 存取，双摄每路可有独立须知。
                        "perception_prompt": prompt_map.get(syn_did, ""),
                        # 存储偏好：不在关闭集 = 该路允许 Smart Crop（**默认开**）。同样按
                        # 合成 did 逐路存取。这是 per-camera 闸的**存储态**——只反映用户配了
                        # 什么，不含全局闸、也不含该路是否真在投喂；生效态看下面
                        # crop_effective（本字段保持纯存储语义，故关掉相机不改写它、
                        # 重新启用后旧偏好自动回来，同 voice_in_use 的存储偏好口径）。
                        "crop_in_use": syn_did not in crop_denied,
                        # **生效态**：该路在感知**活跃集**里 AND 全局双闸 AND 本路存储偏好。
                        # 三者缺一就没在裁。注意用的是 in_use（是否被选中），**不是**上面的
                        # connected（流是否真订阅上）——选中但没订阅上时本字段仍为 True，那一
                        # 层要看同一行的 connected（口径同 voice 的生效态，前端也只含 in_use）。
                        # 与 voice_in_use 刻意不同——那项的生效态有前端在合
                        # （HeroNow 渲染 `inUse && voiceInUse`，同样含 in_use），而 crop
                        # 没有任何消费方，不在这里合就没有单一来源可回答"这台到底在不在裁"。
                        # 本字段为 false 时,三种成因由 (in_use, crop_in_use) 反查区分：
                        #   in_use=false                        → 这台压根不在感知范围里
                        #   in_use=true, crop_in_use=false      → 这一路自己关了裁切
                        #   in_use=true, crop_in_use=true       → 被全局双闸挡住
                        # 另有一格**本字段为 true 却仍没在裁**,不由上面那对键区分:
                        #   connected=false（in_use=true）       → 选中了但流没订阅上,该路没进
                        #                                          感知窗、裁切判定一次都没跑
                        "crop_effective": (
                            syn_did in active
                            and crop_global_on
                            and syn_did not in crop_denied
                        ),
                    }
                )
        return out

    async def toggle_camera(self, items: list[dict]) -> list[dict]:
        """批量切换相机**某通道**的启用状态。每项 {"did": str, "in_use": bool}。

        全拆语义：启停按**通道**走（每路一台独立相机）。``did`` 可为合成通道 did
        （``cam:ch1``，前端逐路开关）或裸物理 did；裸 did 对多通道相机 = 该台所有通道一起，
        对单摄 = 它自己。全部校验通过后按 did 整台重算+覆盖写黑名单（D3）。
        """
        cameras = await self._miot_proxy.get_cameras() or {}

        def _cc(pdid: str) -> int:
            return getattr(cameras.get(pdid), "channel_count", None) or 1

        # 解析每项 → 物理 did + 通道集；聚成 updates[physical_did][channel] = in_use。
        # 裸多通道 did 展成全通道；同一 (did,ch) 后到覆盖先到（矛盾输入以最后一项为准）。
        # **后端是唯一执法点**（前端只发合法 did，CLI/API 直连全靠这里挡）：畸形合成 did
        # （`:ch` 后为空/非数字）或**越界通道**（≥ channel_count）都当非法 did 拒——否则前者
        # int() 崩 500、后者会把死条目写进黑名单（读侧只遍历 range(cc) 永远清不掉）。
        updates: dict[str, dict[int, bool]] = {}
        unknown: list[str] = []
        bad_channel: list[str] = []
        for it in items:
            raw = it["did"]
            pdid = physical_camera_did(raw)
            if pdid not in cameras:
                unknown.append(raw)
                continue
            cc = _cc(pdid)
            if ":ch" in raw:
                _, ch_str = raw.rsplit(":ch", 1)
                try:
                    ch = int(ch_str)
                except ValueError:
                    bad_channel.append(raw)
                    continue
                if not (0 <= ch < cc):
                    bad_channel.append(raw)
                    continue
                chans = [ch]
            else:
                chans = list(range(cc))
            in_use = bool(it["in_use"])
            for c in chans:
                updates.setdefault(pdid, {})[c] = in_use
        if unknown:
            raise ValidationException(
                f"Unknown camera did(s) {unknown}; valid: {sorted(cameras.keys())}"
            )
        if bad_channel:
            raise ValidationException(f"非法通道号（格式错误或越界）: {bad_channel}")

        def _in_scope(pdid: str) -> bool:
            return is_home_allowed(
                self._kv_repo, getattr(cameras[pdid], "home_id", None)
            )

        def _cloud(pdid: str) -> bool:
            return bool(getattr(cameras[pdid], "online", False))

        def _lan(pdid: str) -> bool:
            # 已连上的相机即视为可达（直连会掐死 OTU 保活令 lan_online 掉 False）。
            return bool(
                getattr(cameras[pdid], "lan_online", False)
            ) or is_camera_connected(cameras[pdid])

        enabling = [
            (p, ch) for p, chs in updates.items() for ch, iu in chs.items() if iu
        ]
        if enabling:
            in_scope = {p for p in cameras if _in_scope(p)}
            # 三态门（后端唯一执法点）：开启的通道必须 云端在线 && 局域网可达 && **该路**镜头
            # 未关。云端/局域网是相机级；镜头是 per-lens。awake 走新鲜云读（非 cache_only）。
            awake_map = await self._miot_proxy.read_cameras_awake(sorted(in_scope))

            cloud_offline = sorted({p for p, _ in enabling if not _cloud(p)})
            if cloud_offline:
                raise ValidationException(
                    f"摄像头米家云端离线,无法开启（{cloud_offline}）;请待其上线后再启用"
                )
            lan_offline = sorted({p for p, _ in enabling if not _lan(p)})
            if lan_offline:
                raise ValidationException(
                    f"摄像头局域网不可达,无法开启（{lan_offline}）;"
                    "请确认主机与相机在同一局域网后再启用"
                )
            lens_off = [
                synthetic_camera_did(p, ch, _cc(p))
                for p, ch in enabling
                if (awake_map.get(p) or {}).get(ch) is False
            ]
            if lens_off:
                raise ValidationException(
                    f"摄像头镜头已关闭,无法开启感知（{lens_off}）;"
                    "请先在米家中打开该摄像头镜头后再启用"
                )

            # 上限检查：数「操作后可用启用通道数」——每路独占一个名额。逐 in_scope 相机模拟
            # 本批操作后的黑名单，统计 未拉黑 && 三态好(云端+局域网+该路镜头开) 的通道数。
            # 镜头关/离线/局域网不可达的路不占名额（与 select_active / 前端 in_use 同口径）。
            denied_now = denied_camera_dids(self._kv_repo)
            streams_after = 0
            for p in in_scope:
                if not (_cloud(p) and _lan(p)):
                    continue
                cc = _cc(p)
                lens = awake_map.get(p) or {}
                disabled = denied_channels_of(denied_now, p, cc)
                for ch, iu in updates.get(p, {}).items():
                    disabled.discard(ch) if iu else disabled.add(ch)
                for ch in range(cc):
                    if ch in disabled or lens.get(ch) is False:
                        continue
                    streams_after += 1
            if streams_after > MAX_ENABLED_CAMERAS:
                raise ValidationException(
                    f"最多同时启用 {MAX_ENABLED_CAMERAS} 条摄像头视频流"
                    f"（操作后将有 {streams_after} 条），"
                    f"请先禁用一路再启用新的"
                )

        _, changed = set_cameras_channels_in_use(
            self._kv_repo, updates, {p: _cc(p) for p in updates}
        )
        if changed:
            # 先 refresh_cameras：按新 KV(黑名单)建/销 camera manager——两路都关的相机
            # 销毁 manager，停掉 native PPCS 会话+解码线程；仍有活跃路的保留。
            # 再 _sync_camera_adapter：perception 按新集连/断订阅。顺序不可换。
            await self._miot_proxy.refresh_cameras()
            await self._sync_camera_adapter()
        # 返回受影响的相机（按物理 did），结构与 list_cameras_with_state 一致。
        all_cameras = await self.list_cameras_with_state()
        affected = [cam for cam in all_cameras if cam["did"] in set(updates)]
        return affected

    async def toggle_camera_voice(self, items: list[dict]) -> list[dict]:
        """批量切换相机「拾音」状态（mic-off 语义）。每项 {"did": str, "voice_in_use": bool}。

        关闭 = 该相机声音完全不被处理：引擎入口剥离音频（不进 gate/omni、不转写、
        不上云、语音指令不 dispatch），dispatch/落库闸门作第二道防线。

        拾音开关从属于感知开关：只能在相机感知启用(in_use=True)时设置；相机感知已关闭
        (在黑名单)时整批拒绝。与 ``toggle_camera`` 不同,**不**调 refresh_cameras /
        _sync_camera_adapter / _restart_perception_engine——拾音黑名单在引擎入口与
        client.py dispatch 阶段实时读取(KVRepo.set 已同步更新进程内缓存),下一感知窗
        即生效,无需重建 manager 或重启。本地拉流不变(音频仍解码进缓冲,只是不被处理)。

        拾音同样按**整台相机**走（拾音白名单存物理 did），合成 did（``did:ch{n}``）先归一。
        """
        all_dids = [physical_camera_did(i["did"]) for i in items]

        cameras = await self._miot_proxy.get_cameras() or {}
        unknown = [d for d in all_dids if d not in cameras]
        if unknown:
            raise ValidationException(
                f"Unknown camera did(s) {unknown}; valid: {sorted(cameras.keys())}"
            )

        # 拾音从属于感知：感知**整台关闭**(所有通道都拉黑)的相机不允许设置拾音。前端会把这类
        # 相机的拾音开关置灰,这里再兜一道防脏请求。关相机不改写拾音白名单——存储偏好保留,
        # 相机重新启用后旧拾音设置自动生效(「自动关」是派生生效态,不落库)。拾音是相机级
        # (mic 只在球机/ch0)，故按物理 did 判「整台是否全关」。
        denied = denied_camera_dids(self._kv_repo)

        def _cc(pdid: str) -> int:
            return getattr(cameras.get(pdid), "channel_count", None) or 1

        disabled = [
            d for d in all_dids if len(denied_channels_of(denied, d, _cc(d))) >= _cc(d)
        ]
        if disabled:
            raise ValidationException(
                f"摄像头感知已关闭，无法设置声音（{disabled}）；请先开启该摄像头感知"
            )

        enable_dids = [
            physical_camera_did(i["did"]) for i in items if i["voice_in_use"]
        ]
        disable_dids = [
            physical_camera_did(i["did"]) for i in items if not i["voice_in_use"]
        ]
        if disable_dids:
            set_cameras_voice_in_use(self._kv_repo, disable_dids, False)
        if enable_dids:
            set_cameras_voice_in_use(self._kv_repo, enable_dids, True)
        # 返回受影响的相机，结构与 list_cameras_with_state 一致
        all_cameras = await self.list_cameras_with_state()
        affected = [cam for cam in all_cameras if cam["did"] in set(all_dids)]
        return affected

    def _resolve_prompt_target_dids(self, raw: str, cameras: dict) -> list[str]:
        """把一个 raw did（合成通道 did ``cam:chN`` / 裸物理 did）解析成**存储用的合成
        did 列表**——与 ``list_cameras_with_state`` / 感知注入侧的 key 口径一致。

        - 未知物理 did → ValidationException（防 typo）。
        - ``:chN`` 越界或格式非法 → ValidationException（后端唯一执法点，同 toggle_camera）。
        - 裸多通道 did → 展成全部通道（该台各路设同一条须知）；单摄 → 裸 did（cc=1）。
        """
        pdid = physical_camera_did(raw)
        if pdid not in cameras:
            raise ValidationException(
                f"Unknown camera did(s) ['{raw}']; valid: {sorted(cameras.keys())}"
            )
        cc = getattr(cameras.get(pdid), "channel_count", None) or 1
        if ":ch" in raw:
            _, ch_str = raw.rsplit(":ch", 1)
            try:
                ch = int(ch_str)
            except ValueError:
                raise ValidationException(f"非法通道号（格式错误）: {raw}")
            if not (0 <= ch < cc):
                raise ValidationException(f"非法通道号（越界）: {raw}")
            chans = [ch]
        else:
            chans = list(range(cc))
        return [synthetic_camera_did(pdid, c, cc) for c in chans]

    async def set_camera_prompt(self, items: list[dict]) -> list[dict]:
        """批量设置相机自定义「感知须知」prompt。每项 {"did": str, "prompt": str}。

        ``did`` 可为合成通道 did（``cam:chN``，双摄逐路）或裸物理 did（多通道 = 全通道设
        同一条，单摄 = 它自己）。``prompt`` strip 后须非空（空串在 schema 层已拒）。校验：
        未知 did、越界通道、超 ``MAX_CAMERA_PROMPT_LEN`` 全部通过才写。

        **不**从属于感知 / 拾音开关——关着的相机也可预配 prompt，只在被感知时逐窗注入生效。
        不 refresh / _sync / _restart——引擎每感知窗按合成 did 实时读 KV。
        """
        cameras = await self._miot_proxy.get_cameras() or {}

        too_long = [
            i["did"]
            for i in items
            if len((i.get("prompt") or "").strip()) > MAX_CAMERA_PROMPT_LEN
        ]
        if too_long:
            raise ValidationException(
                f"感知须知过长（超过 {MAX_CAMERA_PROMPT_LEN} 字）：{too_long}"
            )

        # 先全解析 + 校验（任一非法整批不写），再统一落库。
        resolved = [
            (self._resolve_prompt_target_dids(i["did"], cameras), i.get("prompt") or "")
            for i in items
        ]
        touched_physical = {physical_camera_did(i["did"]) for i in items}
        for syn_dids, prompt in resolved:
            for syn in syn_dids:
                set_camera_prompt(self._kv_repo, syn, prompt)
        all_cameras = await self.list_cameras_with_state()
        affected = [cam for cam in all_cameras if cam["did"] in touched_physical]
        return affected

    async def clear_camera_prompt(self, dids: list[str]) -> list[dict]:
        """批量清除相机自定义「感知须知」prompt。参数只传 did 列表（合成 / 裸物理均可）。

        校验未知 did / 越界通道；裸多通道 did 清全部通道。不 refresh / _sync / _restart。
        """
        cameras = await self._miot_proxy.get_cameras() or {}
        resolved = [self._resolve_prompt_target_dids(d, cameras) for d in dids]
        touched_physical = {physical_camera_did(d) for d in dids}
        for syn_dids in resolved:
            for syn in syn_dids:
                clear_camera_prompt(self._kv_repo, syn)
        all_cameras = await self.list_cameras_with_state()
        affected = [cam for cam in all_cameras if cam["did"] in touched_physical]
        return affected

    async def toggle_camera_crop(self, items: list[dict]) -> list[dict]:
        """批量切换相机 Smart Crop（智能裁切增强）状态。每项 {"did": str, "crop_in_use": bool}。

        关闭 = 该机位改走全景路径（不裁切），视频分辨率档不变。裁不裁是**机位级**判断：
        门口窄视野机位裁了收益小、客厅广角机位收益大，故逐路可配。

        ``did`` 可为合成通道 did（``cam:chN``，双摄逐路）或裸物理 did（多通道 = 全通道设同一
        值），口径与 ``set_camera_prompt`` 完全一致（复用 ``_resolve_prompt_target_dids``：
        未知 did / 通道号格式非法 / 通道越界都在那里拒，后端是唯一执法点）。**全部校验通过
        后才写**，不半写。

        与全局双闸（``crop_enhance.enabled`` / ``user_enabled``）相与：全局关时本开关设了也
        不生效（不报错——允许预配置，同 prompt）。**不**像拾音那样要求相机感知已启用：裁切
        不涉隐私，给已关闭的机位预配置无害。

        不 refresh / _sync / _restart —— 引擎每感知窗按合成 did 实时读 KV，下一窗即生效。
        """
        cameras = await self._miot_proxy.get_cameras() or {}
        # 先整批解析 + 校验（任一项非法即抛，不写任何 KV），再统一写。
        resolved = [
            (
                self._resolve_prompt_target_dids(i["did"], cameras),
                bool(i["crop_in_use"]),
            )
            for i in items
        ]
        touched_physical = {physical_camera_did(i["did"]) for i in items}
        # 同一 did 出现多次时按最后一项为准（同 toggle_camera 的"后到覆盖先到"）：先收敛成
        # syn_did → in_use，再按值分两批写，避免同一 did 先加后删的中间写。
        # 注意这条**不是**本层三个批量端点的共同语义：toggle_camera_voice 没有这一步
        # （直接按取值分两个 list、固定先关后开），同一 did 取值冲突时恒倒向"开"。
        # 那是既有行为，本 PR 不改；要动的话把这里这几行搬过去即可。
        wanted: dict[str, bool] = {}
        for syn_dids, in_use in resolved:
            for syn in syn_dids:
                wanted[syn] = in_use
        enable_dids = [d for d, v in wanted.items() if v]
        disable_dids = [d for d, v in wanted.items() if not v]
        if disable_dids:
            set_cameras_crop_in_use(self._kv_repo, disable_dids, False)
        if enable_dids:
            set_cameras_crop_in_use(self._kv_repo, enable_dids, True)
        all_cameras = await self.list_cameras_with_state()
        affected = [cam for cam in all_cameras if cam["did"] in touched_physical]
        return affected

    def _camera_adapter(self):
        """Lazily fetch the perception camera adapter; returns None if unavailable."""
        try:
            from miloco.manager import get_manager

            return get_manager().perception_service._collector.get_adapter("camera")
        except Exception as e:
            logger.warning("Camera adapter lookup failed: %s", e)
            return None

    def _connected_camera_dids(self) -> set[str]:
        adapter = self._camera_adapter()
        return set(adapter.get_connected_devices().keys()) if adapter else set()

    async def _sync_camera_adapter(self) -> None:
        """Hot-sync camera connections after a scope change."""
        adapter = self._camera_adapter()
        if adapter is None:
            return
        try:
            await adapter.sync_devices()
        except Exception as e:
            logger.warning("Camera adapter sync after scope change failed: %s", e)

    async def trigger_scene(self, scene_id: str) -> bool:
        """Trigger a MIoT manual scene."""
        return await _trigger_scene(self._miot_proxy, scene_id)
