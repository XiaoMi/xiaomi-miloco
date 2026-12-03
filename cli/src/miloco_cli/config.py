"""CLI 配置管理 (``$MILOCO_HOME/config.json``)。

- 结构与 ``backend/miloco/src/miloco/config/settings.schema.json`` 对齐
- 优先级：环境变量 (``MILOCO_*`` / ``MILOCO_SERVER__*`` / ``MILOCO_MODEL__OMNI__*``)
  > ``$MILOCO_HOME/config.json`` > 默认值。
- Token 由 miloco 后端 bootstrap 写入 ``server.token``，CLI 不应覆盖。

schema 白名单与类型由常量 ``_SCHEMA_PATHS`` 维护。新增字段时按段同步：核心段
（``debug`` / ``server`` / ``agent`` / ``model``）同步 ``settings.schema.json``；其余段
（``perception`` / ``rule`` / ``camera`` …）schema.json 按设计不覆盖（见
``knowledge/06-dev-guide/dev-guide.md``），以 ``settings.yaml`` + ``settings.py`` 的
pydantic 模型为准。

默认值（元组第 2 项）一律对齐后端**实际生效**的默认值：``settings.yaml`` 里有该 key 就取
yaml 的值，没有才取 ``settings.py`` 对应 pydantic 字段的默认值。对齐由
``backend/miloco/tests/test_cli_schema_defaults.py`` 守卫。
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any


def _default_runtime_env() -> Path:
    """返回当前用户的默认 runtime 指针文件路径。"""
    return Path.home() / ".config" / "miloco" / "default.env"


def _read_env_file(path: Path) -> dict[str, str]:
    """读取格式受限的 ``KEY=VALUE`` 环境文件。

    解析规则需与 ``scripts/install.py::_read_runtime_pointer`` 保持一致；
    Hermes 安装脚本中也有等价写入逻辑，因为独立安装脚本不能
    导入 CLI 包。
    """
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        try:
            assignment = shlex.split(line, comments=False, posix=True)
        except ValueError:
            continue
        if len(assignment) != 1 or "=" not in assignment[0]:
            continue
        key, _, value = assignment[0].partition("=")
        key = key.strip()
        if not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        if not all(c.isalnum() or c == "_" for c in key):
            continue
        out[key] = value
    return out


def _runtime_env_candidates() -> list[Path]:
    candidates: list[Path] = []
    if runtime_env := os.environ.get("MILOCO_RUNTIME_ENV"):
        candidates.append(Path(runtime_env).expanduser())
    default = _default_runtime_env()
    if default not in candidates:
        candidates.append(default)
    return candidates


def read_runtime_env() -> dict[str, str]:
    """读取默认指针，并将可选 profile 覆盖到默认值之上。

    Linux supervisord 会接收这里解析出的全部键；macOS LaunchAgent 仅透传
    ``MILOCO_*`` 及代理/CA 白名单键。跨平台 profile 应优先使用 ``MILOCO_*``。
    """
    merged: dict[str, str] = {}
    for path in reversed(_runtime_env_candidates()):
        merged.update(_read_env_file(path))
    return merged


def bootstrap_runtime_env() -> None:
    """在解析配置路径前加载已安装的 runtime 指针。

    ``MILOCO_HOME`` 未设置时无法通过 ``$MILOCO_HOME/.env`` 找到自身，因此
    安装器会写入稳定的用户级指针 ``~/.config/miloco/default.env``。
    ``MILOCO_RUNTIME_ENV`` 可用于服务管理器或多平台 profile 的显式覆盖。
    """
    if os.environ.get("MILOCO_HOME"):
        return

    values = read_runtime_env()
    home = values.get("MILOCO_HOME")
    if home:
        for key, value in values.items():
            os.environ.setdefault(key, value)
        os.environ["MILOCO_HOME"] = home


def miloco_home() -> Path:
    """加载 runtime 指针后返回 ``$MILOCO_HOME``。"""
    if env := os.environ.get("MILOCO_HOME"):
        return Path(env).expanduser()
    bootstrap_runtime_env()
    if env := os.environ.get("MILOCO_HOME"):
        return Path(env).expanduser()
    return Path.home() / ".openclaw" / "miloco"


def config_file() -> Path:
    """返回 ``$MILOCO_HOME/config.json``。"""
    return miloco_home() / "config.json"


# ─── schema 白名单（与 settings.schema.json 保持一致） ───────────────────────

# 点号路径 → (python 类型, 默认值, 中文 description)
_SCHEMA_PATHS: dict[str, tuple[type, Any, str]] = {
    "debug": (bool, False, "是否启用调试模式"),
    "timezone": (
        str,
        "",
        "部署时区（IANA 名，如 Asia/Shanghai / America/Los_Angeles）；空 = 跟随系统时区。"
        "影响感知推送与 omni 注入的时刻、\"今天/本周\"等业务概念、API 出口 ISO 偏移",
    ),
    "server.url": (str, "http://127.0.0.1:1810", "miloco 后端 HTTP Base URL"),
    "server.token": (str, "", "后端 Bearer Token（后端首次启动生成，CLI 勿覆盖）"),
    "server.tls_verify": (
        bool,
        False,
        "访问后端时是否校验 TLS 证书；当前 backend 永远 HTTP 故无作用，保留供未来反代场景",
    ),
    "server.python_bin": (str, "", "启动 miloco-backend 的 Python 解释器绝对路径"),
    "server.tls_certfile": (
        str,
        "",
        "【已废弃】backend 永远 HTTP，跨网加密走反代+真证书；写了不生效，仅启动 warning",
    ),
    "server.tls_keyfile": (str, "", "【已废弃】见 tls_certfile"),
    "agent.webhook_url": (
        str,
        "http://127.0.0.1:18789/miloco/webhook",
        "agent webhook 回调地址",
    ),
    "agent.auth_bearer": (
        str,
        "",
        "agent webhook 鉴权 Bearer 值",
    ),
    "agent.platform": (
        str,
        "",
        "Agent 平台名(hermes/openclaw)；空=webhook 模式,非空则加载 Adapter",
    ),
    "model.omni.model": (str, "mimo-v2.6-flash", "多模态模型标识"),
    "model.omni.base_url": (
        str,
        "https://api.xiaomimimo.com/v1",
        "多模态模型服务 Base URL",
    ),
    "model.omni.api_key": (str, "", "多模态模型 API Key"),
    "scheduler.enabled": (
        bool,
        True,
        "是否由 miloco 自动管理内置定时任务（感知摘要 / 家庭巡检 / Dreaming / 习惯洞察）；"
        "关闭后 agent 网关启动时会清除这些自动任务且不再重建",
    ),
    "perception.engine.input.video_short_edge": (
        int,
        512,
        "目标框高度；宽度=2×高度（512 → 1024×512），保持宽高比；变焦入口默认跟随，重启生效",
    ),
    "perception.engine.input.omni_fps": (
        int,
        1,
        "送给 omni 的视频帧率（应为 fps 的因数），重启生效",
    ),
    "perception.engine.input.media_resolution": (
        str,
        "",
        "仅 Gemini：每帧视觉 token 预算档位（\"\"/\"low\"=省，\"high\"=小目标更清但 4× token），下一周期生效",
    ),
    "perception.engine.input.omni_visual_input_mode": (
        str,
        "video",
        "Omni 视觉输入模式（video=视频，image=图片）",
    ),
    "perception.engine.input.camera_video_quality": (
        str,
        "high",
        "摄像头拉流画质（low/high）；high 取主码流以保留变焦细节，重启生效",
    ),
    "perception.engine.input.digital_zoom": (
        float,
        1.0,
        "感知数码变焦倍数（1.0=不裁切，1.0-16.0）；在感知入口裁切后缩到短边再进入管线，重启生效",
    ),
    "perception.engine.input.digital_zoom_x": (
        float,
        0.5,
        "变焦中心 X（0-1 归一化，0.5=画面中心），重启生效",
    ),
    "perception.engine.input.digital_zoom_y": (
        float,
        0.5,
        "变焦中心 Y（0-1 归一化，0.5=画面中心），重启生效",
    ),
    "perception.engine.input.digital_zoom_output_short_edge": (
        int,
        0,
        "裁切后送入感知管线的目标框高度（宽度=2×高度）；0=跟随 video_short_edge（512 → 1024×512，推荐），>0 独立指定，重启生效",
    ),
    "perception.engine.input.digital_zoom_rect": (
        str,
        "",
        "归一化框选 \"x,y,w,h\"（0-1，相对整帧）；非空时优先于 digital_zoom，支持任意宽高比，重启生效",
    ),
    "perception.engine.input.digital_zoom_rects": (
        dict,
        {},
        "按摄像头 DID 的独立框选 JSON（{\"<did>\": \"x,y,w,h\"}）；命中优先于全局值，空串=该机位不裁切，重启生效",
    ),
    # 本表这两个是 Smart Crop 的**全局**闸，相与后仍只是必要条件——还要该机位自己的
    # per-camera 闸也开（`miloco-cli scope camera crop-on/crop-off` 逐路配，默认开），
    # 三闸相与才裁切。默认值同下方注释的对齐约定（yaml 里都是 true）。
    # 写「重启生效」而非「热读」：闸位在**后端进程内**确实是每窗口热读的，但 get_settings() 有
    # 进程级 lru_cache，只有 admin PUT 那条路会跟着调 reset_settings() 清缓存。CLI 是另一个进程、
    # 只落盘，清不掉运行中后端的缓存 —— `--no-restart` 时改了等于没改（正是「以为已经关掉了、
    # 实际还在裁」那种失效态），不带 flag 时 config set 会顺手重启后端。同表 video_short_edge
    # 也是后端每帧热读却标「重启生效」，这张表的惯例是描述 CLI 侧可观测的生效方式。
    #
    # 另注：这两条把 `perception.engine.crop_enhance` 带进了 _dict_paths()。补进白名单之前唯一的
    # 关闸办法是手改 config.json，若当时写的是简写 `"crop_enhance": false`（后端宽容，`raw or {}`
    # 正好当关闸），CLI 从此会在任何 load_config() 上 raise 结构错误 —— 连 config set 自己也修不了，
    # 得先手改成 object。
    "perception.engine.crop_enhance.enabled": (
        bool,
        True,
        "Smart Crop 发版级开关（默认值在随包 settings.yaml）：关闭即整个智能裁切能力不可用"
        "（前端开关随之置灰），重启生效。注意这里写的是 config.json，本机从此固定读它，"
        "后续发版改 yaml 对本机不再生效",
    ),
    "perception.engine.crop_enhance.user_enabled": (
        bool,
        True,
        "Smart Crop 单机用户开关（同 UI「智能裁切增强」）；与发版级 enabled、以及各机位"
        "自己的逐机位闸（用 miloco-cli scope camera crop-on/crop-off 逐路配，默认开）"
        "三闸相与才裁切，重启生效（在 UI 拨这个开关走 admin API，则热更、下个感知窗口"
        "生效）。某一路到底裁没裁，看 scope camera list 的 crop_effective",
    ),
    "perception.engine.person_crop_inject.enabled": (
        bool,
        True,
        "单帧人像注入开关（默认值在随包 settings.yaml）：给每个待识别 track 附一张外观单帧、"
        "绑定 track_id，提升多人同框的身份召回；关闭即退化为只给 bbox 数字坐标。重启生效"
        "（后端虽每窗热读，但 get_settings 有进程级缓存、该 key 无 admin 入口去清它，"
        "故靠本命令默认的顺手重启生效；带 --no-restart 则改了等于没改）。本命令写的是 "
        "config.json，本机从此固定读它，后续发版改 yaml 对本机不再生效",
    ),
    "perception.collect.window_size": (
        int,
        4,
        "感知窗口时长（秒），重启生效",
    ),
    # 实验性功能开关（与 backend FeaturesSettings 对齐；住户在 web 显式开启，也可用本命令）
    "features.pet_recognition": (
        bool,
        False,
        "宠物识别（实验性）总开关：开启后启用宠物注册与基于外观描述的命名识别；"
        "默认关，关闭时前端隐藏入口、注册端点返 404、感知不注入宠物规则，已录数据保留",
    ),
    "features.pet_head_grounding": (
        bool,
        True,
        "宠物头像头部定位子开关（默认开）：开则注册时由 omni 输出头部坐标作头像裁剪框，"
        "关则用全身 crop。仅在 pet_recognition 开启时有意义；内部调优，一般无需改动",
    ),
    "features.pet_body_grounding": (
        bool,
        True,
        "宠物本体定位子开关（默认开）：仅作用于检测器框不到猫/狗的回退路径，开则裁本体作"
        "参考图（兼容非猫狗物种），关则回退路径不产参考图。仅在 pet_recognition 开启时有意义；内部调优，一般无需改动",
    ),
    "features.pet_reid_diverse": (
        bool,
        True,
        "宠物参考图多样性选择（默认开）：视频注册时用人体 ReID 特征距离贪心选最不相似的 ≤3 张"
        "多姿态；关或模型不可用时回退感知哈希 dHash。仅在 pet_recognition 开启时有意义；内部调优，一般无需改动",
    ),
    "perception.min_suggestion_urgency": (
        str,
        "low",
        "把 urgency 低于该阈值的 suggestion 从 dispatch→agent 通路丢弃；"
        "值域 low|medium|high；low=不过滤（默认，向后兼容）。"
        "result.suggestions 保留完整，仅 agent 派发受限；重启生效"
        "（在 UI 拨这个滑条走 admin API，则热更、下个感知周期生效）",
    ),
    "miot.central_hub_enabled": (
        bool,
        True,
        "本地中枢网关总开关；false = 完全禁用（不签证书/不 mDNS/不连网关），"
        "设备控制全部走云端。重启生效",
    ),
    "miot.central_hub_gateways": (
        list,
        [],
        "静态中枢网关地址，mDNS 发现不到时用（如容器/跨网段隔离，组播过不去）。"
        "逗号分隔，每项 'ip' 或 'ip:port'（端口缺省 8883），"
        "如 192.168.1.152 或 192.168.1.152:8883,192.168.1.153。"
        "留空则仅靠 mDNS 自动发现。重启生效。"
        "注意：逗号分隔只在 config set / config.json 通道成立；"
        "用环境变量覆盖时必须写 JSON 数组"
        "（MILOCO_MIOT__CENTRAL_HUB_GATEWAYS='[\"192.168.1.152\"]'），"
        "否则后端 pydantic-settings 解析失败、启动即报 SettingsError",
    ),
}

# ─── 基础读写 ────────────────────────────────────────────────────────────────


def atomic_write(path: Path, data: dict) -> None:
    """原子写：临时文件 + fsync + ``os.replace`` + 目录 fsync。

    fsync 数据页与目录项后再 rename，掉电也不会留下改了名却没落盘的空/半文件
    （与 backend ``home_profile/store.py::_atomic_write_text`` 同款持久化保证）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_raw() -> dict[str, Any]:
    path = config_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    _validate_structure(data)
    return data


def _dict_paths() -> set[str]:
    """schema 中任何点号路径的前缀都必须是 dict。"""
    out: set[str] = set()
    for path in _SCHEMA_PATHS:
        parts = path.split(".")
        for i in range(1, len(parts)):
            out.add(".".join(parts[:i]))
    return out


def _validate_structure(data: dict[str, Any]) -> None:
    """校验 raw config 顶层/中间层是否为 schema 预期的 dict 结构。

    当用户手动编辑 ``config.json`` 写出如 ``"server": "not-a-dict"`` 的非法值时，
    直接 raise ValueError 抛出清晰错误，避免后续调用方在 ``cfg["server"]["url"]``
    处收到指向调用栈而非根因的 ``TypeError``。
    """
    for path in _dict_paths():
        cur: Any = data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                break
            cur = cur[part]
        else:
            if not isinstance(cur, dict):
                raise ValueError(
                    f"config.json 结构错误: 期望 {path!r} 为对象(object), "
                    f"实际为 {type(cur).__name__}。请检查 {config_file()}"
                )


# ─── 嵌套操作 ────────────────────────────────────────────────────────────────


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _get_nested(data: dict[str, Any], path: str) -> Any:
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _UNSET
        cur = cur[part]
    return cur


def _set_nested(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = data
    for part in parts[:-1]:
        node = cur.get(part)
        if not isinstance(node, dict):
            node = {}
            cur[part] = node
        cur = node
    cur[parts[-1]] = value


_UNSET: Any = object()


def _defaults() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path, (_, default, _desc) in _SCHEMA_PATHS.items():
        _set_nested(out, path, default)
    return out


def _validate_gateway(path: str, item: str) -> str:
    """校验单个中枢网关项 ``ip`` / ``ip:port``，原样返回（端口缺省交给后端补 8883）。

    与 backend ``MiotProxy._parse_gateways``（``backend/miloco/src/miloco/miot/client.py``）
    的解析口径对齐：``partition(":")`` 切 host/port、端口留空取 8883。两点差异：

    1. 那边对脏项**静默 skip + warning**，CLI 这里直接报错——写盘前拦住，免得用户
       以为配上了、实际被后端悄悄丢掉；
    2. IPv6 字面量这边显式拒绝：后端按单冒号切分会把它解析错再静默丢弃。

    端口范围（1-65535）两边都校验：后端在 ``_parse_gateways`` 里越界即 skip，与它对
    非整数端口的处理一致；CLI 这边报错。注意不要只改一边——手工编辑 config.json 绕过
    CLI 时，只有后端那道能拦住 ``:0`` / ``:99999``。

    这里的 8883 只出现在报错/说明文案里：CLI **不**替用户补默认端口，原样写盘、由后端
    的 ``MIPS_LOCAL_PORT_DEFAULT`` 决定，所以不存在两份会漂移的默认值。miloco-cli 是
    独立包、不依赖 miot SDK（见 ``cli/pyproject.toml``），也无法引用那个常量。
    """
    if item.count(":") > 1:
        raise ValueError(
            f"{path} 不支持 IPv6 字面量（{item!r}）：后端按 'host:port' 单冒号切分，"
            f"IPv6 会被解析错并静默丢弃。请用 IPv4 或主机名。"
        )
    host, _, port = item.partition(":")
    host = host.strip()
    if not host:
        raise ValueError(f"{path} 的条目 {item!r} 缺少主机名/IP")
    port = port.strip()
    if port:
        try:
            port_num = int(port)
        except ValueError as exc:
            raise ValueError(
                f"{path} 的条目 {item!r} 端口不是整数（端口留空则默认 8883）"
            ) from exc
        if not (1 <= port_num <= 65535):
            raise ValueError(f"{path} 的条目 {item!r} 端口越界（需 1-65535）")
    return item


def _validate_zoom_rect_text(raw: str) -> str:
    """校验归一化 ``"x,y,w,h"``；空串表示不裁切，原样返回。"""
    text = raw.strip()
    if not text:
        return ""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError(
            f"需要 \"x,y,w,h\" 四个逗号分隔值，收到 {raw!r}"
        )
    try:
        rx, ry, rw, rh = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"含非数字，收到 {raw!r}") from exc
    if not (
        0.0 <= rx <= 1.0
        and 0.0 <= ry <= 1.0
        and 0.0 < rw <= 1.0
        and 0.0 < rh <= 1.0
        and rx + rw <= 1.0001
        and ry + rh <= 1.0001
    ):
        raise ValueError(
            f"需满足 0<=x,y<=1、0<w,h<=1 且 x+w<=1、y+h<=1，收到 {raw!r}"
        )
    return text


def _coerce(path: str, raw: str) -> Any:
    """根据 schema 类型把字符串 CLI 输入转成目标类型。"""
    if path not in _SCHEMA_PATHS:
        raise ValueError(
            f"unknown config path: {path} (known: {', '.join(sorted(_SCHEMA_PATHS))})"
        )
    pytype = _SCHEMA_PATHS[path][0]
    if pytype is bool:
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{path} 需要 bool 值，收到 {raw!r}")
    if pytype is int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{path} 需要整数，收到 {raw!r}") from exc
        if path == (
            "perception.engine.input.digital_zoom_output_short_edge"
        ) and value != 0 and not (64 <= value <= 4096):
            raise ValueError(
                f"{path} 需为 0（跟随 video_short_edge）或在 64-4096 之间，收到 {raw!r}"
            )
        return value
    if pytype is float:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"{path} 需要浮点数，收到 {raw!r}") from exc
        if path == "perception.engine.input.digital_zoom" and not (
            1.0 <= value <= 16.0
        ):
            raise ValueError(f"{path} 需在 1.0-16.0 之间，收到 {raw!r}")
        if path in (
            "perception.engine.input.digital_zoom_x",
            "perception.engine.input.digital_zoom_y",
        ) and not (0.0 <= value <= 1.0):
            raise ValueError(f"{path} 需在 0.0-1.0 之间，收到 {raw!r}")
        return value
    if pytype is list:
        # CLI 只能递字符串，故约定逗号分隔；同时容忍 JSON 数组，方便脚本直接透传。
        # 留空 = 清空该项（回到"仅靠自动发现"语义），不是写入 [""]。
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path} 的 JSON 数组解析失败：{raw!r}") from exc
            if not isinstance(parsed, list):
                raise ValueError(f"{path} 需要数组，收到 {raw!r}")
            items = [str(x).strip() for x in parsed]
        else:
            items = [x.strip() for x in text.split(",")]
        items = [x for x in items if x]
        if path == "miot.central_hub_gateways":
            items = [_validate_gateway(path, x) for x in items]
        return items
    if pytype is dict:
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} 的 JSON 对象解析失败：{raw!r}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{path} 需要 JSON 对象，收到 {raw!r}")
        out: dict[str, str] = {}
        for did, rect in parsed.items():
            key = str(did).strip()
            if not key:
                raise ValueError(f"{path} 的摄像头 DID 不能为空")
            try:
                out[key] = _validate_zoom_rect_text(str(rect))
            except ValueError as exc:
                raise ValueError(f"{path}[{key!r}] {exc}") from exc
        return out
    # timezone 额外做 IANA 名校验（与 backend settings 的 field_validator 对齐），
    # 拦住 "Beijing" / "+08:00" 这类会让 backend 启动期 ValidationError 的脏值。
    if path == "timezone" and raw:
        from zoneinfo import available_timezones

        if raw not in available_timezones():
            raise ValueError(
                f"timezone 需要合法 IANA 时区名（如 Asia/Shanghai、America/Los_Angeles），"
                f"收到 {raw!r}"
            )
    # media_resolution 仅 Gemini 有效档位 low/high（留空=默认 low）；拦住 medium/拼写错静默降级。
    if path == "perception.engine.input.media_resolution" and raw:
        norm = raw.strip().lower()
        if norm not in ("low", "high"):
            raise ValueError(
                f"{path} 仅支持 low / high（留空=默认 low），收到 {raw!r}。"
                f"注：Gemini media_resolution 有效档位只有 low/high，medium 等同 low。"
            )
        return norm
    if path == "perception.engine.input.omni_visual_input_mode":
        norm = raw.strip().lower()
        if norm not in ("video", "image"):
            raise ValueError(
                f"{path} 仅支持 video / image，收到 {raw!r}"
            )
        return norm
    if path == "perception.engine.input.camera_video_quality":
        norm = raw.strip().lower()
        if norm not in ("low", "high"):
            raise ValueError(
                f"{path} 仅支持 low / high，收到 {raw!r}"
            )
        return norm
    if path == "perception.engine.input.digital_zoom_rect":
        try:
            return _validate_zoom_rect_text(raw)
        except ValueError as exc:
            raise ValueError(f"{path} {exc}") from exc
    # min_suggestion_urgency 与 backend PerceptionSettings 的 Literal 对齐——CLI 先兜住,
    # 让脏值在写盘前就报错,不必等 backend 启动 ValidationError。
    if path == "perception.min_suggestion_urgency":
        norm = raw.strip().lower()
        if norm not in ("low", "medium", "high"):
            raise ValueError(
                f"{path} 仅支持 low / medium / high，收到 {raw!r}"
            )
        return norm
    return raw  # str


# ─── 环境变量覆盖 ────────────────────────────────────────────────────────────

_ENV_PREFIX = "MILOCO_"
_ENV_NESTED_DELIM = "__"


def _apply_env_overrides(config: dict[str, Any]) -> dict[str, Any]:
    """将 ``MILOCO_SERVER__URL`` 形式的环境变量覆盖进嵌套 dict。"""
    out = deepcopy(config)
    for key, raw_value in os.environ.items():
        if not key.startswith(_ENV_PREFIX):
            continue
        if key in ("MILOCO_HOME",):
            continue  # 控制路径，不是配置
        suffix = key[len(_ENV_PREFIX) :].lower()
        parts = suffix.split(_ENV_NESTED_DELIM)
        path = ".".join(parts)
        if path not in _SCHEMA_PATHS:
            continue  # 忽略未知环境变量
        try:
            value = _coerce(path, raw_value)
        except ValueError:
            continue
        _set_nested(out, path, value)
    return out


# ─── 对外 API ────────────────────────────────────────────────────────────────


def load_config() -> dict[str, Any]:
    """返回合并后的嵌套配置（默认 + config.json + env）。

    只返回嵌套结构 ``{debug, server.*, model.omni.*}``；所有调用方应通过
    ``cfg["server"]["url"]`` / ``get_value("server.url")`` 之类的嵌套路径访问。
    """
    raw_file = _read_raw()
    merged = _deep_merge(_defaults(), raw_file)
    merged = _apply_env_overrides(merged)
    return merged


def show_config() -> dict[str, Any]:
    """返回合并后的配置（用于 ``miloco-cli config show``）。"""
    merged = load_config()
    return merged


def get_value(path: str) -> Any:
    """按点号路径取值；不存在时抛 KeyError。"""
    merged = load_config()
    value = _get_nested(merged, path)
    if value is _UNSET:
        raise KeyError(path)
    return value


def set_value(path: str, raw_value: str) -> Any:
    """校验 + 原子写入 ``$MILOCO_HOME/config.json``；返回写入后的值。"""
    return set_values([(path, raw_value)])[path]


def set_values(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """批量校验并原子写入多个 (path, raw_value)；返回 ``{path: persisted_value}``。

    并发说明：当前业务场景不存在并发写入（install/CLI/plugin 启动均为串行），暂不加锁。
    """
    if not pairs:
        return {}
    resolved: dict[str, Any] = {}
    for path, raw in pairs:
        if path not in _SCHEMA_PATHS:
            raise ValueError(
                f"unknown config path: {path} "
                f"(known: {', '.join(sorted(_SCHEMA_PATHS))})"
            )
        resolved[path] = _coerce(path, raw)
    raw_file = _read_raw()
    for path, value in resolved.items():
        _set_nested(raw_file, path, value)
    atomic_write(config_file(), raw_file)
    return resolved


def known_paths() -> list[str]:
    """返回全部合法配置点号路径（供 ``config set --help`` 等展示）。"""
    return sorted(_SCHEMA_PATHS)


def describe(path: str) -> str:
    """返回字段的中文 description；未知路径抛 KeyError。"""
    if path not in _SCHEMA_PATHS:
        raise KeyError(path)
    return _SCHEMA_PATHS[path][2]
