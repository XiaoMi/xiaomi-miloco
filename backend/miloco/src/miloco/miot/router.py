# Copyright (C) 2025 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""
Xiaomi IoT controller
Handles Xiaomi IoT device login, authorization, and device management
"""

import asyncio
import json
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Query, WebSocket
from fastapi.responses import HTMLResponse, Response
from fastapi.websockets import WebSocketDisconnect

from miloco.config import get_settings
from miloco.manager import get_manager
from miloco.middleware import (
    BusinessException,
    verify_token,
    verify_websocket_token,
)
from miloco.middleware.exceptions import BadRequestException, HTTPException
from miloco.miot.schema import (
    AuthorizeRequest,
    CameraCropToggleRequest,
    CameraPromptRequest,
    CameraToggleRequest,
    CameraVoiceToggleRequest,
    DeviceControlRequest,
    HomeSwitchRequest,
    MipsStatusResponse,
    SendNotifyRequest,
)
from miloco.miot.ws import (
    NalClipRecorder,
    miot_audio_stream_manager,
    miot_video_stream_manager,
)
from miloco.schema.common_schema import NormalResponse
from miloco.state import Entry
from miloco.utils.common import escape_for_js_string, safe_log
from miloco.utils.logger import cam_tag as _cam_tag

logger = logging.getLogger(name=__name__)


def _truncate_ws_reason(reason: str) -> str:
    """把 WS 关闭帧的 reason 截断到协议安全长度。

    WebSocket 关闭帧是 control frame,整帧 payload ≤125 字节;close code 占 2 字节,
    reason 只剩 ≤123 字节(RFC 6455 §5.5)。``websockets`` 库会严格校验,超长直接抛
    ``ProtocolError: control frame too long`` —— 于是"优雅关闭并带上原因"这步本身崩掉,
    连接被底层 abort,前端反而收到无信息的 1006 abnormal close,且每次都打一整条 ASGI
    traceback。典型触发:PPCS 没握手时 ``Camera ... not registered with SDK (likely PPCS
    not handshaken). Try ...`` 这条 100+ 字符的中英文 reason,UTF-8 编码后远超 123 字节。

    中文 3 字节/字,不能按字符数截 —— 按 UTF-8 字节截到 120(留 3 字节余量),且避免切在
    多字节字符中间(``errors="ignore"`` 丢掉被切碎的尾字节)。

    encode 用 ``errors="replace"``:reason 来自 ``f"Server error: {str(err)}"``,OS /
    文件系统类异常的 str 在 PEP 383 surrogateescape 下可能带孤立代理项,默认 strict
    encode 会抛 UnicodeEncodeError —— 那样本函数(本就是为防关闭路径崩溃而存在)反而
    自己崩在 encode 上,关闭失败退回无信息的 1006。replace 在**编码**方向把非法码位
    换成 ASCII ``?``(1 字节,不是解码方向的 U+FFFD �),稳且绝不会顶破 120 上限。
    """
    encoded = reason.encode("utf-8", errors="replace")
    # 注意:即便没超长也要返回 round-trip 后的串,不能 return 原 reason——原串可能含
    # 孤立代理项,直接交给 websocket.close() 仍会在它内部 encode 时崩。统一走 encoded。
    return encoded[:120].decode("utf-8", errors="ignore")


# 首帧看门狗:WS 注册成功(reg_id≥0)后,若摄像头在这么多秒内一帧都没出,判定为
# "连不上"(典型:摄像头跟 backend 不在同一局域网且 PPCS 中继也没建起来 / 摄像头离线 /
# 休眠)。给前端发一条明确的 error 信令再关,而不是让它永远停在"正在连接摄像头…"。
# 12s:米家 IPC 冷启动 + PPCS 握手 + 首个 IDR 通常 2-6s,12s 给弱网足够余量又不会让
# 真连不上的住户干等太久。
_FIRST_FRAME_TIMEOUT_S = 12.0

# 首帧超时后的续等窗口:摄像头会周期性静默(27s~7min 后自愈,见 memory/camera-periodic-
# silence-watchdog)。静默检测 30s 触发 destroy+create 重拉(约 15s 出帧),续等盖住这
# ~45s,期间出帧即解除,避免把「正在恢复的摄像头」误报成 unreachable 拆连接。
_GRACE_EXTENSION_S = 60.0

# reason 机器码 → 兜底文案的**单一映射**。前端（watch.html / hero.json）按 reason 查
# 自己的本地译文，这里的 message 只在「客户端缓存了旧版 watch.html、不认识新 reason」
# 时才显示——正因为它平时看不见，漂移最容易发生。整句文案在仓里共四处，收敛成
# 「一份来源 + 三处引用」：hero.json 是来源，watch.html 由
# web/tests/crossSubnetCopySync.test.ts 断言相等，本表由
# tests/test_watchdog_cross_subnet.py 直接读 hero.json 断言相等。改措辞先改 hero.json。
UNREACHABLE_MESSAGES = {
    "camera_unreachable_cross_subnet": (
        "跨网段拉流失败，建议将摄像头与主机接入同一网络，或把路由器设置为 全锥/开放 NAT"
    ),
    "camera_unreachable": "连不上摄像头(可能不在同一局域网,或摄像头离线)",
}


def _nat_blocked(camera_id: str) -> bool:
    """会话是否已被判定为跨网段 NAT 阻断，口径与相机列表的 ``stream_error`` 完全一致。

    缓存缺失/异常一律回退成「证据不足」（False）：宁可让看门狗照常续等，也不因一次
    缓存抖动提前把住户的连接判死。

    这是「是否跨 NAT 受阻」的**唯一判据入口**——第一道门就是缓存里的 ``cross_subnet``
    （见 ``MIoTProxy.stream_nat_blocked``），所以调用方不需要、也不应该再自己取一份
    跨网段标记去与本方法合取：那份快照会停在取值时刻，与本方法现取的结论错位。
    """
    try:
        return bool(get_manager().miot_proxy.stream_nat_blocked(camera_id))
    except Exception:  # noqa: BLE001
        return False


async def _first_frame_watchdog(
    websocket: WebSocket, camera_id: str, channel: int
) -> None:
    """等首帧;超时仍无帧 → 续等一段再判,给静默检测+重连留时间。

    被 ``video_stream_websocket`` 当后台 task 起。正常出帧时这个 task 等满
    ``_FIRST_FRAME_TIMEOUT_S`` 后发现 ``has_emitted_frame`` 为真,啥也不做退出。
    取消安全:住户在超时前主动关页 → 主流程 finally 里 cancel 本 task,
    ``CancelledError`` 直接向上抛,不吞。

    跨网段相机即便探测/注册成功也可能因路由器 NAT 类型限制拉流建不起来(首帧永不到),
    此时给跨 NAT 专属提示,而不是笼统的「可能不在同一局域网/离线」——后者对已跨网段
    的住户没有任何信息量。判据一律在**判定时刻现取** ``_nat_blocked``,不接受调用方
    传进来的快照:跨网段标记要等局域网首次探到这台相机才从空翻真(探测周期 5~45s,
    见 ``lan.py``),而住户往往在主机刚起、首包还没回来时就点开了播放页,那一刻的
    快照恒为假 —— 拿它合取会让本该短路的那群永远走满续等,还会与列表接口的
    ``stream_error`` 各说一套。
    """
    await asyncio.sleep(_FIRST_FRAME_TIMEOUT_S)
    if miot_video_stream_manager.has_emitted_frame(camera_id, channel):
        return
    # 已握有「跨网段 + 探测可达 + 原生会话卡在连接中超 60s」这组确定性证据时不再续等。
    # 续等是为了容忍相机周期性静默(27s~7min 后自愈),而那条链上相机是**出过帧**的
    # (状态 CONNECTED ⇒ _camera_connect_since 已被 pop ⇒ 这里恒 False),续等原样保留。
    # 反过来,一帧没出且会话已卡满 60s 的跨网段相机,这 60s 里既不会出帧,也等不到自愈:
    # 建连计时在原生管理器创建时就播种,通常远早于住户点开播放页,所以静默检测早已跑
    # 过并进入 5min 重建冷却;即便重建了,走的还是同一条被 NAT 阻断的路径。纯空转。
    if not _nat_blocked(camera_id):
        # 12s 无首帧:续等,期间出帧即解除(静默自愈 / 静默检测重连完成)。
        logger.info(
            "First-frame delayed, %s.%s — no frame in %.0fs, extending grace %.0fs",
            safe_log(camera_id), safe_log(channel),
            _FIRST_FRAME_TIMEOUT_S, _GRACE_EXTENSION_S,
        )
        await asyncio.sleep(_GRACE_EXTENSION_S)
        if miot_video_stream_manager.has_emitted_frame(camera_id, channel):
            return
        waited_s = _FIRST_FRAME_TIMEOUT_S + _GRACE_EXTENSION_S
    else:
        logger.warning(
            "First-frame watchdog short-circuited, %s.%s — NAT-blocked evidence "
            "already conclusive, skipping %.0fs grace",
            safe_log(camera_id), safe_log(channel), _GRACE_EXTENSION_S,
        )
        waited_s = _FIRST_FRAME_TIMEOUT_S
    # 实际等待时长按走过的出口算：短路那条只过了 12s，写死 72s 会让运维按 6 倍的
    # 时长反推「是不是等得不够久」，还和上一行刚打的 "skipping 60s grace" 自相矛盾。
    logger.warning(
        "First-frame watchdog fired, %s — no frame in %.0fs, camera likely "
        "unreachable (cross-LAN / offline / PPCS relay not established)",
        _cam_tag(camera_id, channel), waited_s,
    )
    # NAT 阻断判据在选文案时**重新取一次**：走续等那条路时又过了 60s，会话可能
    # 刚跨过 _STREAM_NAT_TIMEOUT。与列表接口的 stream_error 共用 stream_nat_blocked
    # 这个唯一入口（云端离线 / 局域网探不到 → 不给 NAT 提示），保证同一台相机在
    # 播放页与「家里此刻」卡片上不会各说一套——相机只是断电时，通用文案里的
    # 「或摄像头离线」才是对住户有用的线索，指向路由器 NAT 是错误方向。
    reason = (
        "camera_unreachable_cross_subnet"
        if _nat_blocked(camera_id)
        else "camera_unreachable"
    )
    message = UNREACHABLE_MESSAGES[reason]
    try:
        # reason 是给前端按机器码分流用的字段(camera_unreachable / 跨 NAT 专属);
        # 前端按 reason 查本地译文,未知 reason 才回退 message。两个都发。
        await websocket.send_text(
            json.dumps({
                "type": "error",
                "reason": reason,
                "message": message,
            })
        )
    except Exception as err:
        # send 失败基本意味着连接已被对端关掉——再 close 也是白搭,还会再抛一条
        # error 把"连接没了"这件正常事刷成两条 ERROR。直接收尾,主流程 finally 的
        # close_connection 负责清理。降到 info,不混进真 error。
        logger.info("watchdog send skipped (conn likely gone), %s: %s",
                    _cam_tag(camera_id, channel), safe_log(err))
        return
    try:
        # 1011 + 短 reason(已被 _truncate_ws_reason 口径约束在 control frame 上限内)。
        # 复用上面的 reason——与发信令的 reason 同源,保证 close 端与前端展示一致,
        # 不会出现「改了信令忘了改 close」的分裂。
        await websocket.close(
            code=1011, reason=_truncate_ws_reason(reason)
        )
    except Exception as err:
        logger.info("watchdog close failed, %s: %s",
                    _cam_tag(camera_id, channel), safe_log(err))


router = APIRouter(prefix="/miot", tags=["Xiaomi IoT"])

manager = get_manager()


@router.post(
    "/authorize",
    summary="Submit Xiaomi authorization code obtained from redirect page",
    response_model=NormalResponse,
)
async def authorize_miot(
    request: AuthorizeRequest,
    current_user: str = Depends(verify_token),
):
    """Exchange the authorization code (pasted by user) for an access token."""
    logger.info("MiOT authorize API called, user: %s", safe_log(current_user))
    # data 里带回 account_changed / scope_preserved：命令行与 web 都据此决定
    # 要不要再跑一遍选家流程（它是「唯一启用」语义，会覆写家庭白名单，把后端
    # 刚保住的配置又冲掉），并据此告知住户配置是保留了还是重置了。老客户端
    # 忽略多出的字段即可。
    result = await manager.miot_service.authorize_with_code(
        request.code, request.state
    )
    return NormalResponse(code=0, message="MiOT authorized successfully", data=result)


@router.get("/status", summary="Check MiOT bind status", response_model=NormalResponse)
async def get_miot_bind_status(current_user: str = Depends(verify_token)):
    """Check MiOT bind status"""
    logger.info("MiOT bind status API called, user: %s", safe_log(current_user))
    result = await manager.miot_service.get_miot_bind_status()
    return NormalResponse(
        code=0, message="Bind status checked successfully", data=result
    )


@router.post("/bind", summary="Bind MiOT account", response_model=NormalResponse)
async def bind_miot(current_user: str = Depends(verify_token)):
    """Bind MiOT account: get OAuth URL for authorization"""
    logger.info("MiOT bind API called, user: %s", safe_log(current_user))
    result = await manager.miot_service.bind_miot()
    return NormalResponse(
        code=0, message="OAuth URL generated successfully", data=result
    )


@router.post("/unbind", summary="Unbind MiOT account", response_model=NormalResponse)
async def unbind_miot(current_user: str = Depends(verify_token)):
    """Unbind MiOT account: clear all MiOT state"""
    logger.info("MiOT unbind API called, user: %s", safe_log(current_user))
    await manager.miot_service.unbind_miot()
    return NormalResponse(code=0, message="MiOT unbound successfully", data=None)


@router.get(
    "/login_status", summary="Check MiOT login status", response_model=NormalResponse
)
async def get_miot_login_status(current_user: str = Depends(verify_token)):
    """Check MiOT login status"""
    logger.info("MiOT login status API called, user: %s", safe_log(current_user))

    result = await manager.miot_service.get_miot_login_status()

    logger.info("MiOT login status: Login successful")
    return NormalResponse(
        code=0, message="Login status checked successfully", data=result
    )


@router.get(
    path="/user_info",
    summary="Get MiOT user information",
    response_model=NormalResponse,
)
async def get_miot_user_info(current_user: str = Depends(verify_token)):
    """Get MiOT user information"""
    logger.info("Get MiOT user info API called, user: %s", safe_log(current_user))

    user_info = await manager.miot_service.get_miot_user_info()

    logger.info("Successfully retrieved Xiaomi Home user information")
    return NormalResponse(
        code=0, message="MiOT user information retrieved successfully", data=user_info
    )


@router.get(
    path="/camera_list", summary="Get MiOT camera list", response_model=NormalResponse
)
async def get_miot_camera_list(current_user: str = Depends(verify_token)):
    """Get MiOT camera list"""
    logger.info("Get MiOT camera list API called, user: %s", safe_log(current_user))

    camera_list = await manager.miot_service.get_miot_camera_list()

    logger.info(
        "Successfully retrieved Xiaomi Home camera list - Count: %s", len(camera_list)
    )
    return NormalResponse(
        code=0, message="MiOT camera list retrieved successfully", data=camera_list
    )


@router.get(
    path="/device_list", summary="Get MiOT device list", response_model=NormalResponse
)
async def get_miot_device_list(current_user: str = Depends(verify_token)):
    """Get MiOT device list"""
    logger.info("get miot device list, user: %s", safe_log(current_user))
    device_list = await manager.miot_service.get_miot_device_list()
    logger.info(
        "Successfully retrieved Xiaomi Home device list - Count: %s", len(device_list)
    )
    return NormalResponse(
        code=0, message="MiOT device list retrieved successfully", data=device_list
    )


@router.get(
    path="/home",
    summary="Get home info (devices, areas, scenes, persons)",
    response_model=NormalResponse,
)
async def get_home_info(
    current_user: str = Depends(verify_token),
    refresh: bool = Query(False, description="true = 先刷新云端设备/摄像头/场景"),
):
    """Get home info for CLI。refresh=true 触发 device refresh。"""
    logger.info(
        "Get home info API called, user=%s, refresh=%s",
        safe_log(current_user),
        safe_log(refresh),
    )
    data = await manager.miot_service.get_home_info(refresh=refresh)
    return NormalResponse(code=0, message="Home info retrieved successfully", data=data)


@router.get(
    path="/devices/{did}/spec",
    summary="Get single device spec",
    response_model=NormalResponse,
)
async def get_device_spec(did: str, current_user: str = Depends(verify_token)):
    """Get spec for a single device (轻量，不拉全量 home_info)。"""
    logger.info("Get device spec API called, user=%s, did=%s", safe_log(current_user), safe_log(did))
    data = await manager.miot_service.get_device_spec(did)
    return NormalResponse(code=0, message="ok", data=data)


def build_state_stats(store, push_writer) -> dict:
    """容器与推送写入器的计数。

    **写入器缺席给空 dict，不抛。** 生产 HTTP 路径打不到这个分支：``_wire_iot_push()``
    在 ``initialize()`` 里无条件跑，而 uvicorn 是 lifespan 启动段跑完才绑监听端口。留
    着是为了这个函数能脱离 Manager 单测 —— 别照它给 ``initialize()`` 里赋的其它服务
    也补一圈判空。
    """
    return {
        "store": store.stats(),
        "push": push_writer.stats() if push_writer is not None else {},
    }


def build_state_dump(store, pattern: str, limit: int) -> dict:
    """按 pattern 取容器的文本转储，超长截断。

    **截断而不是拒绝，但 ``total_lines`` 必须是截断前的真实行数、``truncated`` 必须
    明说** —— 否则调用方会把截断后的 lines 当成整棵树。
    """
    lines = store.dump(pattern).splitlines()
    total_lines = len(lines)
    return {
        "pattern": pattern,
        "total_lines": total_lines,
        "truncated": total_lines > limit,
        "lines": lines[:limit],
    }


def _device_subtree(snapshot: dict) -> dict:
    """snapshot 保留从根开始的完整路径，这里剥到 ``device/<did>`` 那一层。"""
    iot = snapshot.get("iot")
    if not isinstance(iot, dict):
        return {}
    device = iot.get("device")
    return device if isinstance(device, dict) else {}


def build_device_states(store) -> dict:
    """按 did 聚合状态容器里的属性快照，供设备页一次取全。

    路径口径与 iot 规则源一致：``iot/device/<did>/prop/<iid>`` 是属性值，
    ``iot/device/<did>/status/online`` 是在线标志。属性名保留容器里的原始 iid
    （形如 ``2.1``），前缀 ``prop.`` 由展示层补 —— 容器是事实来源，不在导出时改口径。

    不访问米家云：数据来自启动对齐与属性推送。容器里没有的设备不会出现在结果里，
    调用方按在线态兜底。``reported_at_ms`` 取该设备所有叶子最后一次上报时间的最大值，
    给展示层判断数据是否过期用。
    """
    props = _device_subtree(store.snapshot("iot/device/*/prop/**", with_meta=True))
    try:
        online = _device_subtree(
            store.snapshot("iot/device/*/status/online", with_meta=True)
        )
    except ValueError:
        # 整条 pattern 只命中中间节点时 snapshot 会抛；这里只是少一个可选字段。
        online = {}

    devices: dict[str, dict] = {}
    for did in sorted(set(props) | set(online)):
        raw_props = (props.get(did) or {}).get("prop") or {}
        values: dict[str, object] = {}
        reported_at = 0
        if isinstance(raw_props, dict):
            for iid, entry in raw_props.items():
                if not isinstance(entry, Entry):
                    continue
                values[iid] = entry.value
                reported_at = max(reported_at, entry.last_reported)

        online_entry = ((online.get(did) or {}).get("status") or {}).get("online")
        online_value: bool | None = None
        if isinstance(online_entry, Entry):
            online_value = bool(online_entry.value)
            reported_at = max(reported_at, online_entry.last_reported)

        if not values and online_value is None:
            continue
        devices[did] = {
            "online": online_value,
            "props": values,
            "reported_at_ms": reported_at or None,
        }
    return {"devices": devices}


@router.get(
    path="/state/stats",
    summary="State container and push counters",
    response_model=NormalResponse,
)
async def get_state_stats(current_user: str = Depends(verify_token)):
    """容器与推送的计数。**debug 级日志**：这个端点天然会被轮询（判「推送通没通」就
    是反复读它），一边 tail 日志排查一边轮询它，自己的轮询会刷进正在读的那份日志。"""
    logger.debug("State stats API called, user=%s", safe_log(current_user))
    data = build_state_stats(manager.state_store, manager.iot_push_writer)
    return NormalResponse(code=0, message="ok", data=data)


@router.get(
    path="/state/dump",
    summary="Dump the state container",
    response_model=NormalResponse,
)
async def get_state_dump(
    pattern: str = Query("**", description="路径 pattern，例如 iot/device/*/prop/*"),
    limit: int = Query(500, ge=1, le=5000),
    current_user: str = Depends(verify_token),
):
    """按 pattern 转储容器。比 stats 重、调用少，留一条 info 痕迹是合理的。"""
    logger.info(
        "State dump API called, user=%s, pattern=%s, limit=%s",
        safe_log(current_user),
        safe_log(pattern),
        safe_log(limit),
    )
    try:
        data = build_state_dump(manager.state_store, pattern, limit)
    except ValueError as e:
        # 本模块的 HTTPException 是 miloco 自己那个 (message, status_code)，
        # 不是 FastAPI 的 (status_code, detail) —— 传错会 TypeError 变 500。
        raise BadRequestException(str(e)) from e
    return NormalResponse(code=0, message="ok", data=data)


@router.get(
    path="/state/devices",
    summary="Bulk device property snapshot from the state container",
    response_model=NormalResponse,
)
async def get_state_devices(current_user: str = Depends(verify_token)):
    """一次返回所有设备的属性当前值与在线标志。

    替代设备页逐台请求 ``/devices/{did}/status``（131 台设备会打出 131 个云端请求，
    并发 6、单次 2.5s，既慢又可能触发 MiOT -704 限频）。本端点只读内存容器，不访问
    米家云。
    """
    logger.info("State devices API called, user=%s", safe_log(current_user))
    data = build_device_states(manager.state_store)
    return NormalResponse(code=0, message="ok", data=data)


@router.post(
    path="/devices/{did}/control",
    summary="Control device property or action",
    response_model=NormalResponse,
)
async def control_device(
    did: str,
    request: DeviceControlRequest,
    current_user: str = Depends(verify_token),
):
    """Control device: set_property / set_properties / call_action"""
    logger.info(
        "Control device API called, user: %s, did: %s, type: %s",
        safe_log(current_user),
        safe_log(did),
        safe_log(request.type),
    )
    data = await manager.miot_service.control_device(did, request)
    return NormalResponse(
        code=0, message="Device control executed successfully", data=data
    )


@router.get(
    path="/device_history",
    summary="Get per-device recent-iid history (capacity-limited LRU)",
    response_model=NormalResponse,
)
async def get_device_history(current_user: str = Depends(verify_token)):
    """Return the full LRU snapshot keyed by did. Touches are written
    server-side by control_device / get_device_status; clients read but do
    not write."""
    data = await manager.miot_service.lru_snapshot()
    return NormalResponse(code=0, message="ok", data=data)


@router.get(
    path="/devices/{did}/status",
    summary="Get device property status",
    response_model=NormalResponse,
)
async def get_device_status(
    did: str,
    iid: str | None = None,
    current_user: str = Depends(verify_token),
):
    """Get device property values. iid: comma-separated prop IIDs, e.g. prop.2.1,prop.2.2"""
    logger.info(
        "Get device status API called, user: %s, did: %s, iid: %s",
        safe_log(current_user),
        safe_log(did),
        safe_log(iid),
    )
    iids = [i.strip() for i in iid.split(",")] if iid else None
    data = await manager.miot_service.get_device_status(did, iids)
    return NormalResponse(
        code=0, message="Device status retrieved successfully", data=data
    )


@router.post(
    path="/scenes",
    summary="Create a manual scene (not yet implemented)",
    response_model=NormalResponse,
)
async def create_scene(
    current_user: str = Depends(verify_token),
):
    """Create a MIoT manual scene — not yet supported by MiOT API"""
    raise HTTPException(message="Scene creation is not yet supported", status_code=501)


@router.post(
    path="/scenes/{scene_id}/trigger",
    summary="Trigger a manual scene",
    response_model=NormalResponse,
)
async def trigger_scene(
    scene_id: str,
    current_user: str = Depends(verify_token),
):
    """Trigger a MIoT manual scene"""
    logger.info(
        "Trigger scene API called, user: %s, scene_id: %s", safe_log(current_user), safe_log(scene_id)
    )
    success = await manager.miot_service.trigger_scene(scene_id)
    if not success:
        raise BusinessException("Scene trigger failed")
    return NormalResponse(code=0, message="Scene triggered successfully", data=None)


@router.get(
    path="/refresh_miot_all_info",
    summary="Refresh MiOT all information",
    response_model=NormalResponse,
)
async def refresh_miot_all_info(current_user: str = Depends(verify_token)):
    """Refresh MiOT all information"""
    logger.info("Refresh MiOT all info API called, user: %s", safe_log(current_user))
    result = await manager.miot_service.refresh_miot_all_info()
    logger.info("MiOT information refresh completed: %s", result)
    return NormalResponse(
        code=0, message="MiOT information refresh completed", data=result
    )


@router.get(
    path="/refresh_camera_online",
    summary="Lightweight refresh of camera online status (does not perturb streams)",
    response_model=NormalResponse,
)
async def refresh_camera_online(current_user: str = Depends(verify_token)):
    """轻量刷新相机在线状态——只重拉 SDK 列表更新缓存元数据,不动解码/流。
    供前端「此刻」页加载前调,让"已离线/在线"判断不读陈旧缓存(相机重新上线后
    list_cameras_with_state 的缓存本不会自愈),且不像 refresh_miot_cameras 那样卡流。"""
    result = await manager.miot_service.refresh_camera_online()
    return NormalResponse(code=0, message="ok", data=result)


@router.get(
    path="/refresh_miot_cameras",
    summary="Refresh MiOT camera information",
    response_model=NormalResponse,
)
async def refresh_miot_cameras(current_user: str = Depends(verify_token)):
    """Refresh MiOT camera information"""
    logger.info("Refresh MiOT cameras API called, user: %s", safe_log(current_user))

    result = await manager.miot_service.refresh_miot_cameras()

    logger.info("Successfully refreshed Xiaomi Home camera information")
    return NormalResponse(
        code=0, message="MiOT camera information refreshed successfully", data=result
    )


@router.get(
    path="/refresh_miot_scenes",
    summary="Refresh MiOT scene information",
    response_model=NormalResponse,
)
async def refresh_miot_scenes(current_user: str = Depends(verify_token)):
    """Refresh MiOT scene information"""
    logger.info("Refresh MiOT scenes API called, user: %s", safe_log(current_user))

    result = await manager.miot_service.refresh_miot_scenes()

    logger.info("Successfully refreshed Xiaomi Home scene information")
    return NormalResponse(
        code=0, message="MiOT scene information refreshed successfully", data=result
    )


@router.get(
    path="/refresh_miot_user_info",
    summary="Refresh MiOT user information",
    response_model=NormalResponse,
)
async def refresh_miot_user_info(current_user: str = Depends(verify_token)):
    """Refresh MiOT user information"""
    logger.info("Refresh MiOT user info API called, user: %s", safe_log(current_user))

    result = await manager.miot_service.refresh_miot_user_info()

    logger.info("Successfully refreshed Xiaomi Home user information")
    return NormalResponse(
        code=0, message="MiOT user information refreshed successfully", data=result
    )


@router.get(
    path="/refresh_miot_devices",
    summary="Refresh MiOT device information",
    response_model=NormalResponse,
)
async def refresh_miot_devices(current_user: str = Depends(verify_token)):
    """Refresh MiOT device information"""
    logger.info("Refresh MiOT devices API called, user: %s", safe_log(current_user))

    result = await manager.miot_service.refresh_miot_devices()

    logger.info("Successfully refreshed Xiaomi Home device information")
    return NormalResponse(
        code=0, message="MiOT device information refreshed successfully", data=result
    )


@router.get(
    path="/mips_status",
    summary="Cloud MQTT (mips) subscription status",
    response_model=MipsStatusResponse,
)
async def mips_status(current_user: str = Depends(verify_token)):
    """Return cloud-MQTT connection / user-bind subscribe status.

    Useful for verifying whether real-time device-bind detection is
    currently working. ``last_error`` carries the broker reason code when
    the account-level subscribe was rejected.
    """
    return MipsStatusResponse.model_validate(manager.miot_service.get_mips_status())


@router.post(
    path="/send_notify", summary="Send notification", response_model=NormalResponse
)
async def send_notify(
    request: SendNotifyRequest, current_user: str = Depends(verify_token)
):
    """Send notification"""
    logger.info(
        # notify 是调用方 POST 上来的自由文本，schema 只约束非空、不限字符集——
        # 这是这一行里真正外部可控的那个值，比旁边那个更需要剥换行。
        "Send notify API called, notify: %s, user: %s",
        safe_log(request.notify),
        safe_log(current_user),
    )
    await manager.miot_service.send_notify(request.notify)
    return NormalResponse(code=0, message="Notification sent successfully", data=None)


# ─── scope: 家庭 / 相机接入范围 ──────────────────────────────────────────────


@router.get(
    path="/scope/homes",
    summary="List all homes with in_use flag",
    response_model=NormalResponse,
)
async def list_scope_homes(current_user: str = Depends(verify_token)):
    homes = await manager.miot_service.list_homes()
    return NormalResponse(code=0, message="ok", data=homes)


@router.put(
    path="/scope/homes",
    summary="Switch to a home (others auto-disabled)",
    response_model=NormalResponse,
)
async def switch_scope_home(
    request: HomeSwitchRequest, current_user: str = Depends(verify_token)
):
    data = await manager.miot_service.switch_home(request.home_id)
    return NormalResponse(code=0, message="ok", data=data)


@router.get(
    path="/scope/cameras",
    summary="List cameras with cloud_online / lan_reachable / awake / in_use / connected",
    response_model=NormalResponse,
)
async def list_scope_cameras(current_user: str = Depends(verify_token)):
    cameras = await manager.miot_service.list_cameras_with_state()
    return NormalResponse(code=0, message="ok", data=cameras)


@router.put(
    path="/scope/cameras",
    summary="Batch toggle cameras enable state",
    response_model=NormalResponse,
)
async def toggle_scope_camera(
    request: CameraToggleRequest, current_user: str = Depends(verify_token)
):
    data = await manager.miot_service.toggle_camera(
        [{"did": i.did, "in_use": i.in_use} for i in request.items]
    )
    return NormalResponse(code=0, message="ok", data=data)


@router.put(
    path="/scope/cameras/voice",
    summary="Batch toggle per-camera audio pickup (mic-off) state",
    response_model=NormalResponse,
)
async def toggle_scope_camera_voice(
    request: CameraVoiceToggleRequest, current_user: str = Depends(verify_token)
):
    # 单独端点(不复用 /scope/cameras)：拾音开关无投喂上限/离线校验、不重启感知引擎,
    # 与相机启用开关的 refresh/sync/restart 逻辑正交,分开更清晰。
    data = await manager.miot_service.toggle_camera_voice(
        [{"did": i.did, "voice_in_use": i.voice_in_use} for i in request.items]
    )
    return NormalResponse(code=0, message="ok", data=data)


@router.put(
    path="/scope/cameras/crop",
    summary="Batch toggle per-camera Smart Crop (adaptive crop) state",
    response_model=NormalResponse,
)
async def toggle_scope_camera_crop(
    request: CameraCropToggleRequest, current_user: str = Depends(verify_token)
):
    # 单独端点：裁切开关无投喂上限/离线校验、不从属于感知开关、不重启感知引擎（引擎逐窗
    # 实时读 KV）。按合成 did 逐路存取，与 prompt 同口径、与按整台走的启停/拾音不同。
    data = await manager.miot_service.toggle_camera_crop(
        [{"did": i.did, "crop_in_use": i.crop_in_use} for i in request.items]
    )
    return NormalResponse(code=0, message="ok", data=data)


@router.put(
    path="/scope/cameras/prompt",
    summary="Batch set per-camera perception prompt (scene guidance)",
    response_model=NormalResponse,
)
async def set_scope_camera_prompt(
    request: CameraPromptRequest, current_user: str = Depends(verify_token)
):
    # 设置自定义感知 prompt：与启用/拾音开关正交，不重启感知引擎（引擎逐窗实时读 KV）。
    # prompt 非空（空字符串在 schema 层被拒）。
    data = await manager.miot_service.set_camera_prompt(
        [{"did": i.did, "prompt": i.prompt} for i in request.items]
    )
    return NormalResponse(code=0, message="ok", data=data)


@router.delete(
    path="/scope/cameras/prompt",
    summary="Batch clear per-camera perception prompt",
    response_model=NormalResponse,
)
async def clear_scope_camera_prompt(
    did: list[str] = Query(
        ..., description="要清除的相机 did，可重复传多个批量清除（?did=a&did=b）"
    ),
    current_user: str = Depends(verify_token),
):
    # 清除自定义感知 prompt：显式 DELETE，did 走 query 参数、不带 body（DELETE body
    # 语义未定义、易被代理丢弃）。与启用/拾音开关正交，不重启感知引擎。
    data = await manager.miot_service.clear_camera_prompt(did)
    return NormalResponse(code=0, message="ok", data=data)


@router.post(
    "/record_clip",
    summary="Record N seconds from a camera and return mp4",
)
async def record_clip(
    camera_id: str = Query(..., description="MiOT camera did"),
    channel: int = Query(0, description="Camera channel (default 0)"),
    duration_ms: int = Query(
        15000, ge=2000, le=60000, description="Clip duration in ms (2–60s)"
    ),
    current_user: str = Depends(verify_token),
) -> Response:
    """Click-triggered camera clip → mp4.

    Piggybacks on :class:`MIoTVideoStreamManager`'s existing per-camera SDK
    subscription (multi_reg under the hood — no second PPCS stream against
    the camera). Lifecycle:

      1. Attach a :class:`NalClipRecorder` as a subscriber. If no WS client
         was watching this camera, ``start_video_stream`` runs now;
         otherwise we just join the existing fan-out.
      2. Recorder receives decoded BGR frames from the SDK callback and
         encodes them inline through libx264 (ultrafast / zerolatency) for
         ``duration_ms`` of wall time.
      3. mp4 container is flushed + closed in the recorder's worker thread.
      4. We detach. If we were the last subscriber, SDK teardown runs.

    Returns the mp4 bytes inline; the frontend feeds the blob straight into
    the existing ``/api/identity/persons/.../extract`` pipeline. No file
    is persisted to disk.

    Timeout = duration + 8s grace for the first BGR frame + encode flush.
    If the camera never yields a frame (offline / not handshaken), we
    return 504; register failures (camera not bound) return 503.
    """
    logger.info(
        "record_clip API called, user: %s, camera: %s, dur=%sms",
        safe_log(current_user), _cam_tag(camera_id, channel), safe_log(duration_ms),
    )
    recorder = NalClipRecorder(duration_ms=duration_ms)
    try:
        await miot_video_stream_manager.register_recorder(
            camera_id, channel, recorder,
        )
    except RuntimeError as e:
        # PPCS not handshaken / camera not bound — surface as 503 so the
        # browser can prompt the user to re-bind instead of hanging.
        logger.warning("record_clip register failed: %s", e)
        raise HTTPException(message=str(e), status_code=503)

    try:
        timeout_s = duration_ms / 1000.0 + 8.0
        try:
            mp4_bytes = await recorder.wait(timeout=timeout_s)
        except asyncio.TimeoutError:
            logger.warning(
                "record_clip timeout, %s — no keyframe within %ss",
                _cam_tag(camera_id, channel),
                # timeout_s 由 Query 参数 duration_ms 算出 → 污点传播过来,同样要消毒。
                # 先格式化再消毒,保住原来的 1 位小数。
                safe_log(f"{timeout_s:.1f}"),
            )
            raise HTTPException(
                message=(
                    "Recording timed out — camera produced no keyframe. "
                    "Check that the camera is online and bound."
                ),
                status_code=504,
            )
    finally:
        recorder.cancel()
        await miot_video_stream_manager.unregister_recorder(
            camera_id, channel, recorder,
        )

    logger.info(
        "record_clip OK, %s, %d bytes",
        _cam_tag(camera_id, channel), len(mp4_bytes),
    )
    return Response(
        content=mp4_bytes,
        media_type="video/mp4",
        headers={
            "Cache-Control": "no-store",
            # Suggested filename so the browser File API picks up a sensible
            # name if the blob is ever saved manually.
            "Content-Disposition":
                f'inline; filename="clip_{camera_id}_{channel}_{duration_ms}ms.mp4"',
        },
    )


@router.get("/watch", summary="Live camera view (browser)")
async def watch_page():
    """Serve the standalone live-view page.

    The page itself is unauthenticated (browsers can't set custom headers
    on the native WebSocket API, so auth is enforced at the WS level via
    ``?token=…``). To remove the friction of users having to paste the
    token into the URL, we substitute ``__MILOCO_TOKEN__`` in the template
    with the live ``server.token`` so the page can boot self-sufficiently.

    Trust note: anyone who can reach this URL effectively obtains the
    backend bearer token. That matches the existing trust model — the
    backend listens on 0.0.0.0 and trusts whoever holds ``server.token``.
    Don't expose this endpoint to untrusted networks.
    """
    settings = get_settings()
    token = settings.server.token or ""
    if not token:
        # token 真空(配置加载失败 / 运维清空)时返 503 比返一个连不上的 watch.html
        # 友好,住户看到错误页知道"配置出问题"而不是"摄像头连不上重试无效"。
        return HTMLResponse(
            content="<h1>503: server.token 未配置,无法启动 watch 页</h1>",
            status_code=503,
        )
    template = (settings.directories.static_dir / "watch.html").read_text(
        encoding="utf-8"
    )
    # 跟 main.py spa_handler 共用 escape_for_js_string 同 helper,改一边即同步两边。
    html = template.replace("__MILOCO_TOKEN__", escape_for_js_string(token))
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store"},
    )


@router.websocket("/ws/video_stream")
async def video_stream_websocket(
    websocket: WebSocket,
    camera_id: str,
    channel: int,
    current_user: str = Depends(verify_websocket_token),
):
    """Video stream WebSocket."""
    logger.info(
        "WebSocket connection request, %s, %s",
        safe_log(current_user),
        _cam_tag(camera_id, channel),
    )
    start_time: datetime = datetime.now()
    token_hash: str = str(hash(websocket.cookies.get("access_token")))
    cid: str | None = None
    watchdog: asyncio.Task | None = None
    try:
        await websocket.accept()
        cid = await miot_video_stream_manager.new_connection(
            websocket=websocket,
            user_name=current_user,
            token_hash=token_hash,
            camera_id=camera_id,
            channel=channel,
        )
        # 注册成功(reg_id≥0)只代表 SDK 收下了订阅,不代表摄像头真能出帧。跨局域网
        # 且 PPCS 中继没建起来时,reg_id≥0 但永远没帧,前端会死等。起首帧看门狗,
        # 超时无帧就发 error 信令告知住户连不上。
        #
        # late-joiner 优化:摄像头已在出帧(_camera_seen_keyframe 已含该 tag,即已向
        # 某个 WS 广播过首帧)时,说明它显然可达,本连接不可能"连不上",起看门狗纯属
        # 白烧一个 12s noop task——高频刷新页时尤其浪费。此处无锁读 has_emitted_frame
        # 与 new_connection 内部的 lock 不同步,有极小 TOCTOU 窗口,但最坏后果仅是
        # "该起没起/不该起起了"一个 noop task,无正确性影响。
        # 注:recorder-only 窗口(只在录制、无 WS)keyframe 尚未向任何 WS 广播过,
        # has_emitted_frame 为 False,新开 tab 仍会起一次看门狗;首个真 IDR(≤~1.2s)
        # 会让它 no-op 退出,无害。
        # (watchdog 已在 try 外声明为 None,供 accept/new_connection 早抛时 finally 安全读)
        if not miot_video_stream_manager.has_emitted_frame(camera_id, channel):
            # 跨网段/NAT 阻断判据不在这里取:看门狗最长要睡 72s 才判定,而局域网首次
            # 探到这台相机(探测周期 5~45s)才会把跨网段标记从空翻真——此刻取的快照
            # 在「主机刚起、住户第一时间点开播放页」这个最典型入口下恒为假。判据
            # 一律由看门狗在判定时刻现取 _nat_blocked。
            watchdog = asyncio.create_task(
                _first_frame_watchdog(websocket, camera_id, channel)
            )
            # 检索异常防 "Task exception was never retrieved" 噪音:看门狗体内已全
            # try/except,当前不会抛;但 task 从不被 await(只在 finally cancel),加这
            # 个 done-callback 兜住将来有人在 watchdog 里加未包裹 await 抛错的回归。
            # cancelled() 时不碰 exception()(否则抛 CancelledError),非取消才读。
            watchdog.add_done_callback(
                lambda t: None if t.cancelled() else t.exception()
            )
        while True:
            try:
                message = await websocket.receive_text()
                logger.info("Received message from client, %s", message)
            except WebSocketDisconnect:
                # 看门狗判定连不上后主动 close,或住户关页——recv 抛 disconnect 是
                # 预期的正常收尾,不是异常。降到 info,别跟真 error 混淆刷 ERROR 噪音。
                logger.info("Client closed, %s", _cam_tag(camera_id, channel))
                break
            except Exception as err:
                logger.error("WebSocket error: %s", err)
                break
    except WebSocketDisconnect:
        logger.info("Client disconnected, %s", _cam_tag(camera_id, channel))
    except Exception as err:
        logger.error("WebSocket error, %s", err)
        await websocket.close(
            code=1011, reason=_truncate_ws_reason(f"Server error: {str(err)}")
        )
    finally:
        # 住户主动关页 / 出帧正常退出时,看门狗可能还在 sleep——取消它,避免它在连接
        # 已关后再去 send/close 一个死 socket。task 还没起(accept 前就异常)时为 None。
        if watchdog is not None:
            watchdog.cancel()
        logger.info(
            "Websocket connect duration[%.2fs], %s",
            (datetime.now() - start_time).total_seconds(),
            _cam_tag(camera_id, channel),
        )
        if cid:
            await miot_video_stream_manager.close_connection(
                user_name=current_user,
                token_hash=token_hash,
                camera_id=camera_id,
                channel=channel,
                cid=cid,
            )


@router.websocket("/ws/audio_stream")
async def audio_stream_websocket(
    websocket: WebSocket,
    camera_id: str,
    channel: int,
    current_user: str = Depends(verify_websocket_token),
):
    """Audio stream WebSocket."""
    logger.info(
        "Audio WebSocket connection request, %s, %s",
        safe_log(current_user),
        _cam_tag(camera_id, channel),
    )
    start_time: datetime = datetime.now()
    token_hash: str = str(hash(websocket.cookies.get("access_token")))
    cid: str | None = None
    try:
        await websocket.accept()
        cid = await miot_audio_stream_manager.new_connection(
            websocket=websocket,
            user_name=current_user,
            token_hash=token_hash,
            camera_id=camera_id,
            channel=channel,
        )
        while True:
            try:
                message = await websocket.receive_text()
                logger.debug("Received message from audio client, %s", message)
            except WebSocketDisconnect:
                # 住户关页是正常收尾,不是异常——跟 video 端点对齐,降到 info 避免
                # 跟真 error 混淆刷 ERROR 噪音。
                logger.info("Audio client closed, %s", _cam_tag(camera_id, channel))
                break
            except Exception as err:
                logger.error("Audio WebSocket error: %s", err)
                break
    except WebSocketDisconnect:
        logger.info("Audio client disconnected, %s", _cam_tag(camera_id, channel))
    except Exception as err:
        logger.error("Audio WebSocket error, %s", err)
        await websocket.close(
            code=1011, reason=_truncate_ws_reason(f"Server error: {str(err)}")
        )
    finally:
        logger.info(
            "Audio WebSocket connect duration[%.2fs], %s",
            (datetime.now() - start_time).total_seconds(),
            _cam_tag(camera_id, channel),
        )
        if cid:
            await miot_audio_stream_manager.close_connection(
                user_name=current_user,
                token_hash=token_hash,
                camera_id=camera_id,
                channel=channel,
                cid=cid,
            )
