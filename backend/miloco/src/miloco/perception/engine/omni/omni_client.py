"""Omni Layer — MiMo API Client."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

import httpx

from miloco.database.token_usage_repo import fire_record
from miloco.perception.engine.config import OmniConfig
from miloco.perception.engine.omni.circuit_breaker import (
    CircuitOpenError,
    get_omni_circuit_breaker,
)
from miloco.perception.engine.omni.error_classifier import (
    ClassifiedError,
    ErrorCategory,
    classify_exception,
    classify_response,
)
from miloco.perception.engine.omni.provider import (
    OmniProviderAdapter,
    build_request_headers,
    get_adapter,
)
from miloco.perception.engine.omni.telemetry import (
    OmniCallTelemetry,
    publish_omni_telemetry,
)
from miloco.perception.snapshot_context import push_omni_trace


def _trace_inference_params(
    body: dict[str, Any], config: OmniConfig
) -> dict[str, Any]:
    """trace 留痕的推理参数——以 adapter 改写后的 body 为准。

    留痕契约是「键名与 wire payload 对齐，供复现时可直接铺进请求体还原完整 API call」
    (见 snapshot_context.push_omni_trace)。MiniMax 的 adapter 会把 max_tokens 抬到 4096
    下限，记录配置值(默认 512)会让 trace 与实际请求不一致。Gemini 的 body 无
    max_tokens 键(走 generationConfig.maxOutputTokens)，默认值保证它照旧记配置值。

    三个 omni 出口(非流式 / 流式 / fused)共用这一份，避免各留一份副本后改一处漏两处。
    """
    return {
        "temperature": config.temperature,
        "top_p": config.top_p,
        "max_tokens": body.get("max_tokens", config.max_completion_tokens),
    }

logger = logging.getLogger(__name__)

_ENV_KEY = "MILOCO_MODEL__OMNI__API_KEY"

# 指纹变化触发的 fire-and-forget reset task 强引用集合;asyncio 只对 task 持弱引用,
# 不持强引用短协程可能被 GC 提前回收。done_callback 里自动 discard。
_RESET_TASKS: set[asyncio.Task] = set()


class OmniError(Exception):
    """omni API 调用失败的统一异常包装。

    包装 httpx/httpcore 网络错误、4xx/5xx 状态码、JSON 解析失败等 omni 阶段错误。
    上游（processor）用它跟 gate/identity/convert 等其他 pipeline 阶段失败区分开，
    把这类错误算进 omni_error_count。

    ``partial_timing`` 由 pipeline 在 raise 前填入，含 gate/identity/omni 各阶段
    已知的耗时;client.py 把它写进失败 placeholder result 的 timing,让失败 cycle
    在 trace 表里也能反映真实墙钟分布。
    """

    def __init__(
        self,
        message: str,
        *,
        original: Exception | None = None,
        partial_timing: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.original = original
        self.partial_timing = partial_timing

    @property
    def code(self) -> str:
        """原始异常类名（ReadTimeout / ConnectError 等），作为 error_code 上报。

        HTTPStatusError 附带 status_code，形如 ``HTTPStatusError:429``，让上层
        区分限流（429）/服务端错误（5xx）/其他非 200。这是 dashboard 错误分类的基础。
        """
        if self.original is None:
            return self.__class__.__name__
        name = self.original.__class__.__name__
        if isinstance(self.original, httpx.HTTPStatusError):
            try:
                return f"{name}:{self.original.response.status_code}"
            except Exception:
                return name
        return name


@dataclass(frozen=True)
class OmniCallMeta:
    """omni 单次调用的元数据(latency / retry / token / error)。"""

    latency_ms: float
    retry_count: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    audio_tokens: int | None = None
    video_tokens: int | None = None
    error_code: str | None = None

    @classmethod
    def from_raw(
        cls,
        raw_response: dict[str, Any],
        latency_ms: float,
        retry_count: int = 0,
        error_code: str | None = None,
    ) -> "OmniCallMeta":
        usage = raw_response.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        return cls(
            latency_ms=latency_ms,
            retry_count=retry_count,
            input_tokens=int(usage["prompt_tokens"])
            if usage.get("prompt_tokens") is not None
            else None,
            output_tokens=int(usage["completion_tokens"])
            if usage.get("completion_tokens") is not None
            else None,
            cached_tokens=int(details["cached_tokens"])
            if details.get("cached_tokens") is not None
            else None,
            audio_tokens=int(details["audio_tokens"])
            if details.get("audio_tokens") is not None
            else None,
            video_tokens=int(details["video_tokens"])
            if details.get("video_tokens") is not None
            else None,
            error_code=error_code,
        )


def resolve_omni_api_key(api_key_from_config: str = "") -> str:
    """Resolve omni API key: use explicit value if provided, else fall back to env."""
    return api_key_from_config or os.environ.get(_ENV_KEY, "")


def resolve_api_key(config: OmniConfig) -> str:
    """Resolve API key from config or environment variable."""
    return resolve_omni_api_key(config.api_key)


def resolve_live_omni_config(base: OmniConfig) -> OmniConfig:
    """Refresh the user-configurable omni fields (model / base_url / api_key) from
    the current settings, keeping the engine snapshot's other fields
    (max_completion_tokens / temperature / top_p / timeout / stream).

    感知引擎启动时把 OmniConfig 当快照持有,故 web 改配置默认要重启才生效。
    在每次 omni 调用前用本函数取一次当前 settings(``update_shared_config`` 写完已
    ``reset_settings()`` 清缓存),即可让新模型在**下一个推理周期**自动生效,无需重启
    进程、不重建引擎。api_key 为空时退回快照值,最终调用点 ``resolve_api_key`` 仍会兜底环境变量。

    副作用:(model, base_url, api_key, 视觉输入模式) 指纹变化时清熔断状态到 CLOSED。覆盖所有配置源
    (web PUT/activate / CLI set / env / 直接改 config.json)——只要 settings 变了就自动重置。
    """
    from dataclasses import replace

    from miloco.config import get_settings

    o = get_settings().model.omni
    # 地址在这里去尾斜杠,而不是只在保存档案那个入口做:写入口有四条(上面列的那些),
    # 只有 web PUT 那条归一化过,而这一处是所有来路的必经收口、也是唯一决定「这次调用
    # 记到哪个身份名下」的地方。base_url 自 schema v3 起是模型身份的一半,同一个 endpoint
    # 多一个尾斜杠就是两个身份:用量明细裂成两行、合计对半分,「只清这一项」按精确相等
    # 匹配只清得掉其中一行,而两者在日表里是两条独立主键行、滚存删掉源行后再也合不回来。
    # 整个过程没有任何报错信号——凭证层与探活判「URL 变没变」比的都是去尾斜杠后的值,
    # 旧 key 照常沿用、一次调用都不会失败。堵在这里对已经带着斜杠躺在配置里的存量值同样
    # 生效,并顺带修掉 endpoint() 拼出 `//chat/completions` 的问题。
    base_url = (o.base_url or "").strip().rstrip("/")
    resolved = replace(
        base,
        model=o.model,
        base_url=base_url,
        api_key=o.api_key or base.api_key,
    )
    _maybe_reset_breaker_on_config_change(resolved)
    return resolved


def _current_visual_input_mode() -> str:
    """读当前生效的视觉输入模式,读不到按 ``"video"`` 兜底。

    与 ``pipeline._resolve_visual_input_mode`` 读同一配置项、语义一致(那边每个感知周期
    读一次);不复用它是因为 pipeline 在 omni_client 上层,反过来 import 会成环。settings
    读不到(未初始化 / 测试替身只带 model)时返回 "video",与不把这一维计入指纹等价。
    取值不合法时原样返回:指纹只关心"变没变",归一化由 pipeline 负责。
    """
    try:
        from miloco.config import get_settings

        value = (
            get_settings()
            .perception.engine.get("input", {})
            .get("omni_visual_input_mode", "video")
        )
    except Exception:  # noqa: BLE001
        return "video"
    return value if isinstance(value, str) else "video"


def _maybe_reset_breaker_on_config_change(resolved: OmniConfig) -> None:
    """检测 (model, base_url, api_key, 视觉输入模式) 指纹变化,变了就清熔断。跨调用状态
    保存在函数属性 ``._last_fingerprint`` 上——比 module-level global 更内聚。

    视觉输入模式为什么算一维: 它决定这套管线送出去的是 video_url 还是 image_url[],
    两种表达的失败模式互不相关(例如 provider 对图片序列回 400)。而熔断是**两种模式共享
    同一个计数器**的: 视频模式连挂到阈值后切到图片模式, 新模式会被上一模式的失败计数
    直接挡在门外, 表现出来是"切了模式还是不通"。清一次计数让新模式从 CLOSED 重新起步,
    这正是拿这个开关做 A/B 对照时需要的语义。
    """
    fingerprint = (
        resolved.model,
        resolved.base_url,
        resolve_omni_api_key(resolved.api_key),
        _current_visual_input_mode(),
    )
    prev = getattr(_maybe_reset_breaker_on_config_change, "_last_fingerprint", None)
    if prev is not None and prev != fingerprint:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(get_omni_circuit_breaker().reset_on_config_change())
            _RESET_TASKS.add(task)
            task.add_done_callback(_RESET_TASKS.discard)
    _maybe_reset_breaker_on_config_change._last_fingerprint = fingerprint  # type: ignore[attr-defined]


async def call_omni(
    payload: dict, config: OmniConfig, type: str = "realtime"
) -> dict[str, Any]:
    """Call the omni model via MiMo API platform.

    `type` is either ``"realtime"`` (perception-loop driven, default) or
    ``"on_demand"`` (user-initiated query).
    """
    api_key = resolve_api_key(config)
    if not api_key:
        raise ValueError(
            f"{_ENV_KEY} is not set. Provide it via config or environment variable."
        )

    adapter = get_adapter(config.model)
    messages = _build_messages(payload, adapter)

    body = adapter.build_request_body(
        messages,
        model=config.model,
        max_tokens=config.max_completion_tokens,
        temperature=config.temperature,
        top_p=config.top_p,
        stream=False,
    )

    forced_stream = body.get("stream", False)
    url = adapter.endpoint(config.base_url, config.model, stream=forced_stream)

    cb = get_omni_circuit_breaker()
    t0 = time.monotonic()
    telemetry = OmniCallTelemetry(streaming=bool(forced_stream), started_at=t0)
    raw: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    short_circuited = False
    headers = build_request_headers(adapter, config.base_url, api_key)
    try:
        await cb.before_call()  # 熔断 OPEN → 直接抛 CircuitOpenError
        async with httpx.AsyncClient(timeout=config.timeout) as client:
            if not forced_stream:
                resp = await client.post(url, headers=headers, json=body)
                telemetry.record_response(resp)
                classified = classify_response(resp)
                if classified is not None:
                    await cb.record_failure(classified)
                    logger.error(
                        "Omni API error %d: %s", resp.status_code, resp.text[:500]
                    )
                    resp.raise_for_status()
                raw = adapter.parse_response(resp.json())
            else:
                # forced-stream (Qwen 等 adapter 强制 stream=True) 走 _collect_stream_response,
                # 该函数内部对非 200 直接 raise_for_status → HTTPStatusError。下方 except
                # 守卫 `not isinstance(e, HTTPStatusError)` 会跳过 record_failure(防非流路径
                # 双重计数),导致 forced-stream 路径的 4xx/5xx 熔断器完全看不到。此处显式
                # 补一次 classify + record_failure 后再抛,与非流路径行为对齐。
                try:
                    raw = await _collect_stream_response(
                        client, url, headers, body, adapter, telemetry=telemetry
                    )
                except httpx.HTTPStatusError as e:
                    classified = classify_response(e.response)
                    if classified is not None:
                        await cb.record_failure(classified)
                        logger.error(
                            "Omni API error %d (stream): %s",
                            e.response.status_code,
                            e.response.text[:500],
                        )
                    raise
            if not isinstance(raw, dict):
                # 用 __class__.__name__ 而非 type(...) 避免遮盖问题(参数名 type)
                raw_cls = raw.__class__.__name__
                await cb.record_failure(
                    ClassifiedError(
                        "bad_response",
                        f"non-dict body ({raw_cls})",
                        ErrorCategory.RECOVERABLE,
                    )
                )
                raise OmniError(f"omni response is not a dict (got {raw_cls})")
            await cb.record_success()
            fire_record(config.model, config.base_url, raw.get("usage") or {}, type)
        return raw
    except CircuitOpenError as ce:
        short_circuited = True
        error = {"code": ce.code, "msg": ce.message[:512]}
        raise OmniError(f"call_omni short-circuited: {ce.message}", original=ce) from ce
    except OmniError:
        raise
    except Exception as e:
        # HTTP 响应异常已在 record_failure 里记过;这里补记 exception 类。
        if not isinstance(e, httpx.HTTPStatusError):
            await cb.record_failure(classify_exception(e))
        error = {"code": e.__class__.__name__, "msg": str(e)[:512]}
        raise OmniError(
            f"call_omni failed: {e.__class__.__name__}: {e}", original=e
        ) from e
    finally:
        # 熔断短路 latency=0(不占实际墙钟),便于 dashboard 区分"实际尝试失败"和"熔断跳过"
        latency_ms = 0.0 if short_circuited else (time.monotonic() - t0) * 1000
        telemetry_data = telemetry.to_dict(duration_ms=latency_ms)
        push_omni_trace(
            request_messages=messages,
            response_raw=raw,
            latency_ms=latency_ms,
            error=error,
            model=config.model,
            telemetry=telemetry_data,
            inference_params=_trace_inference_params(body, config),
        )
        publish_omni_telemetry(model=config.model, telemetry=telemetry_data)


async def _iter_sse_chunks(resp) -> AsyncGenerator[dict, None]:
    """从 SSE 响应逐行解析 JSON chunks，跳过空行、非 data 行和畸形 JSON。"""
    async for line in resp.aiter_lines():
        line = line.strip()
        if not line or not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            break
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


async def _collect_stream_response(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    adapter: OmniProviderAdapter,
    telemetry: OmniCallTelemetry | None = None,
) -> dict[str, Any]:
    """读取 SSE 流并拼接为等效的非流式响应 dict（OpenAI 形态）。

    用于 adapter 强制 stream=True（如 Qwen）或原生流式（如 Gemini）但调用方期望同步返回的
    场景。``url`` 由调用方经 ``adapter.endpoint(..., stream=True)`` 预算好，chunk 反解析走
    ``adapter.parse_stream_chunk``。
    """
    content_parts: list[str] = []
    usage: dict[str, Any] = {}
    async with client.stream(
        "POST", url, headers=headers, json=body,
    ) as resp:
        if telemetry is not None:
            telemetry.record_response(resp)
        if resp.status_code != 200:
            await resp.aread()
            logger.error("Omni stream error %d: %s", resp.status_code, resp.text[:500])
            if resp.status_code == 400:
                from miloco.perception.engine.omni.omni import (
                    _summarize_multimodal_payload,
                )
                logger.error(
                    "[omni] stream 400 payload 摘要 | %s",
                    _summarize_multimodal_payload(body.get("messages", [])),
                )
            resp.raise_for_status()
        async for chunk in _iter_sse_chunks(resp):
            delta, chunk_usage = adapter.parse_stream_chunk(chunk)
            if chunk_usage is not None:
                usage = chunk_usage
            if delta:
                if telemetry is not None:
                    telemetry.observe_content(delta)
                content_parts.append(delta)
    return {
        "choices": [{"message": {"content": "".join(content_parts)}}],
        "usage": usage,
    }


def _build_messages(payload: dict, adapter: OmniProviderAdapter) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": payload["system_prompt"]}]

    content: list[dict] = [{"type": "text", "text": payload["user_content"]}]

    visual_mode = payload.get("visual_input_mode", "video")
    image_frames = payload.get("image_frames") or []
    if visual_mode == "image":
        if not image_frames and not payload.get("audio_base64"):
            raise ValueError("image visual input requires image_frames")
        for frame in image_frames:
            # 生产侧恒为 _encode_image_frames 产出的 EncodedImageFrame。bytes 过不了 JSON,
            # 所以不存在"序列化回来变成 dict"这条路 —— 不留 dict 兜底, 免得测试拿裸 dict
            # 把真实那条分支绕过去。图块形态由 adapter 决定(与 video/audio 一致下沉)。
            content.append(adapter.build_image_block(frame.data))
    elif payload.get("video_base64"):
        media_info = payload.get("video_media_info", payload.get("media_info"))
        content.append(adapter.build_video_block(payload["video_base64"], media_info))

    # 视频容器已经携带音频时，不再重复追加独立 input_audio；只有音频-only
    # 或图片模式才需要把独立音频作为单独的多模态 block 传入。
    if payload.get("audio_base64") and (
        visual_mode == "image" or not payload.get("video_base64")
    ):
        audio_info = payload.get("audio_media_info", payload.get("media_info"))
        content.append(adapter.build_audio_block(payload["audio_base64"], audio_info))

    # Crop images (from tracker)
    for crop in payload.get("crops", []):
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{crop['media_type']};base64,{crop['data']}"
                },
            }
        )

    messages.append({"role": "user", "content": content})
    return messages


def extract_usage(raw_response: dict) -> dict[str, int]:
    """从 MiMo 响应里抽 usage 信息，归一化字段。

    MiMo 是 OpenAI 兼容协议：
      usage = {
        prompt_tokens, completion_tokens, total_tokens,
        prompt_tokens_details: {audio_tokens, cached_tokens, video_tokens},
        completion_tokens_details: {reasoning_tokens}
      }
    """
    usage = raw_response.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    return {
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
        "cached_tokens": int(details.get("cached_tokens") or 0),
        "audio_tokens": int(details.get("audio_tokens") or 0),
        "video_tokens": int(details.get("video_tokens") or 0),
    }


async def call_omni_stream(
    payload: dict,
    config: OmniConfig,
    usage_out: dict | None = None,
    type: str = "realtime",
) -> AsyncGenerator[str, None]:
    """Streaming call to omni model via MiMo API platform, yields content delta tokens.

    Args:
        usage_out: 可选 dict，调用方传入；流式过程中如果在 chunk 里抽到 usage 信息，
                   会以 {input_tokens, output_tokens, cached_tokens} 写回到这个 dict。
        type: 给 ``fire_record`` 的调用类型标签，默认 ``"realtime"``，跟 ``call_omni`` 对齐。
    """
    api_key = resolve_api_key(config)
    if not api_key:
        raise ValueError(
            f"{_ENV_KEY} is not set. Provide it via config or environment variable."
        )

    adapter = get_adapter(config.model)
    messages = _build_messages(payload, adapter)

    body = adapter.build_request_body(
        messages,
        model=config.model,
        max_tokens=config.max_completion_tokens,
        temperature=config.temperature,
        top_p=config.top_p,
        stream=True,
    )
    headers = build_request_headers(adapter, config.base_url, api_key)
    url = adapter.endpoint(config.base_url, config.model, stream=True)

    # 累积本次调用最后一次见到的 raw usage（OpenAI 字段），循环结束后统一上报一次，
    # 跟 call_omni / _call_omni_messages 的非 stream 路径完全对齐。
    raw_usage_seen: dict | None = None
    response_chunks: list[str] = []
    error: dict[str, Any] | None = None
    short_circuited = False
    cb = get_omni_circuit_breaker()
    t0 = time.monotonic()
    telemetry = OmniCallTelemetry(streaming=True, started_at=t0)
    try:
        await cb.before_call()
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout, connect=10.0)
        ) as client:
            async with client.stream(
                "POST",
                url,
                headers=headers,
                json=body,
            ) as resp:
                telemetry.record_response(resp)
                classified = classify_response(resp)
                if classified is not None:
                    await resp.aread()
                    await cb.record_failure(classified)
                    logger.error(
                        "Omni stream error %d: %s", resp.status_code, resp.text[:500]
                    )
                    resp.raise_for_status()
                async for chunk in _iter_sse_chunks(resp):
                    delta, chunk_usage = adapter.parse_stream_chunk(chunk)
                    if chunk_usage is not None:
                        raw_usage_seen = chunk_usage
                        if usage_out is not None:
                            usage_out.update(extract_usage({"usage": raw_usage_seen}))
                    if delta:
                        telemetry.observe_content(delta)
                        response_chunks.append(delta)
                        yield delta
        await cb.record_success()
    except CircuitOpenError as ce:
        short_circuited = True
        error = {"code": ce.code, "msg": ce.message[:512]}
        raise OmniError(
            f"call_omni_stream short-circuited: {ce.message}", original=ce
        ) from ce
    except OmniError:
        raise  # 不重复包装
    except Exception as e:
        if not isinstance(e, httpx.HTTPStatusError):
            await cb.record_failure(classify_exception(e))
        error = {"code": e.__class__.__name__, "msg": str(e)[:512]}
        raise OmniError(
            f"call_omni_stream failed: {e.__class__.__name__}: {e}", original=e
        ) from e
    finally:
        # generator close (正常 / 异常 / 消费方提前 break) 时统一上报一次
        if raw_usage_seen is not None:
            fire_record(config.model, config.base_url, raw_usage_seen, type)
        # stream 路径没有原生 raw response,只能用累积的 chunks + usage 拼一份伪 raw
        # 让 push_omni_trace 用同一 _pick_response_fields 路径抽 content/usage.
        # error 路径 raw_for_trace 仍传 (拼出 content="" usage={}),让 trace 行包含
        # error 字段而不是被丢弃.
        raw_for_trace: dict[str, Any] = {
            "choices": [{"message": {"content": "".join(response_chunks)}}],
            "usage": raw_usage_seen or {},
        }
        latency_ms = 0.0 if short_circuited else (time.monotonic() - t0) * 1000
        telemetry_data = telemetry.to_dict(duration_ms=latency_ms)
        push_omni_trace(
            request_messages=messages,
            response_raw=raw_for_trace,
            latency_ms=latency_ms,
            error=error,
            model=config.model,
            telemetry=telemetry_data,
            inference_params=_trace_inference_params(body, config),
        )
        publish_omni_telemetry(model=config.model, telemetry=telemetry_data)
