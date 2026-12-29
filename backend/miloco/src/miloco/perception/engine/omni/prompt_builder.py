"""Omni Layer — Prompt Builder.

构建视频 (mp4) + crop images + 文本 prompt 供 MiMo API 调用。

包含两种 prompt 形态：

1. **纯文本 user_content**（``build_prompt`` / ``build_batch_prompt`` /
   ``build_stream_prompt`` / ``build_batch_stream_prompt`` / ``build_query_prompt``）
   —— 通用感知主调用使用。

2. **多模态 user_content list**（``build_fused_payload``）—— 身份识别 fused 主调用
   使用：把成员 body/face composite 图 + 视频 + 待识别 track 列表一次性发给 omni，
   让模型同时输出 caption / speeches / suggestions / identity_assignments，
   省一次独立的识别调用。
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import av
import cv2
import numpy as np
from miot.tuning import ENCODE_THREADS
from numpy.typing import NDArray

from miloco.config import get_settings
from miloco.perception.engine.config import VisualInputMode
from miloco.perception.engine.identity.gallery_composite import (
    build_body_composite_png,
    build_face_composite_png,
    encode_jpeg_bytes,
    encode_png_bytes,
    hstack_to_height,
)
from miloco.perception.engine.identity.names import usable_person_name
from miloco.perception.engine.types import IdentityPacket, IdentityTarget, OmniContext

from .constants import (
    _COMMONSENSE,
    _COMMONSENSE_AUDIO,
    _EXAMPLE_CHAIN,
    _EXAMPLE_CHAIN_NO_NAME,
    _EXAMPLE_IDENTITY,
    _HISTORY_HEADER,
    _OUTPUT_MODE_FREE,
    _OUTPUT_MODE_JSON,
    _PERSON_PRESENCE,
    _PRINCIPLE,
    _PRINCIPLE_AUDIO,
    _PRINCIPLE_VIDEO_NO_AUDIO,
    _PRINCIPLE_VIDEO_NO_SPEECH,
    _ROLE,
    _ROLE_AUDIO,
    _USER_REF_BOUNDARY,
    _USER_REF_BOUNDARY_AUDIO,
)
from .field_registry import SceneDescriptor, render_field_spec, render_schema
from .home_profile_loader import get_home_profile_prefix, home_profile_has_pets
from .person_crop_inject import build_person_crop_content
from .pet_refs import build_pet_reference_content
from .provider import LocalMediaInfo, OmniProviderAdapter


def _has_pets_for_scene() -> bool:
    """宠物注入门：``pet_recognition`` 开启 **且** 花名册非空。

    先查 feature 再探花名册（短路：关闭时连磁盘都不碰）。判据是**花名册**而非档案渲染出的
    「## 宠物」段——后者会被 token 预算归档 / 删条目 / 直接 ``pet add`` 抹掉，造成花名册与
    参考图都在而识别静默停摆（见 home_profile_has_pets 的 docstring）。
    统一驱动 caption/suggestions/matched_rules 命名纪律、参考图、pet_identities 的注入。
    """
    return get_settings().features.pet_recognition and home_profile_has_pets()

RouteType = Literal["video", "audio"]

if TYPE_CHECKING:
    from collections.abc import Callable

    from miloco.perception.engine.identity.dispatcher import IdentityQueryItem
    from miloco.perception.engine.identity.library import GallerySamples

logger = logging.getLogger(__name__)



# =============================================================================
# Fused mode 配置
# =============================================================================


@dataclass
class FusedPromptConfig:
    """fused 模式 prompt 渲染参数。

    每人渲染 1 张 body composite + 1 张 face composite——人脸用于精准匹配，
    全身用于体型 / 衣着辅助。比"每人 N 张独立 image_url"省 token 且识别效果更好。
    """

    gallery_body_height: int = 256        # body composite 拼接后高度
    gallery_face_height: int = 256        # face composite 拼接后高度
    # 注入 omni 的 composite 已改 PNG 无损编码, 此字段不再参与编码, 现无任何读取点;
    # 保留仅为配置/反序列化向后兼容(老配置可能仍带此键)。改回 jpeg 才会重新生效。
    jpeg_quality: int = 100
    include_face_composite: bool = True   # 是否带 face composite
    distinguish_strangers: bool = True
    # gallery 渲染上限：超出此值时仅取前 N 人（按 dict 迭代顺序），并 warning 提示。
    # 视觉 token 口径：图走 ViT patch embedding、**不进文本 tokenizer**，28×28 像素 = 1 视觉
    # token。故一张 256 高的 composite 是几十 token 量级（同下方 max_pet_refs 的实测数字，
    # 320 高 ≈ 194 token/只），单人 body+face 合计仍在百量级。
    # 旧注释曾写「20-40KB jpeg ≈ 60-120KB base64 ≈ 15-30K tokens」，那是把 base64 字节数 ÷4
    # 当 token 的**文本** tokenization 算法，用在图上高估约两个数量级，据此订正。
    # ⚠️ 但**不要**据此放宽本上限：10 人这个值是否只因当年的错估而设，没有验证过；真正的约束
    # 可能在别处（渲染耗时、gallery 里人越多越容易撞脸误认）。要放宽得单独跑评测。
    max_gallery_persons: int = 10
    # 宠物参考图上限（P2 / C-D1）：最多注入几只宠物（每只带其已存的 ≤3 张多姿态参考图）。
    # 家庭多 1-3 只覆盖 99%，仿人 gallery 上限保护；仅 has_pets（video route）时注入。
    # token 已实测（mimo-v2.5，composite 高 320px）：每只 ≈ +194 prompt tokens（3 只上限 ≈ +582），
    # 相对 fused 视频主体（数 K+）为小增量；注入形态 = 最多 3 只 × 每只 1 张 composite（≤3 姿态横拼）。
    # 注意：默认模型已切 mimo-v2.6-flash，上述标定尚未在 v2.6-flash 复测；若新模型视觉 tokenization /
    # 分辨率档位与 v2.5 不同，这里的预算换算会失真（上限是静态值不会报错，只会更快逼近 omni 上下文预算）。
    # 待补：v2.6-flash 复测标定 + 端到端延迟 / 成本（需真视频跑完整 fused，随默认开启前的实机验收一起量）。
    max_pet_refs: int = 3


# =============================================================================
# Public API — signatures unchanged, callers need no modification
# =============================================================================


def build_prompt(
    identity_packet: IdentityPacket,
    context: OmniContext,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """Build the prompt payload for the omni model (single device).

    Args:
        label_lookup: person_id (UUID) → 姓名/标签 反查表，渲染 "已识别人物" 段时把
                      UUID 替换为人名。None 时直接渲染 person_id 字段值（与旧行为兼容）。

    Returns dict with keys: system_prompt, user_content, video_base64, media_info, crops.
    """
    return _build_payload(
        [identity_packet], context, stream=False, label_lookup=label_lookup,
        visual_input_mode=visual_input_mode,
    )


def build_batch_prompt(
    identity_packets: list[IdentityPacket],
    context: OmniContext,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """Build the prompt payload for multi-device omni inference (same room)."""
    return _build_payload(
        identity_packets, context, stream=False, label_lookup=label_lookup,
        visual_input_mode=visual_input_mode,
    )


def build_stream_prompt(
    identity_packet: IdentityPacket,
    context: OmniContext,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """Build prompt payload for streaming omni call (single device, speeches first)."""
    return _build_payload(
        [identity_packet], context, stream=True, label_lookup=label_lookup,
        visual_input_mode=visual_input_mode,
    )


def build_batch_stream_prompt(
    identity_packets: list[IdentityPacket],
    context: OmniContext,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """Build prompt payload for streaming omni call (multi-device, speeches first)."""
    return _build_payload(
        identity_packets, context, stream=True, label_lookup=label_lookup,
        visual_input_mode=visual_input_mode,
    )


_QUERY_PERSON_GROUNDING = (
    "# 人物在场与称呼\n"
    + _PERSON_PRESENCE
    + "- 当前画面中谁在场、在做什么，只据本轮提供的视频判断；检测定位线索、上一窗场景参考、家庭档案和问题里的人名都不证明本轮有人。\n"
    "- 只有画面确认给出的 bbox 对应真人、且该条为已确认成员线索时，才可沿用对应姓名。"
    "bbox 标注该设备视频最后一帧的位置，坐标归一化到 [0, 1000]（左上 0,0；右下 1000,1000）。\n"
    "- 确认有人但无法对应姓名时用“某人 / 陌生人”；身份标签若只是 ID，不把 ID 当人名输出，"
    "不从家庭档案、历史描述或问题里给未确认身份的目标补姓名。\n"
    "- 背影、侧身、局部、遮挡或模糊的真人仍算有人；分不清是人还是物时说明“无法确认”，不得据此断言无人。\n"
    "- 本轮未提供有效视频的设备不能用于确认当前人员；只回答提供画面的范围，不把其他机位的检测结果当作可见事实。"
)


def build_query_prompt(
    identity_packets: list[IdentityPacket],
    query: str,
    last_caption: str | None = None,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """Build prompt for active user query — uses Identity results, free-text output."""
    parts = [
        _ROLE,
        _OUTPUT_MODE_FREE,
        _QUERY_PERSON_GROUNDING,
        _COMMONSENSE,
    ]
    # 家庭档案是用户手写的 .md, 与 build_system_prompt 同口径: 模板段才改写、用户手写段
    # 原样(整串包一层会把用户自己写的"视频"字也机械替换掉)。video 模式下改写是恒等变换
    # → 与改造前逐字节一致。
    system_parts = [_adapt_visual_prompt("\n\n".join(parts), visual_input_mode)]
    home_profile = get_home_profile_prefix()
    if home_profile:
        system_parts.append(home_profile)
    # query 不接 crop(v1 范围外);走 _effective_panorama_short_edge() 兜掉历史 config.json 里
    # 可能残留的 0(早期哨兵),否则 _encode_video_mp4 会算出 scale=0 崩掉按需查询。
    #
    # 先定「视觉来源设备」video_packet_index:上游 query 护栏据它决定哪个设备的检测结果
    # 可信、是否借用上一窗描述(见 _build_query_user_content)。video 路取实际编码到的设备;
    # image 路取图片序列来源 packet。无有效视觉时为 None —— user_content 据此不注入身份
    # 标签/历史描述, 以免旧画面替代当前判断。
    video_packet_index: int | None = None
    # 这些视觉块键在成功时才写入 base, 失败即 text-only 降级。
    visual_keys: dict[str, object] = {}
    extra_user_content = ""
    # payload 实际落地的视觉模式:image 路成功产出图片块才保持 "image"; 降级成 text-only
    # 时落回 "video", 并且 user_content 也按它生成(下方一并传入)。两个作用:
    #   1. _build_messages 对「image 模式 + 无 image_frames + 无 audio」主动 raise ValueError
    #      (既有保护), 降级 payload 若仍标 image 会在那里再次抛错、冒泡回 _reraise_first,
    #      使本函数的 text-only 降级形同虚设(整查询失败); 标回 video 走其优雅降级(不抛)。
    #   2. 纯文字降级下既无图也无视频, 若仍按 image 改写措辞, prompt 会出现「本轮未提供有效
    #      按时间排列的画面图片」这种既矛盾又啰嗦的话; 落回 video 后 _adapt_visual_prompt 恒等,
    #      文字即原始「本轮未提供有效视频」, 与 video 模式降级逐字一致、payload 内部自洽。
    payload_visual_mode: VisualInputMode = visual_input_mode
    if visual_input_mode == "image":
        # 与 video 分支对称:query 路径下视觉编不出来(空帧 / JPEG 编码失败 / 帧过短)
        # 不抛错, 而是打 warning + 降级成 text-only。否则单房间的编码失败会冒泡出
        # build_query_prompt → _run_room_query(无 except)→ _reraise_first, 把整个
        # (可能多房间)查询拖成 answer=""; video 模式对空帧返回 (None,None) 继续走
        # text-only, image 不该在同一条路上更脆。注: realtime/fused 路径不走此函数,
        # 其 image 模式仍按原「缺帧即整轮失败」语义(见 _build_payload / build_fused_payload),
        # 那里整轮只有一个房间、失败即跳过, 没有"连累别的房间"这回事。
        image_frames: list[EncodedImageFrame] = []
        prepared = None
        media_packet = None
        try:
            image_frames, prepared, media_packet = _encode_batch_images(
                identity_packets, short_edge=_effective_panorama_short_edge()
            )
        except ValueError as e:
            logger.warning(
                "event=query_image_encode_failed room=%s reason=%s, 本窗口未拼出图片块、走 text-only",
                (identity_packets[0].room_name if identity_packets else None) or "-",
                e,
            )
        if not image_frames or prepared is None or media_packet is None:
            # text-only 降级:payload 落回 video 模式(理由见 payload_visual_mode 定义处)。
            payload_visual_mode = "video"
            if image_frames or prepared is not None:
                # 半产出(理论上不该发生: _encode_batch_images 要么三者齐全要么全空)——
                # 记一笔便于复盘, 仍按 text-only 降级。
                logger.warning(
                    "event=query_image_partial room=%s, 图片块产出不完整、走 text-only",
                    (identity_packets[0].room_name if identity_packets else None) or "-",
                )
            else:
                logger.warning(
                    "event=fused_no_media_block route=query reason=empty_image room=%s, "
                    "本窗口未拼出图片块、走 text-only",
                    (identity_packets[0].room_name if identity_packets else None) or "-",
                )
        else:
            # 图片序列来源设备 = video_packet_index 的类比:只信任它的检测线索。
            try:
                video_packet_index = identity_packets.index(media_packet)
            except ValueError:
                video_packet_index = None
            visual_keys["image_frames"] = image_frames
            extra_user_content = "\n\n" + _image_sequence_note(prepared)
            if _packet_audio_included(media_packet):
                audio_b64 = _encode_audio_m4a(
                    media_packet.audio_clip,
                    media_packet.sample_rate,
                    artifact_target="image",
                )
                if audio_b64:
                    visual_keys["audio_base64"] = audio_b64
                    visual_keys["audio_media_info"] = _audio_only_media_info(
                        media_packet.sample_rate
                    )
    else:
        video_b64, media_info, video_packet_index = _encode_batch_video_with_source(
            identity_packets, short_edge=_effective_panorama_short_edge()
        )
        if not video_b64:
            video_packet_index = None
            # 无有效视频时，不注入检测身份标签或上一窗描述，以免它们替代当前画面。
            # 保留 warning，便于定位编码失败或绕过入口零帧过滤的调用。
            logger.warning(
                "event=fused_no_media_block route=query reason=empty_video room=%s, "
                "本窗口未拼出 video 块、走 text-only",
                (identity_packets[0].room_name if identity_packets else None) or "-",
            )
        visual_keys["video_base64"] = video_b64
        visual_keys["video_media_info"] = media_info
        visual_keys["media_info"] = media_info

    base: dict = {
        "system_prompt": "\n\n".join(system_parts),
        # 措辞改写由 _build_query_user_content 内部只对模板段做 —— 整串包一层会把
        # 用户原话与上一窗 caption 一起改掉, 见该函数的 docstring
        "user_content": _build_query_user_content(
            identity_packets, query, last_caption, label_lookup, payload_visual_mode,
            video_packet_index=video_packet_index,
        ) + extra_user_content,
        "visual_input_mode": payload_visual_mode,
        "crops": [],
    }
    base.update(visual_keys)
    return base


def build_fused_payload(
    packets: list[IdentityPacket],
    context: OmniContext,
    candidates: list["IdentityQueryItem"],
    gallery_snapshot: dict[str, "GallerySamples"],
    config: FusedPromptConfig | None = None,
    label_lookup: "dict[str, str] | None" = None,
    adapter: OmniProviderAdapter | None = None,
    matching_moot: bool = False,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    """构造 fused 主调用的 payload（身份识别和场景理解合并到同一次 omni 调用）。

    与 ``build_prompt`` 系列的核心差异：

    1. user content 是**多模态 list**（不再是纯 text）：gallery refs（每个 person
       文本+图）+ 主 video（mp4）+ 待识别 track 文本列表 + 输出 schema 描述。
    2. 输出 JSON 多一个字段 ``identity_assignments``：``[{"track_id":...,"name":...,
       "confidence":...,"reason":...}]``，由 ``response_parser._parse_identity_assignments``
       解析后回流给 ``FusedDispatcher.deliver_response``。

    Args:
        packets:           identity_packets（多设备时多个）
        context:           OmniContext（pending_speech / room_name 等）
        candidates:        本窗口待识别的 ``IdentityQueryItem`` 列表
                           （由 ``FusedDispatcher.take_pending`` 给出）
        gallery_snapshot:  当前候选 person → GallerySamples 的只读快照
        config:            FusedPromptConfig；None 走默认值
        label_lookup:      person_id → 姓名/标签 反查表（供 ``_build_device_header`` 渲染人名）；
                           None 时由本函数自动从 gallery_snapshot 构造
        matching_moot:     身份库为空（无注册成员）→ 成员匹配不可能。True 时 identities 字段
                           改精简版（只判 unknown/no_person）、gallery 段整段不渲染。no_person
                           判定链路不变（见 field_registry.IDENTITY_NO_MATCH）。

    Returns:
        dict，含字段：
          - ``messages``：直接构建好的 OpenAI 兼容 messages 列表（system + user）
          - ``candidate_track_ids``：本次 dispatch 候选 track id 列表（debug + 校验用）
    """
    cfg = config or FusedPromptConfig()
    if adapter is None:
        from miloco.config import get_settings

        from .provider import get_adapter as _get_adapter
        adapter = _get_adapter(get_settings().model.omni.model)
    if not packets:
        raise ValueError("build_fused_payload: packets 不能为空")

    if label_lookup is None:
        label_lookup = {
            pid: label
            for pid, s in gallery_snapshot.items()
            if (label := format_person_label(s.name, s.role)) is not None
        }

    # audio route：无视觉信息，候选作废。与 video 同款 message 隔离（待判断规则/只读历史
    # 各自独立 user 消息）；本轮事实只放"当前时间 + 音频"——audio 无视频，不渲染名册/gallery/
    # 待识别 track（名册的 bbox 是为"定位名册项对应的目标"，audio 场景无意义）。
    if _resolve_route(packets) == "audio":
        scene = SceneDescriptor(route="audio", has_identity=False, stream=False)
        system_prompt = build_system_prompt(scene, include_home_profile=False, camera_prompt=context.camera_prompt)
        ep = packets[0]
        audio_b64 = _encode_audio_only_mp4(ep.audio_clip, ep.sample_rate)
        if not (audio_b64 and len(audio_b64) >= _MIN_AUDIO_B64_LEN):
            from miloco.perception.flow_context import record_audio_encode_failure

            record_audio_encode_failure()
        user_content: list[dict] = []
        if context.current_time:
            user_content.append({"type": "text", "text": f"当前时间: {context.current_time}"})
        if context.room_name:
            user_content.append({"type": "text", "text": f"位置: {context.room_name}"})
        if audio_b64:
            user_content.append(adapter.build_audio_block(audio_b64, _audio_only_media_info(ep.sample_rate)))
        else:
            # 编不出音频: 采样不足一个 AAC 帧, 或编出来尺寸不达标 —— 两种都在
            # _encode_audio_m4a 出口统一收口(见 _MIN_AUDIO_B64_LEN)。audio route 的
            # user_content 里没有参考图,一个媒体块都没有时模型手里只剩时间和房间名。
            # 与 video route 同一个 event 名,一次 grep 覆盖两条路由; 尺寸不达标那档
            # 另有 event=audio_m4a_too_short 从编码层留痕(带 size)。
            logger.warning(
                "event=fused_no_media_block route=audio reason=empty_audio room=%s, "
                "本窗口未拼出 input_audio 块、走 text-only",
                context.room_name or "-",
            )
        return {
            "messages": _assemble_fused_messages(
                system_prompt=system_prompt,
                user_content=user_content,
                # audio-only 不做 matched_rules（见 field_registry）→ 不下发「# 待判断规则」段
                rule_conditions=None,
                readonly_history=_build_readonly_history(context),
            ),
            "candidate_track_ids": [],
        }

    # 自适应分辨率(Smart Crop)。prompt 里所有 bbox 都按**全景整帧**归一化到 [0,1000],
    # 裁切生效时一律经 bbox_remap 换算进 crop 坐标系;换算不出来时两侧处置不同:
    #   - 名册 bbox(已定身份的成员/陌生人)是**先验**:换算失败时只撤去位置,
    #     姓名保留作线索,能否用于描述仍须按人物总原则判断。
    #   - 候选 bbox(待识别 track)是模型把 track_id 对到画面里某个人的**唯一定位锚**:
    #     撤掉就没有锚点,多 track 场景下模型只能凭猜分配姓名 —— 错认代价比分辨率收益高
    #     一个量级,所以候选侧取 all-or-nothing:每个带 bbox 的候选都必须换算得出(非 None),
    #     任一失败整窗回退全景,绝不允许"部分候选无锚"的中间态。
    #     判据就是 remap 的非 None,即"框与区域有交集";框大部分落在区域外时 remap 会 clamp
    #     成贴边的小框、判定仍算通过。不额外设"锚点最小跨度"闸:那需要一个新阈值,而候选框与
    #     算区域用的检测框来源不同(见 remap_bbox_norm_to_crop 的 docstring),真实分布未测。
    # 校验挂在 _maybe_encode_adaptive 的 region_ok 回调上,在算出 region 之后、编码与
    # ref.jpg/crop_meta 落盘之前执行 —— 否则回退时盘上已留下 crop 产物、与模型实际所见不一致。
    #
    # 先试裁切、失败才编全景:免掉裁切命中时白编一遍全景的浪费;且回退时全景字节最后 push,
    # 与模型实际所见一致(避免 clip 存 crop、模型看全景的产物不一致,见 snapshot_context)。
    video_b64: str | None = None
    media_info: "LocalMediaInfo | None" = None
    image_frames: list[EncodedImageFrame] | None = None
    image_prepared: PreparedVisualFrames | None = None
    image_audio_b64: str | None = None
    ref_image_jpeg: bytes | None = None
    # 「crop 生效」与「bbox 会被换算进 crop 坐标系」必须同进同退:在此处一起构好回调,
    # 而不是把 region / frame_size 当两个独立可选参数往下传。漏传一个的后果是静默错配
    # (bbox 是全景坐标、视频却是 crop 画面,把姓名贴到 crop 中央那个人身上),且不会有测试变红。
    bbox_remap: "Callable[[tuple[int, int, int, int]], tuple[int, int, int, int] | None] | None" = None
    from .crop_enhance import remap_bbox_norm_to_crop

    def _candidate_bbox_ok(
        region: tuple[int, int, int, int], frame_size: tuple[int, int]
    ) -> bool:
        """候选侧 all-or-nothing 前置校验(见上方注释)。无候选时不设约束。"""
        if not candidates:
            return True
        # 否决用的 event 名**不是** adaptive_crop_fallback:回退本身由 _maybe_encode_adaptive
        # 统一打一条(reason=region_rejected),这里再打同名的就会让灰度期按单一 event 统计的
        # 回退率翻倍、原因直方图两边各计一份。这里只补"是谁否决的"这层细节。
        if len(packets) > 1:
            # region 只属于 _maybe_encode_adaptive 选中的「首个有帧设备」,套到设备 2..N 的
            # 候选上是跨设备错坐标。名册侧可以撤掉 bbox 退化为纯名(_build_device_header 的
            # _drop_bbox),候选侧撤了就没有锚点 → 整窗回退全景。fused 当前恒单 packet,
            # 这里是防御。
            logger.warning(
                "event=candidate_bbox_veto reason=multi_packet n_packets=%d", len(packets)
            )
            return False
        # bbox 为 None 的候选不参与判定:它在全景路径下本就没有锚点(归一化失败等边缘情形),
        # 裁切不会让它更差。
        # coasting(本帧无检测命中)的 track 走不到这里:上游那道闸(identity/engine.py 的
        # detected_this_frame)已把它拦在 omni 候选之外,名册侧也不会为它填 bbox_norm ——
        # 故此处无需再防"残留框当锚喂给模型"这类情形。该闸曾因字段在跟踪层与识别层的接缝
        # 上被丢掉而恒真、实际不生效,自 #494 修复后在出厂 deep_sort 配置下真实生效;若把
        # tracking_service_mode 回退成 "real"(SortTracker),残留 track 在 tracker 侧就已被
        # pre-filter,结论不变。本文件其余处假定「coasting 不进候选 / 无 bbox」的注释因此
        # 都成立。
        # 逐个判而不是 all(...):否决时要能看出是哪个 track、框跑到哪去了 —— 这是灰度期
        # 判断"要不要放宽区域"的唯一数据(只打第一个失败的,足够定位)。
        for c in candidates:
            if c.bbox_xyxy_norm is None:
                continue
            if remap_bbox_norm_to_crop(c.bbox_xyxy_norm, region, frame_size) is None:
                logger.info(
                    "event=candidate_bbox_veto reason=unmappable track_id=%s bbox=%s "
                    "region=%s frame=%s",
                    c.track_id, c.bbox_xyxy_norm, region, frame_size,
                )
                return False
        return True

    if visual_input_mode == "image":
        adaptive = _maybe_encode_adaptive(
            packets,
            region_ok=_candidate_bbox_ok,
            per_camera_enabled=context.per_camera_crop_enabled,
            encode_video=False,
        )
        if adaptive is not None:
            media_packet = next((p for p in packets if p.all_frames), None)
            if media_packet is None:
                raise ValueError("adaptive image input requires a visual packet")
            image_prepared = adaptive.prepared_frames
            # 图片编码是最终表达层；编码失败直接失败，不回退到全景或减少帧数。
            image_frames = _encode_image_frames(image_prepared)
            ref_image_jpeg = adaptive.ref_image_jpeg
            _region, _frame_size = adaptive.region, adaptive.frame_size

            def bbox_remap(b: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
                return remap_bbox_norm_to_crop(b, _region, _frame_size)

            from miloco.perception.snapshot_context import (
                push_crop_meta,
                push_ref_frame,
            )

            push_ref_frame(ref_image_jpeg)
            push_crop_meta(
                region=adaptive.region,
                frame_size=adaptive.frame_size,
                short_edge=adaptive.crop_short_edge,
            )
        else:
            image_frames, image_prepared, media_packet = _encode_batch_images(
                packets, short_edge=_effective_panorama_short_edge()
            )
        if not image_frames or image_prepared is None or media_packet is None:
            raise ValueError("image fused input requires at least one valid visual frame")
        if _packet_audio_included(media_packet):
            image_audio_b64 = _encode_audio_m4a(
                media_packet.audio_clip,
                media_packet.sample_rate,
                artifact_target="image",
            )
    else:
        adaptive = _maybe_encode_adaptive(
            packets,
            region_ok=_candidate_bbox_ok,
            per_camera_enabled=context.per_camera_crop_enabled,
        )
        if adaptive is not None:
            video_b64, media_info = adaptive.video_b64, adaptive.media_info
            ref_image_jpeg = adaptive.ref_image_jpeg
            _region, _frame_size = adaptive.region, adaptive.frame_size

            def bbox_remap(b: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
                return remap_bbox_norm_to_crop(b, _region, _frame_size)
        if video_b64 is None:
            video_b64, media_info = _encode_batch_video(
                packets, short_edge=_effective_panorama_short_edge()
            )

    # has_speech 只由本轮 VAD 决定：本轮真有人声（含 pending 的延续语音）→ VAD 自然过、
    # 保留 speeches、模型把 <pending_speech> 拼成完整句；本轮无人声 → 剥 speeches，挂着的
    # pending 半句不强行补全（否则模型会就着噪声脑补出一个完成句，正是要根除的幻觉）。
    scene = SceneDescriptor(
        route="video", has_identity=bool(candidates), stream=False,
        has_audio=_batch_video_has_audio(packets),
        has_speech=_batch_video_has_speech(packets),
        has_pets=_has_pets_for_scene(),
        identity_match_disabled=matching_moot,
        visual_input_mode=visual_input_mode,
    )
    system_prompt = build_system_prompt(scene, include_home_profile=False, camera_prompt=context.camera_prompt)
    user_content = _build_fused_user_content(
        packets=packets,
        context=context,
        candidates=candidates,
        gallery_snapshot=gallery_snapshot,
        video_b64=video_b64,
        media_info=media_info,
        image_frames=image_frames,
        image_prepared=image_prepared,
        image_audio_b64=image_audio_b64,
        image_audio_sample_rate=(
            media_packet.sample_rate
            if visual_input_mode == "image" and media_packet is not None
            else 16000
        ),
        ref_image_jpeg=ref_image_jpeg,
        bbox_remap=bbox_remap,
        adapter=adapter,
        cfg=cfg,
        label_lookup=label_lookup,
        has_pets=scene.has_pets,  # 复用 scene 已算好的 has_pets，避免注入点再读一次 profile.md
        matching_moot=matching_moot,
        visual_input_mode=visual_input_mode,
    )

    messages = _assemble_fused_messages(
        system_prompt=system_prompt,
        user_content=user_content,
        rule_conditions=_render_rule_conditions(context),
        readonly_history=_build_readonly_history(context),
    )

    return {
        "messages": messages,
        "candidate_track_ids": [c.track_id for c in candidates],
    }


def _assemble_fused_messages(
    *,
    system_prompt: str,
    user_content: list[dict] | str,
    rule_conditions: str | None = None,
    readonly_history: str | None = None,
) -> list[dict]:
    """拼装 fused 调用的 messages：
    ``system → [家庭档案 user] → [待判断规则 user] → [只读历史 user] → 主 user``。

    家庭档案、待判断规则、只读历史均作为 system 之后、主 user 之前的独立 user 消息送入，
    为空则不插入。顺序按"越稳越靠前"（档案/规则变动慢 → 历史每窗变 → 本轮事实）。
    只读历史独占一条消息，靠 message 边界 + 段首声明界定其"仅供参考、非本轮事实"，
    替代散落各处的反污染禁令。
    """
    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    home_profile = get_home_profile_prefix()
    if home_profile:
        messages.append({"role": "user", "content": home_profile})
    if rule_conditions:
        messages.append({"role": "user", "content": rule_conditions})
    if readonly_history:
        messages.append({"role": "user", "content": readonly_history})
    messages.append({"role": "user", "content": user_content})
    return messages


def _render_rule_conditions(context: OmniContext) -> str | None:
    """渲染「# 待判断规则」段：每条 ``- <rule.name>：<query>``；无规则返回 None。

    rule_name 是 ``[task_id] 描述`` 形式的完整名称（逐条 rule 唯一），模型在 matched_rules
    里照抄它，response_parser 用 name→rule_id 映射还原回 UUID。sort by rule_id 求顺序确定。

    无规则时返回 None（整段不渲染）：此时 matched_rules 字段仍在 schema 里，「无规则段 →
    matched_rules 必须为空数组」的约束写在 field_registry 的 matched_rules spec 里（恒在
    system prompt 中），无需在此另插空消息破坏 message 结构。
    """
    if not context.rule_conditions:
        return None
    lines = [
        f"- {rc.rule_name or f'[{rc.rule_id}]'}：{rc.query}"
        for rc in sorted(context.rule_conditions, key=lambda x: x.rule_id)
    ]
    return "# 待判断规则\n" + "\n".join(lines)


def _build_readonly_history(context: OmniContext) -> str | None:
    """把历史参考（仅 pending_speech）拼成独立「只读历史」user 消息内容；
    无 pending_speech 时返回 None（首窗 / 常态不插该消息）。

    rule_conditions 不在此（它是"本轮待判断规则"、非历史，单独成「# 待判断规则」段）。
    历史与本轮事实分到不同 user 消息：靠 message 边界 + 段首声明替代散落的反污染禁令。
    """
    # last_caption / last_suggestions 已不再注入（见 _build_context_parts），只剩
    # pending_speech 这类客观跨窗事实可能需要 readonly 段。
    if not context.pending_speech:
        return None
    parts = _build_context_parts(context, stream=False)
    return _HISTORY_HEADER + "\n" + "\n".join(parts)


# =============================================================================
# Unified internal builder
# =============================================================================


def _build_payload(
    packets: list[IdentityPacket],
    context: OmniContext,
    *,
    stream: bool,
    label_lookup: "dict[str, str] | None" = None,
    include_home_profile: bool = True,
    visual_input_mode: VisualInputMode = "video",
) -> dict:
    route = _resolve_route(packets)
    # has_audio：video 路由下音频未过 gate 时为 False → schema 剥掉 speeches/env_sounds，
    # 避免模型就着画面脑补人声。audio 路由恒有音频。
    # has_speech：video 路由下 VAD 判无人声时为 False → 只剥 speeches、保留 env_sounds。
    has_audio = True if route == "audio" else _batch_video_has_audio(packets)
    # has_speech 只由本轮 VAD 决定：本轮真有人声（含 pending 的延续语音）→ VAD 自然过、
    # 拼接照常；本轮无人声 → 剥 speeches，挂着的 pending 半句不强行补全（否则模型会就着
    # 噪声脑补出完成句，正是要根除的幻觉）。
    has_speech = True if route == "audio" else _batch_video_has_speech(packets)
    scene = SceneDescriptor(
        route=route, has_identity=False, stream=stream,
        has_audio=has_audio, has_speech=has_speech,
        has_pets=_has_pets_for_scene(),
        visual_input_mode=visual_input_mode,
    )
    user_text = _build_user_content(
        packets, context, stream=stream, label_lookup=label_lookup,
        visual_input_mode=visual_input_mode,
    )
    base: dict = {
        "system_prompt": build_system_prompt(scene, include_home_profile=include_home_profile, camera_prompt=context.camera_prompt),
        "user_content": user_text,
        "crops": [],
        "visual_input_mode": visual_input_mode,
    }
    if route == "audio":
        ep = packets[0]
        base["audio_base64"] = _encode_audio_only_mp4(ep.audio_clip, ep.sample_rate)
        if not base["audio_base64"]:
            from miloco.perception.flow_context import record_audio_encode_failure

            record_audio_encode_failure()
        base["audio_media_info"] = _audio_only_media_info(ep.sample_rate)
        base["media_info"] = base["audio_media_info"]
        # 纯音频路由没有视觉输入, payload 恒按 video 语义走: _build_messages 对
        # "image 模式 + 无帧且无音频" 抛 ValueError, 而音频编不出来(采样不足一个
        # AAC 帧)在这条路由上是既有降级路径(退化成纯文本问模型)。模式开关是给
        # 视觉表达做 A/B 的, 不该把一个与视觉无关的窗口从降级变成整轮失败。
        base["visual_input_mode"] = "video"
    else:
        # 自适应分辨率(Smart Crop)只接 fused 生产路径。此路(非 fused/legacy)不裁切:
        # crops 通道把参考图渲染在 video 之后且无说明文字,模型会把局部裁切当整个房间描述
        # (反而比不接更糟)。非生产路径不值得为它复刻 fused 的「参考图在前+说明」结构,
        # 恒走全景 = 字节等同本 PR 之前的行为(零回归)。
        _record_panorama_mode(smart_crop_enabled=False)
        if visual_input_mode == "image":
            image_frames, prepared, media_packet = _encode_batch_images(
                packets, short_edge=_effective_panorama_short_edge()
            )
            if not image_frames or prepared is None or media_packet is None:
                raise ValueError("image mode requires at least one valid visual frame")
            base["image_frames"] = image_frames
            base["user_content"] += "\n\n" + _image_sequence_note(prepared)
            if _packet_audio_included(media_packet):
                audio_b64 = _encode_audio_m4a(
                    media_packet.audio_clip,
                    media_packet.sample_rate,
                    artifact_target="image",
                )
                if audio_b64:
                    base["audio_base64"] = audio_b64
                    base["audio_media_info"] = _audio_only_media_info(media_packet.sample_rate)
        else:
            video_b64, media_info = _encode_batch_video(
                packets, short_edge=_effective_panorama_short_edge()
            )
            base["video_base64"] = video_b64
            base["video_media_info"] = media_info
            base["media_info"] = media_info
    return base


# =============================================================================
# System prompt (unified)
# =============================================================================


# 长串在前、单字"视频"垫底: str.replace 按序生效, 垫底那条会把漏网的都吃掉。
# 键必须与 prompt 正文逐字一致 —— 正文里是 markdown 加粗的 *视频**最后一帧***,
# 写成不带星号的"视频最后一帧"匹配不上, 会被垫底那条改出"按时间排列的画面图片**最后一帧**"。
_IMAGE_PROMPT_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("视频**最后一帧**", "**最后一张主画面图片**"),
    ("本轮的视频和音频", "本轮按时间排列的画面图片和音频"),
    ("本轮的视频 / 音频", "本轮按时间排列的画面图片 / 音频"),
    ("本轮视频与音频", "本轮按时间排列的画面图片与音频"),
    ("本轮的视频", "本轮按时间排列的画面图片"),
    ("本轮视频", "本轮按时间排列的画面图片"),
    ("无视频画面", "无主画面图片"),
    ("视频画面", "主画面图片"),
    ("视频与音频", "画面图片与音频"),
    ("视频和音频", "画面图片和音频"),
    ("视频 / 音频", "画面图片 / 音频"),
    ("视频", "按时间排列的画面图片"),
)


def _adapt_visual_prompt(text: str, visual_input_mode: VisualInputMode) -> str:
    if visual_input_mode == "video":
        return text
    adapted = text
    for source, target in _IMAGE_PROMPT_REPLACEMENTS:
        adapted = adapted.replace(source, target)
    return adapted


def _image_sequence_note(prepared: PreparedVisualFrames) -> str:
    """图片序列的时间口径: 只给"窗口时长 + 采样率", 不给"相邻间隔"。

    相邻间隔是拿配置帧率反推的(见 ``sampling_fps``), 与实际投递率不符时会把话说错;
    而"这段画面覆盖多长时间、按什么密度采样"是模型真正需要的两个量, 且都能从本窗口
    实际送出的帧算出来 —— 模型据此自己就能推断间隔, 不需要我们替它断言。
    """
    if prepared.frame_count == 1:
        cadence = "仅一张图片"
    elif prepared.duration_s > 0:
        cadence = (
            f"窗口时长约 {prepared.duration_s:g} 秒、"
            f"采样率约 {round(prepared.sampling_fps, 2):g} fps"
        )
    elif prepared.fps > 0:
        # 时长缺失(老调用方只传 fps)时退回配置帧率; 配置写坏成 0/负则不给采样率。
        cadence = f"采样率约 {prepared.fps} fps"
    else:
        cadence = "采样率未知"
    return (
        "## 主画面图片序列\n"
        f"以下 {prepared.frame_count} 张主画面属于同一连续时间窗口，按拍摄时间从早到晚排列，"
        f"{cadence}；最后一张是窗口末帧，与人物 bbox 的时刻对齐。"
    )


def build_system_prompt(
    scene: SceneDescriptor,
    *,
    include_home_profile: bool = True,
    camera_prompt: str | None = None,
) -> str:
    """按场景装配 system prompt。

    模态相关内容按 ``scene`` 选取；通用约束前置，低频上下文置尾，便于复用共享前缀。

    流程不再单列「工作流程」段——各任务（含 suggestions 的触发与 urgency 判定）的细则
    全部内联进对应「# 字段说明」的 ``## 字段`` 块。

    ``include_home_profile=False`` 时不在 system 注入家庭档案——fused 路径改为独立 user
    消息送入（见 ``build_fused_payload`` / ``_assemble_fused_messages``）。
    """
    is_audio = scene.route == "audio"
    role = _ROLE_AUDIO if is_audio else _ROLE
    if is_audio:
        principle = _PRINCIPLE_AUDIO
    elif not scene.has_audio:
        # video 路由但音频未过 gate：用无音频变体，原则不再提 speeches/env_sounds/转录
        principle = _PRINCIPLE_VIDEO_NO_AUDIO
    elif not scene.has_speech:
        # video 路由、音频过 gate 但 VAD 判无人声：用无人声变体，原则不再提 speeches/转录
        principle = _PRINCIPLE_VIDEO_NO_SPEECH
    else:
        principle = _PRINCIPLE
    commonsense = _COMMONSENSE_AUDIO if is_audio else _COMMONSENSE
    parts: list[str] = [
        role,
        _OUTPUT_MODE_JSON,
        "# 总原则\n\n" + principle,
        _render_task_list(scene),
        "# 输出格式\n\n" + _render_schema_section(scene),
        "# 字段说明\n\n" + render_field_spec(scene),
        commonsense,
        _render_examples(scene),
    ]
    # 图片模式的措辞改写只作用于**模板生成段**：家庭档案与机位说明都是用户手写原文，
    # 机械替换「视频」会改掉用户自己的话（例：「忽略视频左上角的时间戳水印」）。video
    # 模式下 `_adapt_visual_prompt` 是恒等变换 → 与改造前逐字节一致。
    if not is_audio:
        parts = [_adapt_visual_prompt(p, scene.visual_input_mode) for p in parts]
    # 用户手写段一律原样：家庭档案（用户写的 .md）与机位说明的正文
    if include_home_profile:
        home_profile = get_home_profile_prefix()
        if home_profile:
            parts.append(home_profile)
    # camera_prompt — 低频变动，放在 system prompt 尾部 → prefix cache 能命中前面的共享前缀
    note = camera_prompt.strip() if camera_prompt else ""
    if note:
        note_header = (
            "## 本摄像头须知\n\n"
            "以下是该机位的环境说明（要关注/忽略什么），请严格遵循以下指导进行感知描述——\n"
        )
        if not is_audio:
            note_header = _adapt_visual_prompt(note_header, scene.visual_input_mode)
        parts.append(note_header + note)
    return "\n\n".join(p for p in parts if p)


def _render_schema_section(scene: SceneDescriptor) -> str:
    """schema 字面量；stream 场景前缀加「严格按字段顺序输出」提示（speeches 先出抢延迟）。"""
    schema = render_schema(scene)
    if scene.stream:
        order = " → ".join(f.name for f in scene.selected_fields())
        return f"必须严格按字段顺序输出：{order}\n{schema}"
    return schema


def _render_task_list(scene: SceneDescriptor) -> str:
    """按场景渲染「# 任务」概览（动态编号）：身份识别仅有候选时、视频理解仅 video 场景；
    规则/建议措辞按 route 取"视频和音频"或"音频"（audio 场景不提视频）。"""
    # 措辞跟随本轮实际模态：video 无音频时只提"视频"，不提音频（与剥离的 schema 一致）
    if scene.route == "audio":
        av = av2 = "音频"
    elif scene.has_audio:
        av, av2 = "视频和音频", "视频、音频"
    else:
        av = av2 = "视频"
    items: list[str] = []
    if scene.has_identity:
        if scene.identity_match_disabled:
            # 库空：没有成员可对照，任务收敛为「判真人 / 非人误检」，与精简版 identities spec 一致，
            # 不再写「对照图片库…库中哪一位」这类成员匹配任务（否则与精简 spec 自相矛盾、白占 token）。
            items.append("身份识别：判断画面中每个目标是真人还是被误检成人的非人物体（本轮无注册成员，不做成员匹配）")
        else:
            items.append("身份识别：对照图片库，识别画面中的人对应库中哪一位（或都不是）")
    if scene.route == "video":
        items.append("视频理解：描述画面中的人、宠物、物体，优先描述动态部分")
    if scene.has_audio:
        # 无人声(VAD 判定)时不提"转录人声"，与剥掉的 speeches schema 一致、不重新诱导脑补
        if scene.has_speech:
            items.append("音频理解：有清晰人声才转录，有明确非人声事件才记环境音")
        else:
            items.append("音频理解：有明确非人声事件才记环境音")
    # matched_rules 仅 video 路由有（audio-only 剥离，见 field_registry），故规则判断任务也仅 video
    if scene.route == "video":
        items.append(f"规则判断：基于本轮{av}判断\"# 待判断规则\"是否成立")
    items.append(f"常识建议：结合通用常识/家庭档案，判断本轮{av2}内是否有事件需要提醒")
    lines = ["# 任务"] + [f"{i}. {t}" for i, t in enumerate(items, 1)]
    return "\n".join(lines)


def _render_examples(scene: SceneDescriptor) -> str:
    """实例 B（事件链）带视觉场景；实例 A（身份）仅有身份候选场景带。

    audio 场景无 caption/identity 字段，两条实例的输出均含 caption（视觉），与 audio
    schema 不符，故 audio 不附实例——其输出字段少、已由「# 字段说明」充分约束。

    has_audio=False（video 路由音频未过 gate）同理：两条实例的输出都含 speeches /
    env_sounds 等音频派生字段，而此时 schema 已把它们剥掉；附上会与 schema 自相矛盾、
    并可能诱导模型照搬音频字段，故一并不附（caption/suggestions 由「# 字段说明」约束）。

    has_speech=False（VAD 判无人声、speeches 已剥）时：实例 A 的输出含 speeches（且是
    needs_response 指令），留着会与剥掉的 schema 矛盾、并重新诱导脑补人声指令，故不附
    实例 A（身份判定已由「## identities」充分约束）；实例 B 无 speeches、照常附。

    identity_match_disabled=True（库空）时同样不附实例 A：它演示的是成员匹配（摆
    ``<gallery>`` 成员、输出成员名 + 五官匹配 reason），与库空的精简版 identities
    spec / schema（只判 unknown/no_person、无 gallery）自相矛盾，且抵消库空省 token 的
    目标；身份任务已由精简版「## identities」充分约束。实例 B 无 identities 字段、照常附。
    """
    if scene.route == "audio" or not scene.has_audio:
        return ""
    examples = []
    if scene.has_identity and scene.has_speech and not scene.identity_match_disabled:
        examples.append(_EXAMPLE_IDENTITY)
    # 库空时实例 B 用泛称版，避免示范姓名被当成无依据的命名许可。
    # 带名版本也须遵守总原则的人物称呼授权。
    examples.append(
        _EXAMPLE_CHAIN_NO_NAME if scene.identity_match_disabled else _EXAMPLE_CHAIN
    )
    return "# 输出实例\n\n" + "\n\n".join(examples)


# =============================================================================
# User content (unified)
# =============================================================================


def _log_user_content(content: "str | list[dict]") -> None:
    """Debug：打印实际传给模型的 user 文本内容（剔除 video/audio/image 等媒体块）。

    非 fused 路径的 content 本就是纯文本 str；fused 路径是 content 块列表，
    只取 type=="text" 的块拼出来看。仅 DEBUG 级生效，避免常态开销。
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    if isinstance(content, str):
        text = content
    else:
        text = "\n".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    # 单行输出：真实换行渲染成字面 \n，方便 grep / 不被其它日志打断
    logger.debug("[user-content] %s", text.replace("\n", "\\n"))


def _build_user_content(
    packets: list[IdentityPacket],
    context: OmniContext,
    *,
    stream: bool = False,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
) -> str:
    # 非 fused 兜底路径：单条 user 文本，规则 + 历史 + 本轮事实内联（fused 路径才把它们
    # 拆成独立 message）。规则用新「# 待判断规则」格式，与 fused 一致。
    #
    # 图片模式的措辞改写**只作用于模板生成的段落**（名册 bbox 说明、末尾锚点）：用户规则
    # 原文、pending_speech 引文都是用户/现场话语，改一个「视频」字就会把转写静默篡改，
    # 并顺着 speeches 流进 agent 与设备控制派发。fused 路径靠"用户话语放独立只读消息"
    # 天然隔离，非 fused 内联在同一条文本里，只能在拼装时按段区分。video 模式下
    # `_adapt_visual_prompt` 是恒等变换 → 逐字节不变。
    parts: list[str] = []
    is_video = _resolve_route(packets) == "video"
    # matched_rules 仅 video 路由有（audio-only 剥离）→ audio 不下发「# 待判断规则」段
    if is_video:
        rule_conditions = _render_rule_conditions(context)
        if rule_conditions:
            parts.append(rule_conditions)  # 用户规则原文: 原样
        # 名册是视频特征（定位画面里的人），audio route 无视频 → 不渲染
        parts.extend(
            _adapt_visual_prompt(p, visual_input_mode)
            for p in _build_device_header(packets, label_lookup=label_lookup)
        )
    # pending_speech 是用户话语引文: 原样（与 query 路径「用户原话不改写」同一原则）
    parts.extend(_build_context_parts(context, stream=stream))
    if context.current_time:
        parts.append(f"当前时间: {context.current_time}")
    if context.room_name:
        parts.append(f"位置: {context.room_name}")
    boundary = _USER_REF_BOUNDARY if is_video else _USER_REF_BOUNDARY_AUDIO
    parts.append(_adapt_visual_prompt(boundary, visual_input_mode) if is_video else boundary)
    text = "\n".join(parts)
    _log_user_content(text)
    return text


def _build_fused_user_content(
    *,
    packets: list[IdentityPacket],
    context: OmniContext,
    candidates: list["IdentityQueryItem"],
    gallery_snapshot: dict[str, "GallerySamples"],
    video_b64: str | None,
    media_info: LocalMediaInfo | None,
    image_frames: list[EncodedImageFrame] | None = None,
    image_prepared: PreparedVisualFrames | None = None,
    image_audio_b64: str | None = None,
    image_audio_sample_rate: int = 16000,
    ref_image_jpeg: bytes | None = None,
    bbox_remap: "Callable[[tuple[int, int, int, int]], tuple[int, int, int, int] | None] | None" = None,
    adapter: OmniProviderAdapter,
    cfg: FusedPromptConfig,
    label_lookup: "dict[str, str] | None" = None,
    has_pets: bool = False,
    matching_moot: bool = False,
    visual_input_mode: VisualInputMode = "video",
) -> list[dict]:
    """构建 user 消息的 content 列表（text/image_url/video_url 块交错）。

    fused 模式专用：与纯文本版 ``_build_user_content`` 不同，本函数返回
    ``list[dict]``（OpenAI 多模态 content array），不是 ``str``。

    ``matching_moot=True``（身份库为空）时整个 gallery 段不渲染——库空无成员可比对，
    identities 已由精简版 spec 指示"只判 unknown/no_person"（见 build_fused_payload），
    此处不再塞"<gallery>库为空…"这类无用文本。待识别 track 列表仍照常渲染（no_person 判定按 track 给结论）。
    """
    gallery_content: list[dict] = []

    # === gallery refs（仅当本轮有 candidate 时渲染；U4 顺序里置于"待识别 track"之后、video 之前）===
    # 「全或无」语义：任一候选 person 的 body composite 全套兜底都失败，本窗口放弃
    # 整个 gallery 段（等价无 gallery 主调用）。原因：少注入一个人，画面里若真有该
    # 人，omni 容易把他的脸贴到 gallery 里最相似的另一位 → 错认（caption/speeches
    # 全跟着错），代价比"漏识别"高一个量级。face 是 nice-to-have，单人 face 失败不
    # 触发放弃。
    #
    # matching_moot（身份库为空）→ 整段跳过：库空无成员可比对，精简版 identities spec 已
    # 指示只判 unknown/no_person，不需要 gallery 图，也不再塞"库为空"占位文本。
    if candidates and not matching_moot:
        if gallery_snapshot:
            # 渲染上限保护：超出 cfg.max_gallery_persons 仅取前 N 人，避免 prompt token 爆
            gallery_items = list(gallery_snapshot.items())
            if len(gallery_items) > cfg.max_gallery_persons:
                logger.warning(
                    "gallery person count %d > max_gallery_persons=%d，仅渲染前 %d 人",
                    len(gallery_items), cfg.max_gallery_persons, cfg.max_gallery_persons,
                )
                gallery_items = gallery_items[: cfg.max_gallery_persons]

            # 两段式：先 pre-flight 每人都能拿到 body_jpg，全过才进入渲染段
            prepared: list[tuple[str, str, bytes, "bytes | None"]] = []  # (pid, label, body_jpg, face_jpg|None)
            give_up_reason: str | None = None
            for pid, samples in gallery_items:
                body_jpg = _resolve_person_body_jpg(samples, cfg)
                # 同时拦 None / empty / "非 None 但 size 异常小" 的坏 bytes (后者
                # 通常是 library 缓存里的半截损坏 jpeg, 直接进 payload 会让 omni
                # 服务端 400 Multimodal data is corrupted)
                if not body_jpg or len(body_jpg) < _MIN_JPEG_BYTES:
                    give_up_reason = (
                        f"person_id={pid} name={samples.name!r} "
                        f"body composite 全部兜底来源均失败 "
                        f"(jpg={len(body_jpg) if body_jpg else 0} bytes)"
                    )
                    break
                face_jpg = (
                    _resolve_person_face_jpg(samples, cfg)
                    if cfg.include_face_composite else None
                )
                # face 是 nice-to-have, size 不达标降级为 None (跳过本人 face 块,
                # 其他人 body/face 仍渲染), 不触发整 gallery 放弃。
                if face_jpg and len(face_jpg) < _MIN_JPEG_BYTES:
                    logger.warning(
                        "event=fused_face_jpg_too_short person_id=%s name=%r "
                        "size=%d 字节 (< %d), 跳过该人 face 块",
                        pid, samples.name, len(face_jpg), _MIN_JPEG_BYTES,
                    )
                    face_jpg = None
                # 无可用姓名时仍展示 UUID，保留该成员的参考图。
                prepared.append((pid, usable_person_name(samples.name) or pid, body_jpg, face_jpg))

            if give_up_reason is not None:
                # 整 gallery 放弃 —— 不渲染 gallery 段，本窗口等价于无 gallery 主调用
                logger.warning(
                    "event=fused_gallery_giveup 触发整 gallery 放弃（全或无）：%s；"
                    "本窗口跳过 gallery 段，identity 信息退化为 unknown，避免错认",
                    give_up_reason,
                )
            else:
                gallery_content.append({"type": "text", "text": "下方 gallery 为候选成员参考图；图中衣着仅样本采集当时所穿、不保证与本轮一致——衣着只作辅助参考、不作决定性判据，以面部/体型/发型为主"})
                from miloco.perception.snapshot_context import push_gallery_image

                gallery_content.append({"type": "text", "text": "<gallery>"})
                for pid, label, body_jpg, face_jpg in prepared:
                    gallery_content.append({"type": "text", "text": f"【{label}】"})
                    gallery_content.append({"type": "text", "text": "体型/全身参考："})
                    gallery_content.append(_png_block(body_jpg))
                    push_gallery_image(pid, "body", body_jpg)
                    if face_jpg:
                        gallery_content.append({"type": "text", "text": "面部参考："})
                        gallery_content.append(_png_block(face_jpg))
                        push_gallery_image(pid, "face", face_jpg)
                gallery_content.append({"type": "text", "text": "</gallery>"})
        else:
            gallery_content.append({"type": "text", "text": "<gallery>库为空，所有 track 应输出 unknown</gallery>"})

    # 按 U4 顺序组装：当前时间 → 已识别人物 → 待识别 track → gallery → video → identities 约束。
    # 历史参考（pending_speech）与待判断规则已抽到独立 user 消息
    # （见 _assemble_fused_messages），此处主 user 只放本轮事实。
    content: list[dict] = []

    # 1. 当前时间 + 位置
    if context.current_time:
        content.append({"type": "text", "text": f"当前时间: {context.current_time}"})
    if context.room_name:
        content.append({"type": "text", "text": f"位置: {context.room_name}"})

    # 2. 已识别人物 / 陌生人 名册（含 bbox；进入"待识别 track"的 track 从名册剔除，去先验+去冗余）
    #
    # bbox_remap 非 None ⟺ Smart Crop 生效(由 build_fused_payload 与 crop 视频一起构好)。
    # 此时主视频是局部放大画面,而 bbox 由 identity 侧按**全景整帧**归一化
    # (engine._normalize_bbox_to_1000(…, all_frames[-1])),必须换算进 crop 坐标系 —— 否则
    # 拿全景坐标读局部画面是方向性错误(会把姓名贴到 crop 中央那个人身上),不是精度损失。
    # 换算失败(框落在区域外)由 _render_roster_entry 退化为纯名。
    # candidates 侧走同一个回调,但语义更严:那是定位锚、不是先验,换算失败不允许退化 ——
    # build_fused_payload 的 region_ok 已在裁切前保证「所有带 bbox 的候选都换算得出」,
    # 否则整窗回退全景(此处因此不会出现候选无锚的中间态)。
    candidate_tids = {c.track_id for c in candidates}
    roster_lines = _build_device_header(
        packets, label_lookup=label_lookup, candidate_tids=candidate_tids, emit_bbox_note=False,
        bbox_remap=bbox_remap,
    )
    for line in roster_lines:
        content.append({"type": "text", "text": line})

    # 3. 待识别 track 列表（仅数据，识别规则已在 system prompt # 字段说明 中）
    if candidates:
        content.append({"type": "text", "text": "待识别 track："})
        for cand in candidates:
            content.append(
                {"type": "text", "text": _format_track_line(cand, bbox_remap=bbox_remap)}
            )

    # 已识别人物/陌生人 + 待识别 track 共用一句 bbox 坐标系说明（二者同一 [0,1000] 约定，去重）
    #
    # 恒锚**视频末帧**,crop 与否都一样:crop 生效时 bbox 已在上面换算进 crop 坐标系
    # (bbox_remap),与视频画面同坐标系;不 crop 时视频本就是全景。所以参考图块建不建得出来
    # 不再影响这句话的正确性 —— 这是换算相对"锚全景参考图"方案的净简化。
    #
    # 「末帧」必须写明:bbox 只标末帧位置(engine._normalize_bbox_to_1000(…, all_frames[-1])),
    # 而视频跨整个窗口。窗内有人走动时不说清是哪一帧,模型可能拿它去读中间帧、贴错人。
    # 这个模糊在接 Smart Crop 之前就存在(全景视频同样跨整窗),crop 只是把它放大了
    # (视野变窄后同样的位移在画面里占比更大)。
    # 记下这句到底发没发,供 4.5 的括注复用 —— 两处条件不能各写各的,否则名册 bbox 全被撤掉
    # (换算失败 / 全员 coasting 无框)时,括注会去指一个 prompt 里并不存在的「上文 bbox」。
    bbox_note_emitted = any("[bbox=" in ln for ln in roster_lines) or bool(candidates)
    if bbox_note_emitted:
        content.append({"type": "text", "text": (
            "上方已识别人物、陌生人及待识别 track 中的 bbox=(x1, y1, x2, y2) 均为视频**最后一帧**中"
            "归一化到 [0, 1000] 区间的位置（左上 0,0；右下 1000,1000），"
            "用于定位名册项 / track 对应的目标；它不替代本轮画面对‘是否有人’的判断。"
            "框内若是非人体，不得沿用姓名，也不算有人。"
            "画面中的人在窗口内可能移动，靠前的帧以视觉为准。"
        )})

    # 参考帧图块:引导语与图块同进同退,避免只留文字不留图。
    # 注:唯一调用方 build_fused_payload 侧的 _maybe_encode_adaptive 已用同一条件
    # (len >= _MIN_JPEG_BYTES)校验过,故 except 分支当前不可达;此处是契约防御,不是在修线上 bug。
    # 防御范围仅限本函数产出的 prompt content:旁路落盘的 ref.jpg / has_ref 在
    # _maybe_encode_adaptive 里就已 push_ref_frame,不随这里的降级回滚 —— 真走到该分支时,
    # 复盘页仍会展示一张模型其实没看进 prompt 的参考图(要对齐得把落盘挪到 prompt 之后)。
    ref_block: dict | None = None
    if ref_image_jpeg is not None:
        try:
            ref_block = _jpeg_block(ref_image_jpeg)
        except ValueError:
            logger.warning("event=adaptive_ref_jpeg_bad 跳过参考帧块(引导语同步不发;bbox 已换算进 crop 坐标系,不受影响)")

    # 4. gallery（候选成员参考图，紧邻 video 便于视觉比对）
    content.extend(gallery_content)

    # 4.4 单帧人像注入：每个待识别 track 一张"外观单帧"（裁自本窗视频、显式绑定 track_id）。
    #
    # **位置**：紧贴 gallery 之后。注入文案写的是「与**上方** gallery 成员参考图逐一比对」，
    # 比对目标必须在其上；且离线评测里分数最高的那一臂正是这个相对次序（gallery 在前、人像在后）。
    # 不能往后挪到 video 之前 —— 那个槽位属于 4.6 全景参考帧，下面那条「必须排在宠物参考图
    # 之后」的注释与其守卫测试已经把「引导语紧跟的那张就是 video 前最后一张图」钉死了。
    #
    # **门控**：只在 gallery 段真的渲染出成员参考图时注入。库空（matching_moot）或 gallery 走了
    # 「全或无」放弃时，prompt 里没有可比对的参考图，注入人像既帮不到识别（结论必然是 unknown），
    # 文案里的「上方 gallery」还会变成悬空指代。
    #
    # **多设备防御**：恒单 packet 是当前事实（同 _candidate_bbox_ok 的多 packet 否决）。真出现多
    # packet 时跳过 —— candidates 只属于其中某一个设备，而 track_id 在设备间会撞号，套错帧就是把
    # 另一个人的图绑到这个 track_id 上，比不注入坏得多。
    if any(b.get("type") == "image_url" for b in gallery_content):
        if len(packets) == 1:
            content.extend(build_person_crop_content(
                candidates=candidates,
                frames=packets[0].all_frames,
                per_frame_boxes=packets[0].per_frame_track_boxes,
            ))
        else:
            logger.info(
                "event=person_crop_inject_skip reason=multi_packet "
                "track_ids=%s injected=0/%d n_packets=%d",
                [c.track_id for c in candidates], len(candidates), len(packets),
            )

    # 4.5. 已登记宠物多姿态参考图（P2）——仅 has_pets 时注入（用上游 scene 已算好的值，不重读盘）；
    # 读盘/编码失败或无图则空，退化为纯文字（PET_NAMING_SPEC + 档案「## 宠物」段仍在，不阻断识别）。
    if has_pets:
        content.extend(build_pet_reference_content(max_pets=cfg.max_pet_refs))

    # 4.6 自适应分辨率:全景参考帧(置于 video 前,「全景图在前、活动区域放大视频在后」)。
    # 它只补全局场景上下文(裁切丢掉的视野),**不**再充当 bbox 锚点 —— bbox 已换算进 crop
    # 坐标系、直接锚视频,措辞不能再把模型往这张图上引。
    # 必须排在宠物参考图之后:引导语写的是「下方第一张图…随后的视频」,中间再插图这话就不成立。
    if ref_block is not None:
        # 括注只在上文真有 bbox 时才发,否则是悬空指代(与引导语/图块同进同退同一条原则)
        anchor_hint = "（上文 bbox 对应放大后的视频，不是这张全景图）" if bbox_note_emitted else ""
        content.append({"type": "text", "text": (
            "下方第一张图为全景场景参考，随后的视频是画面中活动区域的放大——"
            f"请结合两者理解场景与细节{anchor_hint}。"
        )})
        content.append(ref_block)

    # 5. 主视觉输入
    # video_b64 size sanity check — PyAV 编码异常情况下可能返回非空但损坏的极短
    # base64 串, 入 payload 会让 omni 服务端 400 Multimodal data is corrupted。
    # 太短 → 跳过 video_url 块, 退化为"无视频窗口"(text + gallery 仍能识别)。
    if image_frames:
        if image_prepared is None:
            raise ValueError("image_prepared is required with image_frames")
        content.append({"type": "text", "text": _image_sequence_note(image_prepared)})
        for image_frame in image_frames:
            # 图块形态下沉 adapter(与同段的 video/audio 一致);EncodedImageFrame.data
            # 已在 _encode_image_frames 出厂时过 _MIN_JPEG_BYTES 闸,故此处无需再校验。
            content.append(adapter.build_image_block(image_frame.data))
        if image_audio_b64:
            content.append(adapter.build_audio_block(
                image_audio_b64, _audio_only_media_info(image_audio_sample_rate)
            ))
    elif video_b64 and len(video_b64) >= _MIN_VIDEO_B64_LEN:
        content.append(adapter.build_video_block(video_b64, media_info))
    elif video_b64:
        from miloco.perception.flow_context import record_video_block_skipped

        record_video_block_skipped()
        logger.warning(
            "event=fused_video_b64_too_short size=%d (< %d), 跳过 video_url 块, "
            "本窗口走 text-only 识别",
            len(video_b64), _MIN_VIDEO_B64_LEN,
        )
    else:
        # 走到 video 路由却一帧都没有。正常态由 gate 的空输入闸 + 引擎入口的
        # _drop_empty_snapshots / _drop_frameless_snapshots 挡住,能到这里说明上游某道闸
        # 失效(或 _AUDIO_ONLY_ENABLED 被回滚、或编码异常)。不留痕这类幻觉就只能靠人
        # 逐条读 caption 才发现。
        #
        # 不能笼统说「无任何媒体块」:宠物参考图(4.5 段)与 gallery 参考图都在主 video 之前
        # 就已进 content。带上剩余媒体块数是为了区分两种排查方向 —— 0 是「模型什么都没看到」,
        # >0 是「模型只看到参考图、没有本窗画面」,后者才是看图脑补的高风险形态。
        other_media = sum(
            1 for b in content
            if isinstance(b, dict) and b.get("type") in ("image_url", "input_audio")
        )
        from miloco.perception.flow_context import record_video_block_skipped

        record_video_block_skipped()
        logger.warning(
            "event=fused_no_media_block route=video reason=empty_video room=%s "
            "other_media_blocks=%d, 本窗口未拼出 video 块、走 text-only"
            "(other_media_blocks>0 时模型手里只有参考图、没有本窗画面,存在看图脑补风险)"
            " —— 上游空帧闸可能失效",
            context.room_name or "-",
            other_media,
        )

    if visual_input_mode == "image":
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                block["text"] = _adapt_visual_prompt(block.get("text", ""), "image")
    _log_user_content(content)
    return content


def _is_stranger_pid(pid: str) -> bool:
    """person_id 是否为"已确认陌生人"。兼容 unknown / unknown_<n> / unknown-<scope>-<n>。"""
    return pid == "unknown" or pid.startswith("unknown_") or pid.startswith("unknown-")


def _is_confirmed_member_pid(pid: str) -> bool:
    """person_id 是否为"已确认成员"（真实 UUID）。排除 none/""/pending/pending:/unknown*。"""
    if pid in ("none", "", "pending") or pid.startswith("pending:"):
        return False
    return not _is_stranger_pid(pid)


def _drop_bbox(_b: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """恒撤掉 bbox 的 remap 回调：crop 已生效、但换算基准不适用于当前 packet 时用。

    **不能用 ``None`` 代替** —— ``None`` 在 :func:`_render_roster_entry` 里表示"不必换算"、
    会原样渲染全景坐标；而需要本回调的场景恰恰是 crop 已生效、主视频是局部画面，那正是
    要根除的错配。宁可只给姓名不给位置。
    """
    return None


def _render_roster_entry(
    t: IdentityTarget,
    label_lookup: "dict[str, str] | None",
    bbox_remap: "Callable[[tuple[int, int, int, int]], tuple[int, int, int, int] | None] | None" = None,
) -> str:
    """名册单项：``名[bbox=(x1, y1, x2, y2)]``；无 bbox（coasting 本帧未检测）退化为纯名。

    ``bbox_remap`` 非 None 时（Smart Crop 生效），先把全景 [0,1000] 坐标换算进 crop
    坐标系；换算失败（框落在 crop 区域外）同样退化为纯名——宁可只给姓名不给位置，
    也不能输出与画面错配的坐标。
    """
    label = _format_target(t, label_lookup)
    bbox = t.bbox_xyxy_norm
    if bbox is not None and bbox_remap is not None:
        bbox = bbox_remap(bbox)
    if bbox is not None:
        x1, y1, x2, y2 = bbox
        return f"{label}[bbox=({x1}, {y1}, {x2}, {y2})]"
    return label


def _build_device_header(
    packets: list[IdentityPacket],
    label_lookup: "dict[str, str] | None" = None,
    candidate_tids: "set[int] | frozenset[int]" = frozenset(),
    emit_bbox_note: bool = True,
    bbox_remap: "Callable[[tuple[int, int, int, int]], tuple[int, int, int, int] | None] | None" = None,
) -> list[str]:
    """渲染人物名册段，按身份状态分桶（只放"已定身份"的 track，含归一化位置）：

      - ``已识别人物：`` —— 已确认成员，渲染 ``真名[bbox=(...)]``（恒输出，空则"无"）
      - ``陌生人：``     —— 已确认陌生人，渲染 ``陌生人#n[bbox=(...)]``（无则不输出该行）

    pending / 未识别（none）**不进名册**——它们要么本窗在"待识别 track"列表里被识别、
    要么只在视频里（omni 自行观察），名册不替它们重复声明。

    ``candidate_tids`` 是本窗进入"待识别 track"列表的 track（含到点重审的 confirmed /
    unknown）；这些 track **从名册剔除**：避免把它们的当前身份当先验注入、锚定 omni
    重审投票（破坏投票独立性），同时消除"同一人同窗被注入两次"的冗余。

    ``suppress_as_prior=True`` 的 target（翻身份黏旧名期 track）同样剔除——它本窗若 coasting
    未派发就不在 candidate_tids 里，靠此标记兜住，防黏住的旧名当先验把翻转翻不动。

    ``bbox_remap``（Smart Crop 生效时把全景 bbox 换算进 crop 坐标系）**只对单 packet 成立**：
    回调闭包里的 region / frame_size 取自 ``_maybe_encode_adaptive`` 选中的「首个有帧设备」，
    套到设备 2..N 的名册上会吐出跨设备的错坐标（或被判「落在区域外」而静默丢掉位置）。
    当前 fused 恒单 packet（``run_omni_fused`` 传 ``[omni_packet]``）；多 packet 时主动弃用
    换算、退化为纯名——宁可只给姓名不给位置。
    """
    if bbox_remap is not None and len(packets) > 1:
        logger.warning(
            "event=roster_bbox_remap_multi_packet n_packets=%d "
            "crop 区域只属于首个设备,整体撤掉 bbox 退化为纯名",
            len(packets),
        )
        # 注意不能置 None —— 那会让 _render_roster_entry 回落到**全景原坐标**,而主视频
        # 此时是 crop 视频,正是本次改动要根除的错配。改挂恒撤掉 bbox 的哨兵回调。
        bbox_remap = _drop_bbox

    def _bucket(ep: IdentityPacket) -> tuple[list[str], list[str]]:
        members: list[str] = []
        strangers: list[str] = []
        for t in ep.targets:
            # candidate_tids（本窗派发重审）+ suppress_as_prior（翻身份黏旧名 track，
            # coasting 窗不在 candidate_tids 内）均剔出名册，避免旧/当前身份当先验锚定 omni
            if t.track_id in candidate_tids or t.suppress_as_prior:
                continue
            if _is_confirmed_member_pid(t.person_id):
                members.append(_render_roster_entry(t, label_lookup, bbox_remap))
            elif _is_stranger_pid(t.person_id):
                strangers.append(_render_roster_entry(t, label_lookup, bbox_remap))
            # none / pending / pending:<id> → 不进名册
        return members, strangers

    if len(packets) == 1:
        members, strangers = _bucket(packets[0])
        lines = [f"已识别人物：{', '.join(members) if members else '无'}"]
        if strangers:
            lines.append(f"陌生人：{', '.join(strangers)}")
    else:
        lines = []
        for i, ep in enumerate(packets, 1):
            lines.append(f"--- 设备 {i} ---")
            members, strangers = _bucket(ep)
            lines.append(f"  已识别人物：{', '.join(members) if members else '无'}")
            if strangers:
                lines.append(f"  陌生人：{', '.join(strangers)}")
            lines.append("")

    # 名册含位置时附说明（非 fused 路径用）；fused 路径传 emit_bbox_note=False，
    # 由 _build_fused_user_content 统一出一句覆盖名册 + 待识别 track，避免两处重复。
    # 「最后一帧」与 fused 侧同口径:bbox 只标末帧位置(engine._normalize_bbox_to_1000 按
    # all_frames[-1] 归一化),视频却跨整个窗口,不写明会让模型拿它去读中间帧。
    # 此路(非 fused/legacy)恒走全景、不接 Smart Crop,故无需坐标换算。
    #
    # 两句同门:第二句(空椅坏例的关键防护)若自己判"名册里有没有 bbox",fused 路径就会在名册
    # 处多出它一份,而 fused 侧的说明句已含同款否证条件 —— 同一判据存两份,改一处忘一处即漂移。
    if emit_bbox_note and any("[bbox=" in ln for ln in lines):
        lines.append(
            "上方已识别人物、陌生人中 [bbox=(x1, y1, x2, y2)] 为该人在视频**最后一帧**中归一化到 [0, 1000] 区间的位置"
            "（左上 0,0；右下 1000,1000），用于定位名册项对应的目标，不替代本轮画面对‘是否有人’的判断；"
            "画面中的人在窗口内可能移动，靠前的帧以视觉为准。"
        )
        lines.append(
            "名册是定位线索；bbox 若对应非人体，不得沿用姓名，也不算有人。"
        )
    return lines


def _build_context_parts(context: OmniContext, *, stream: bool = False) -> list[str]:
    """构建历史参考段：仅 pending_speech（last_caption / last_suggestions 已停止注入）。

    rule_conditions 不在此——它是"本轮待判断规则"、非历史，由 ``_render_rule_conditions``
    单独渲染成「# 待判断规则」段。本函数被 ``_build_readonly_history``（fused 只读历史
    message）与 ``_build_user_content``（非 fused 内联）共用。
    """
    parts: list[str] = []

    # 注：last_caption / last_suggestions 不再注入——回灌模型自己的上轮结论会形成
    # 回声室、强化幻觉（caption 复读、同一 suggestion 反复重报）。caption 的变化去重
    # 与 suggestion 的事件链去重都已下沉到代码（见 api.py 的 _last_captions 比对、
    # assign_id_and_update_link 的语义匹配）。此处只保留 pending_speech 这类模型无法
    # 重新推导的客观跨窗事实。

    # 上一窗没说完的半句（last_speech）+ 续接判断：data 与指令捆在一起放 user 段。
    # 早先把指令放 system spec、user 只留裸标签 → 实测模型完全不拼接（跨消息检索 +
    # salience 太低）；放这里、且用"看能否拼"的判断式（而非"必须拼"的祈使式），模型才会
    # 按"拼起来语义是否连贯完整"决定拼 / 不拼，且不把指令复读进 content。
    if context.pending_speech:
        contents = "；".join(ps["content"] for ps in context.pending_speech)
        parts.append(
            f"last_speech：{contents}\n"
            f"上一窗有人说到一半没说完=「{contents}」。本轮若也有 speech，看本轮 speech 内容能否"
            f"和上一窗的 last_speech 拼接在一起：拼接后语义连贯完整 → 输出拼接后的整句、"
            f"is_complete=true；拼接后语义不完整 / 矛盾 / 本轮与它无关 → 仅输出本轮 speech 内容，"
            f"不要拼接、也不能用 last_speech 改写本轮。"
        )

    return parts


def format_person_label(name: str | None, role: str | None) -> str | None:
    """把真名 + 家庭角色拼成 prompt 显示标签：``真名(角色:爸爸)``；role 为空只显真名。

    name 为空或全空白时返回 None；有效姓名保持原样。
    """
    name = usable_person_name(name)
    if name is None:
        return None
    if role:
        return f"{name}(角色:{role})"
    return name


def _format_target(
    t: IdentityTarget,
    label_lookup: "dict[str, str] | None" = None,
) -> str:
    """把 IdentityTarget 渲染成 prompt 中的人物标签。

    person_id 字段值的含义：
      - ``"none"`` / ``""``       → 未识别
      - ``"pending"``             → 待确认
      - ``"pending:<person_id>"`` → 待确认·疑似 X（X 为 label_lookup 反查结果）
      - ``"unknown"``             → 陌生人
      - ``"unknown_<n>"``         → 陌生人#n（distinguish=true 时）
      - 其他                      → 已确认成员（按 label_lookup 反查渲染姓名）

    Args:
        t:              IdentityTarget；person_id 携带状态信息
        label_lookup:   person_id → 姓名/标签 映射；None 时直接显示 person_id
    """
    pid = t.person_id

    if pid == "none" or pid == "":
        return "未识别"

    if pid == "pending":
        return "待确认"

    # pending 阶段带 candidate（"pending:<person_id>"）
    if pid.startswith("pending:"):
        cand = pid.split(":", 1)[1]
        cand_label = (label_lookup or {}).get(cand, cand)
        return f"待确认·疑似{cand_label}"

    # 陌生人：兼容老格式 ``unknown_<n>`` 和新格式 ``unknown-<scope>-<n>``
    if pid == "unknown":
        return "陌生人"
    if pid.startswith("unknown_"):
        idx = pid.split("_", 1)[1]
        return f"陌生人#{idx}"
    if pid.startswith("unknown-"):
        # 新格式：unknown-{scope_label}-{idx}；展示带 scope 帮助 omni 区分跨镜头陌生人
        return f"陌生人#{pid[len('unknown-'):]}"

    # confirmed：反查 label_lookup
    label = (label_lookup or {}).get(pid, pid)
    return label


def _format_track_line(
    cand: "IdentityQueryItem",
    bbox_remap: "Callable[[tuple[int, int, int, int]], tuple[int, int, int, int] | None] | None" = None,
) -> str:
    """渲染 fused 待识别 track 列表中单个 candidate（track_id + bbox + face_visible）。

    **不注入该 track 的当前/疑似身份**（去先验）：身份先验会锚定 omni 复读旧答案，
    破坏 engine 侧「连续 N 次独立同答才 commit」计数器赖以成立的投票独立性。omni 仅凭
    bbox 在视频里定位该 track、再对照 ``<gallery>`` 独立识别；当前身份/确认全由 engine
    侧状态机管理（confirmed/unknown 的现有身份不进本列表，见 process()）。

    bbox 用 xyxy 格式 ``(x1, y1, x2, y2)``，已由 ``IdentityEngine.process``
    归一化到 mimo 标准的 [0, 1000] 整数区间，与发给 omni 的视频分辨率/宽高比解耦。

    ``bbox_remap`` 非 None 时（Smart Crop 生效）把全景 [0,1000] 坐标换算进 crop 坐标系，
    与主视频同坐标系。此处**不做**"换算失败就撤掉 bbox"的退化：候选 bbox 是定位锚，
    撤掉等于让模型凭猜分配姓名。调用方(``build_fused_payload`` 的 region_ok)已保证裁切
    生效时所有带 bbox 的候选都换算得出；真出现 None 说明两处判定分裂，打日志并撤框
    （宁可无位置也不给错坐标），不静默吞掉。
    """
    parts = [f"  - track_id={cand.track_id}"]
    bbox = cand.bbox_xyxy_norm
    if bbox is not None and bbox_remap is not None:
        bbox = bbox_remap(bbox)
        if bbox is None:
            logger.warning(
                "event=candidate_bbox_remap_failed track_id=%s 撤掉 bbox"
                "（region_ok 本应已挡住，两处判定分裂）",
                cand.track_id,
            )
    if bbox is not None:
        x1, y1, x2, y2 = bbox
        parts.append(f"bbox=({x1}, {y1}, {x2}, {y2})")
    # (tier_c 污染修复): face_visible 是系统几何关联得出的确定性事实
    # (非 omni 判断), 引导 omni 在无脸时压低置信。None = 未传入 face_dets, 不渲染。
    if cand.face_visible is not None:
        parts.append(f"face_visible={'true' if cand.face_visible else 'false'}")
    return ", ".join(parts)


def _jpeg_block(jpeg_bytes: bytes) -> dict:
    """把 jpeg bytes 包装成 OpenAI image_url 块（fused user content 用）。

    Raises:
        ValueError: jpeg_bytes 为 None / 空 / size < _MIN_JPEG_BYTES。调用方应
            catch 此异常并 skip 该图块, 防"非 None 但实际损坏" 的 bytes 入 payload
            触发 omni 服务端 400 Multimodal data is corrupted。
    """
    if not jpeg_bytes or len(jpeg_bytes) < _MIN_JPEG_BYTES:
        raise ValueError(
            f"jpeg bytes too short ({len(jpeg_bytes) if jpeg_bytes else 0} bytes), "
            f"min {_MIN_JPEG_BYTES}"
        )
    data = base64.b64encode(jpeg_bytes).decode()
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/jpeg;base64,{data}"},
    }


def _png_block(png_bytes: bytes) -> dict:
    """把 png bytes 包装成 OpenAI image_url 块（fused user content 用，无损画质）。

    Raises:
        ValueError: png_bytes 为 None / 空 / size < _MIN_JPEG_BYTES。同 ``_jpeg_block``
            的 size gate，防"非 None 但实际损坏" 的 bytes 入 payload 触发 omni
            服务端 400 Multimodal data is corrupted。
    """
    if not png_bytes or len(png_bytes) < _MIN_JPEG_BYTES:
        raise ValueError(
            f"png bytes too short ({len(png_bytes) if png_bytes else 0} bytes), "
            f"min {_MIN_JPEG_BYTES}"
        )
    data = base64.b64encode(png_bytes).decode()
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{data}"},
    }


def _resolve_person_body_jpg(
    samples: "GallerySamples",
    cfg: FusedPromptConfig,
) -> bytes | None:
    """分层兜底拿单 person 的 body composite（png 无损字节；函数名 _jpg 为历史叫法）：

    1) 预编码 ``body_composite_jpeg``（library 带 L1+L2 缓存的快路径，现存 png 字节）
    2) 整批 crops hstack + png 现拼（``build_body_composite_png``）
    3) 逐张试：单张 crop 各自 encode 一次，过滤掉损坏的那些再整体拼一次

    任一层成功即返回。全部失败返回 None —— 调用方据此触发"整 gallery 放弃"。

    NOTE: omni 主路径(``_build_fused_user_content``)调用方走的 ``GallerySamples``
    来自 ``library.get_gallery_composites_for_omni`` 新出口,只填 ``body_composite_jpeg``
    不填 ``body_crops``,且 library 出口已过滤掉 ``body_composite_jpeg=None`` 的 person。
    所以新主路径下永远在层 1 命中,层 2/3 实际是 dead code。**层 2/3 保留是为了适配
    老 ``library.get_gallery_for_omni`` 出口**(填 ``body_crops`` 不填 jpeg)的调用方,
    例如离线分析脚本。未来若彻底废弃老出口,可一并清理层 2/3。
    """
    if samples.body_composite_jpeg:
        return samples.body_composite_jpeg
    if not samples.body_crops:
        return None
    try:
        jpg = build_body_composite_png(
            samples.body_crops,
            height=cfg.gallery_body_height,
        )
        if jpg:
            return jpg
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "event=fused_body_compose_fail person_id=%s name=%r 整批现拼失败：%s；"
            "回退到逐张兜底",
            samples.person_id, samples.name, e,
        )
    # 层 3：逐张过滤损坏 crop，再整体拼一次
    usable: list[NDArray[np.uint8]] = []
    for idx, crop in enumerate(samples.body_crops):
        if crop is None or crop.size == 0:
            continue
        try:
            single = build_body_composite_png(
                [crop],
                height=cfg.gallery_body_height,
            )
            if single:
                usable.append(crop)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "event=fused_body_crop_skip person_id=%s name=%r idx=%d 单张编码失败：%s",
                samples.person_id, samples.name, idx, e,
            )
    if not usable:
        return None
    try:
        return build_body_composite_png(
            usable,
            height=cfg.gallery_body_height,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "event=fused_body_compose_fail person_id=%s name=%r 兜底拼接仍失败：%s",
            samples.person_id, samples.name, e,
        )
        return None


def _resolve_person_face_jpg(
    samples: "GallerySamples",
    cfg: FusedPromptConfig,
) -> bytes | None:
    """同 ``_resolve_person_body_jpg`` 的分层兜底，但 face 是 nice-to-have：
    单 person face 全失败仅返回 None，**不**触发整 gallery 放弃（调用方据此跳过该
    person 的 face 段、其它人 face 仍正常渲染）。

    NOTE: 层 2/3 主路径 dead 同 ``_resolve_person_body_jpg`` 的 NOTE,仅适配老
    ``library.get_gallery_for_omni`` 出口。
    """
    if samples.face_composite_jpeg:
        return samples.face_composite_jpeg
    if not samples.face_crops:
        return None
    try:
        jpg = build_face_composite_png(
            samples.face_crops,
            height=cfg.gallery_face_height,
        )
        if jpg:
            return jpg
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "event=fused_face_compose_fail person_id=%s name=%r 整批现拼失败：%s；"
            "回退到逐张兜底",
            samples.person_id, samples.name, e,
        )
    usable: list[NDArray[np.uint8]] = []
    for idx, crop in enumerate(samples.face_crops):
        if crop is None or crop.size == 0:
            continue
        try:
            single = build_face_composite_png(
                [crop],
                height=cfg.gallery_face_height,
            )
            if single:
                usable.append(crop)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "event=fused_face_crop_skip person_id=%s name=%r idx=%d 单张编码失败：%s",
                samples.person_id, samples.name, idx, e,
            )
    if not usable:
        return None
    try:
        return build_face_composite_png(
            usable,
            height=cfg.gallery_face_height,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "event=fused_face_compose_fail person_id=%s name=%r 兜底拼接仍失败：%s",
            samples.person_id, samples.name, e,
        )
        return None


# =============================================================================
# Video encoding (frames + audio → mp4)
# =============================================================================

_VIDEO_SHORT_EDGE = 512  # fallback; runtime value from settings.yaml / config.json via _get_video_short_edge()
_OMNI_IMAGE_JPEG_QUALITY = 95


@dataclass(frozen=True)
class PreparedVisualFrames:
    frames: tuple[NDArray[np.uint8], ...]
    width: int
    height: int
    fps: int
    duration_s: float = 0.0  # 采集窗口时长(秒); 0 = 未知

    @property
    def frame_count(self) -> int:
        return len(self.frames)

    @property
    def sampling_fps(self) -> float:
        """实际采样率 = 帧数 / 窗口时长。

        ``fps`` 是**配置**下的源帧率反推出的有效帧率(``round(src_fps/step)``), 与实际
        投递率不符时(相机按 18fps 送、配置写 3fps)会偏小一个量级: 那种窗口下 ``fps``
        说 1fps 而真实间隔是 0.17s。这里的帧数是本窗口实际送出的帧, 时长是窗口自身的
        时长, 两者相除得的采样率不依赖配置。时长未知时退回 ``fps``。
        """
        if self.duration_s > 0:
            return self.frame_count / self.duration_s
        return float(self.fps)


def _window_duration_s(frame_info: object) -> float:
    """由 packet.frame_info 的起止时刻(ms)换算出窗口时长(秒)。

    缺失/倒挂/类型不符时返回 0, 调用方退回配置帧率 —— 只影响 prompt 措辞, 不值得为
    一个坏 packet 打断整轮推理。
    """
    start = getattr(frame_info, "start_timestamp", 0)
    end = getattr(frame_info, "end_timestamp", 0)
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return 0.0
    span_ms = end - start
    return span_ms / 1000.0 if span_ms > 0 else 0.0


@dataclass(frozen=True)
class EncodedImageFrame:
    data: bytes
    sequence_index: int
    is_last: bool


def _audio_only_media_info(sample_rate: int) -> LocalMediaInfo:
    return LocalMediaInfo(
        video_width=0, video_height=0, fps=0, frame_count=0,
        has_audio=True, audio_sample_rate=sample_rate,
    )


def _record_panorama_mode(*, smart_crop_enabled: bool) -> None:
    from miloco.perception.flow_context import record_smart_crop

    record_smart_crop(
        region=None,
        applied=False,
        enabled=smart_crop_enabled,
    )


def _get_video_short_edge() -> int:
    try:
        from miloco.config import get_settings
        return get_settings().perception.engine.get("input", {}).get("video_short_edge", _VIDEO_SHORT_EDGE)
    except Exception:
        return _VIDEO_SHORT_EDGE
_CROP_SIZE = (512, 512)

# 多模态 payload sanity check 下限 — 防"非 None 但实际损坏"的 bytes 入 payload
# 触发 omni 服务端 400 Multimodal data is corrupted。truthy check 只拦 None / b"",
# 拦不住 "header 半截截断" 这种 size 异常小的坏数据。
# - JPEG SOI/EOI + 一个最小 baseline frame ~ 数百字节, < 100 几乎必坏
# - mp4 ftyp box + moov + mdat 最小空 mp4 ~ 几 KB, base64 后 < 1000 基本不可能合法
_MIN_JPEG_BYTES = 100
_MIN_VIDEO_B64_LEN = 1000
# m4a ftyp + moov + mdat 最小容器 ~ 几百字节, base64 后 < 500 几乎不可能合法。
# 跟 video/image 对称的 size gate, 防 PyAV/编码异常情况下产出"非空但极短损坏"
# 的 b64 串入 payload 让 omni 服务端 400 Multimodal data is corrupted。
_MIN_AUDIO_B64_LEN = 500

# 总开关：False 时所有窗口都走 video route（等价于本 route 上线前的行为）。
# 用于一键回滚 / A/B 对比 / 上游不兼容时的应急关闭。
#
# ⚠️ 置 False 会让「零帧 + 音频过闸」的包被拉回 video route，而无帧时不加 video 块 →
# 退化成纯文本问模型场景。真要回滚，需连带把 gate 的 hold_opens_window 收紧成
# 「无帧一律不建 packet」。
_AUDIO_ONLY_ENABLED = True


def _packet_audio_included(ep: IdentityPacket) -> bool:
    """该 packet 的音频是否会被合成进 mp4：audio gate 通过即带（trigger=None 视为通过，
    兼容主动查询 / 旧路径）。speeches / env_sounds 字段的取舍与此一致——没喂音频就别问。"""
    trig = ep.trigger
    return trig is None or trig.audio_active


def _batch_video_has_audio(packets: list[IdentityPacket]) -> bool:
    """video 路由最终合进 mp4 的音频是否存在。

    与 ``_encode_batch_video`` 选设备口径一致（首个有 frames 的 device），据该 device 的
    audio gate 结果判定。用于给 SceneDescriptor.has_audio 赋值，使 schema 是否含
    speeches / env_sounds 与"实际有没有发音频"严格对齐。
    """
    for ep in packets:
        if ep.all_frames:
            return _packet_audio_included(ep)
    return False


def _packet_has_speech(ep: IdentityPacket) -> bool:
    """该 packet 的 VAD 是否判出有真人声（trigger=None 视为有，兼容主动查询 / 旧路径）。
    用于 has_speech：仅决定是否带 speeches 字段，不影响 has_audio / 喂音频 / env_sounds。"""
    trig = ep.trigger
    return trig is None or trig.speech_active


def _batch_video_has_speech(packets: list[IdentityPacket]) -> bool:
    """video 路由本轮 VAD 是否判出有真人声（口径同 ``_batch_video_has_audio``）。
    用于给 SceneDescriptor.has_speech 赋值——无人声时只剥 speeches、保留 env_sounds。"""
    for ep in packets:
        if ep.all_frames:
            return _packet_has_speech(ep)
    return False


def _encode_video(
    identity_packet: IdentityPacket,
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[str | None, LocalMediaInfo | None]:
    """Encode all frames + audio into mp4 video, return ``(base64, media_info)``。"""
    frames = identity_packet.all_frames
    if not frames:
        return None, None

    audio = (
        identity_packet.audio_clip
        if _packet_audio_included(identity_packet)
        else np.empty(0, dtype=np.int16)
    )
    return _encode_video_mp4(
        frames,
        audio,
        identity_packet.sample_rate,
        fps=identity_packet.frame_info.fps,
        short_edge=short_edge,
    )


def _encode_target_wh(w0: int, h0: int, short_edge: int) -> tuple[int, int]:
    """``_encode_video_mp4`` 编出来的像素网格,单独抽出来供 crop 上限复用。

    crop 的逐轴上限要跟「同档全景画面」比,那个画面就是本函数在原生帧上的结果 ——
    两处必须逐像素一致(含 //2*2 偶数对齐),所以共用一份实现而不是各算一遍。

    ``short_edge`` 是目标框的高度，宽度为 2×（默认 512 → 1024×512）。输出按
    宽高比缩放进这个框，至少一条边贴住框边，且不超过框。上游
    ``digital_zoom_output_short_edge`` 默认跟随同一值，让这里通常无重采样。
    """
    target_w = short_edge * 2
    target_h = short_edge
    scale = min(target_w / w0, target_h / h0)
    return int(w0 * scale) // 2 * 2, int(h0 * scale) // 2 * 2


def _prepare_omni_visual_frames(
    frames: list[NDArray[np.uint8]],
    *,
    fps: int,
    short_edge: int,
    duration_s: float = 0.0,
    target_wh: tuple[int, int] | None = None,
) -> PreparedVisualFrames | None:
    """Create the canonical BGR frame sequence shared by video/image modes."""
    # 内存取舍(相对 #574 的 lazy resize): 本函数把整窗缩放帧物化成一份 list —— 图片路
    # 需要 frame_count/尺寸预先生成序列说明并逐帧编 JPEG, 而 video/image 共用同一份
    # canonical 帧是本设计的 A/B 对照不变量, 故视频路不再边编边缩(上游 #574 的
    # _resize_video_frames 流式生成器与其守护测试 test_video_resize_is_lazy_... 随之
    # 移除)。量级: omni 帧已下采至 window_size × omni_fps(默认 ≈4 帧), 瞬态额外内存 =
    # 帧数 × target_w × target_h × 3(默认 512 档 ≈ 数 MB; omni_fps=3 + 1080 档 ≈ 数十 MB)。
    # 即"请求字节不变"成立, 但"内存行为不变"不成立 —— 这是有意的取舍。
    from miloco.perception.flow_context import record_media_transform

    if not frames:
        return None
    first = frames[0]
    if first.ndim != 3 or first.shape[2] != 3 or first.size == 0:
        raise ValueError("invalid omni visual frame at index 0")
    h0, w0 = first.shape[:2]
    target_w, target_h = (
        target_wh
        if target_wh is not None
        else _encode_target_wh(w0, h0, short_edge)
    )
    if target_w <= 0 or target_h <= 0:
        raise ValueError(f"invalid omni target size: {target_w}x{target_h}")
    # 全景按 2*short_edge × short_edge 目标框；Smart Crop 传入逐轴贴住全景的
    # 显式 target_wh，两者都按目标网格决定插值核。
    scale = max(target_w / w0, target_h / h0)
    interp = cv2.INTER_LANCZOS4 if scale > 1.0 else cv2.INTER_AREA
    prepared: list[NDArray[np.uint8]] = []
    for index, frame in enumerate(frames):
        if frame.ndim != 3 or frame.shape[2] != 3 or frame.size == 0:
            raise ValueError(f"invalid omni visual frame at index {index}")
        prepared.append(
            cv2.resize(frame, (target_w, target_h), interpolation=interp)
        )
    # 变换遥测挂在 video/image 共用的这一步:逐像素相同的 canonical 帧出自此处,
    # 记录最终网格尺寸与帧数,两种模式都走到(原先只在视频 resize 旁路记录)。
    record_media_transform(
        width=target_w,
        height=target_h,
        frame_count=len(prepared),
    )
    return PreparedVisualFrames(
        frames=tuple(prepared),
        width=target_w,
        height=target_h,
        fps=fps,
        duration_s=duration_s,
    )


def _encode_image_frames(
    prepared: PreparedVisualFrames,
) -> list[EncodedImageFrame]:
    from miloco.perception.snapshot_context import push_image_frames

    encoded: list[EncodedImageFrame] = []
    last_index = prepared.frame_count - 1
    for index, frame in enumerate(prepared.frames):
        ok, buffer = cv2.imencode(
            ".jpg",
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, _OMNI_IMAGE_JPEG_QUALITY],
        )
        if not ok:
            raise ValueError(f"failed to encode omni image frame {index}")
        data = buffer.tobytes()
        if len(data) < _MIN_JPEG_BYTES:
            raise ValueError(f"encoded omni image frame {index} is too short")
        encoded.append(
            EncodedImageFrame(
                data=data,
                sequence_index=index,
                is_last=index == last_index,
            )
        )
    push_image_frames([frame.data for frame in encoded])
    return encoded


def _encode_video_mp4(
    frames: list[NDArray[np.uint8]],
    audio_clip: NDArray[np.int16],
    sample_rate: int,
    fps: int,
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[str | None, LocalMediaInfo | None]:
    prepared = _prepare_omni_visual_frames(
        frames,
        fps=fps,
        short_edge=short_edge,
    )
    if prepared is None:
        return None, None
    return _encode_prepared_video_mp4(prepared, audio_clip, sample_rate)


def _encode_prepared_video_mp4(
    prepared: PreparedVisualFrames,
    audio_clip: NDArray[np.int16],
    sample_rate: int,
) -> tuple[str | None, LocalMediaInfo | None]:
    """Encode BGR frames + PCM audio into mp4 using PyAV.

    Returns ``(base64_str, media_info)``。

    Uses a temp file because mp4 container requires seekable output.

    在 read mp4 bytes 之后,调 push_clip_bytes(mp4_bytes) 把字节旁路给
    meaningful_events 复用 — 字节级 = omni 上传的 mp4(零重编).若 ContextVar
    `event_artifacts_scope` 在当前 task 中激活,artifacts.clips 会被填上
    {device_id: (bytes, kind)};scope 未激活时 push 静默 no-op.
    对齐 "clip ≡ omni 看到的字节" 设计原则.
    """
    import os
    import tempfile

    from miloco.perception.snapshot_context import push_clip_bytes

    frames = prepared.frames
    fps = prepared.fps
    target_w = prepared.width
    target_h = prepared.height

    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        container = av.open(tmp_path, "w")

        v_stream = container.add_stream("h264", rate=fps)
        v_stream.width = target_w
        v_stream.height = target_h
        v_stream.pix_fmt = "yuv420p"
        # 单线程理由见 ENCODE_THREADS 定义处。omni 这条在感知窗口关键路径上(编完的
        # base64 接着送模型),单线程代价仍可忽略:单窗只有 omni_fps×window_size≈4 帧、
        # 最长边 512,编码耗时远小于后续 omni 调用的秒级往返,不吃窗口预算。
        v_stream.thread_count = ENCODE_THREADS

        # Audio stream (if enough samples for AAC)
        _AAC_FRAME_SIZE = 1024
        has_audio = audio_clip is not None and audio_clip.size >= _AAC_FRAME_SIZE
        if has_audio:
            # Pad audio with silence to match video duration to avoid corrupt mp4
            video_duration_samples = int(len(frames) / fps * sample_rate)
            if audio_clip.size < video_duration_samples:
                audio_clip = np.pad(audio_clip, (0, video_duration_samples - audio_clip.size))
            a_stream = container.add_stream("aac", rate=sample_rate)
            a_stream.layout = "mono"

        for frame_data in frames:
            frame = av.VideoFrame.from_ndarray(frame_data, format="bgr24")
            for packet in v_stream.encode(frame):
                container.mux(packet)
        for packet in v_stream.encode():
            container.mux(packet)

        # Encode audio
        if has_audio:
            pts = 0
            for i in range(0, audio_clip.size, _AAC_FRAME_SIZE):
                chunk = audio_clip[i : i + _AAC_FRAME_SIZE]
                if chunk.size < _AAC_FRAME_SIZE:
                    chunk = np.pad(chunk, (0, _AAC_FRAME_SIZE - chunk.size))
                audio_frame = av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="s16", layout="mono")
                audio_frame.sample_rate = sample_rate
                audio_frame.pts = pts
                pts += _AAC_FRAME_SIZE
                for packet in a_stream.encode(audio_frame):
                    container.mux(packet)
            for packet in a_stream.encode():
                container.mux(packet)

        container.close()

        with open(tmp_path, "rb") as f:
            mp4_bytes = f.read()
        push_clip_bytes(mp4_bytes, "mp4")
        media_info = LocalMediaInfo(
            video_width=target_w,
            video_height=target_h,
            fps=fps,
            frame_count=len(frames),
            has_audio=has_audio,
            audio_sample_rate=sample_rate if has_audio else 0,
        )
        from miloco.perception.flow_context import record_encoded_media

        record_encoded_media(media_info)
        return base64.b64encode(mp4_bytes).decode(), media_info
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# =============================================================================
# Crop encoding (tracker crop images)
# =============================================================================


def _letterbox_square(
    image: NDArray[np.uint8], size: int, fill: int = 114
) -> NDArray[np.uint8]:
    """等比缩放使最长边 = size，空余填灰（114），避免固定方形输入把 crop 拉伸变形。"""
    h, w = int(image.shape[0]), int(image.shape[1])
    if h <= 0 or w <= 0:
        return image
    scale = min(size / w, size / h)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LANCZOS4
    resized = cv2.resize(image, (new_w, new_h), interpolation=interp)
    canvas = np.full((size, size, 3), fill, dtype=np.uint8)
    x0 = (size - new_w) // 2
    y0 = (size - new_h) // 2
    canvas[y0 : y0 + new_h, x0 : x0 + new_w] = resized
    return canvas


def _encode_crops(edge_packet: IdentityPacket) -> list[dict[str, str]]:
    """Encode tracker crop images (not panoramic — video already has full scene)."""
    crops: list[dict[str, str]] = []
    for frame in edge_packet.frames:
        for crop in frame.crops:
            resized_crop = _letterbox_square(crop.image, _CROP_SIZE[0])
            _, crop_png = cv2.imencode(".png", resized_crop)
            crops.append({"data": base64.b64encode(crop_png.tobytes()).decode(), "media_type": "image/png"})
    return crops


# =============================================================================
# Batch video/crop helpers
# =============================================================================


def _is_audio_only(packets: list[IdentityPacket]) -> bool:
    """所有 packet 都满足 audio_active=True 且 visual_changed=False 且 hold=False。

    batch 场景任一 device visual_changed=True → 整 batch 走全多模态（保守，避免
    同次调用 prompt schema 不一致）。trigger 为 None 时视为非 audio-only（兼容旧路径）。
    总开关 _AUDIO_ONLY_ENABLED=False 时直接返回 False，等价回滚。
    Hold 短路:trigger.hold=True 表示 visual 在滞回期内且本窗有帧,不降级到 audio-only。
    零帧窗口 trigger.hold 恒 False,「零帧 + 音频过闸」因此落到 audio 路由 —— 拉回 video
    路由会因无帧不加 video 块,退化成纯文本问模型场景。
    """
    if not _AUDIO_ONLY_ENABLED:
        return False
    if not packets:
        return False
    return all(
        p.trigger is not None
        and p.trigger.audio_active
        and not p.trigger.visual_changed
        and not p.trigger.hold
        for p in packets
    )


def _resolve_route(packets: list[IdentityPacket]) -> RouteType:
    """决定本次调用走 video route 还是 audio route。

    - audio：所有 packet 都满足 audio_active=True 且 visual_changed=False
    - video：其他所有情况（含 batch 混合、trigger=None 兼容旧路径）
    """
    return "audio" if _is_audio_only(packets) else "video"


def _encode_audio_m4a(
    audio_clip: NDArray[np.int16],
    sample_rate: int,
    *,
    artifact_target: Literal["clip", "image"] = "clip",
) -> str | None:
    """audio route 专用：真 m4a 容器（ftyp = "M4A "）+ AAC LC 编码。

    用 ffmpeg 的 ipod muxer 而非默认 mp4 muxer —— mp4 muxer 写出来 ftyp =
    isom/mp42，被 MiMo 后端容器 sniff 拒掉（"invalid audio format"）；
    ipod muxer 强制 ftyp = M4A，是 m4a 标准要求的 brand。

    在 read 字节之后,调 push_clip_bytes 把 m4a 字节旁路给 meaningful_events 复用
    (跟 _encode_video_mp4 对称,UI 端用同一个 <video> 控件播放;m4a 容器虽然只
    有音频,HTML5 <video> 也能 render audio-only track).

    返回 None 有两种情况: 采样不足一个 AAC 帧(编不出来), 或编出来的 b64 短于
    _MIN_AUDIO_B64_LEN(编码异常产出的损坏容器, 见该常量的说明)。两种都不落盘。
    """
    import os
    import tempfile

    from miloco.perception.flow_context import record_audio_only_start
    from miloco.perception.snapshot_context import push_clip_bytes, push_image_audio

    record_audio_only_start()

    _AAC_FRAME_SIZE = 1024
    if audio_clip is None or audio_clip.size < _AAC_FRAME_SIZE:
        return None

    with tempfile.NamedTemporaryFile(suffix=".m4a", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        container = av.open(tmp_path, "w", format="ipod")
        a_stream = container.add_stream("aac", rate=sample_rate)
        a_stream.layout = "mono"

        pts = 0
        for i in range(0, audio_clip.size, _AAC_FRAME_SIZE):
            chunk = audio_clip[i : i + _AAC_FRAME_SIZE]
            if chunk.size < _AAC_FRAME_SIZE:
                chunk = np.pad(chunk, (0, _AAC_FRAME_SIZE - chunk.size))
            audio_frame = av.AudioFrame.from_ndarray(
                chunk.reshape(1, -1), format="s16", layout="mono"
            )
            audio_frame.sample_rate = sample_rate
            audio_frame.pts = pts
            pts += _AAC_FRAME_SIZE
            for packet in a_stream.encode(audio_frame):
                container.mux(packet)
        for packet in a_stream.encode():
            container.mux(packet)

        container.close()

        with open(tmp_path, "rb") as f:
            m4a_bytes = f.read()
        b64 = base64.b64encode(m4a_bytes).decode()
        # 尺寸闸收口在这里而不是各调用点: 图片模式的三个附加点(非 fused query /
        # fused image / 非 fused image)与 audio route 共用本函数, 闸放在 push 之前
        # 才能保证「落盘产物 = 实际请求」—— 不达标的音频既不进 payload 也不落盘,
        # 不会留下模型没听过的回放数据。
        if len(b64) < _MIN_AUDIO_B64_LEN:
            logger.warning(
                "event=audio_m4a_too_short size=%d (< %d), 丢弃该音频(不入 payload / 不落盘)",
                len(b64),
                _MIN_AUDIO_B64_LEN,
            )
            return None
        # 旁路把 audio-only 的 m4a 字节 push 给 meaningful_events 复用(零重编)
        if artifact_target == "image":
            push_image_audio(m4a_bytes)
        else:
            push_clip_bytes(m4a_bytes, "m4a")
        from miloco.perception.flow_context import record_encoded_media

        record_encoded_media(
            _audio_only_media_info(sample_rate),
            audio_only=True,
        )
        return b64
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _encode_audio_only_mp4(
    audio_clip: NDArray[np.int16],
    sample_rate: int,
) -> str | None:
    return _encode_audio_m4a(audio_clip, sample_rate, artifact_target="clip")


def _encode_batch_video(
    edge_packets: list[IdentityPacket],
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[str | None, LocalMediaInfo | None]:
    """Encode video from the first device that has frames.

    audio route 由 _build_payload 短路，不会进入本函数。
    返回 ``(base64_str, media_info)``。
    """
    b64, media_info, _ = _encode_batch_video_with_source(edge_packets, short_edge)
    return b64, media_info


def _encode_batch_video_with_source(
    edge_packets: list[IdentityPacket],
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[str | None, LocalMediaInfo | None, int | None]:
    """返回实际编码设备的索引，让查询定位线索与视频共用来源。"""
    for index, ep in enumerate(edge_packets):
        b64, media_info = _encode_video(ep, short_edge=short_edge)
        if b64 is not None:
            return b64, media_info, index
    return None, None, None


def _encode_images(
    identity_packet: IdentityPacket,
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[list[EncodedImageFrame], PreparedVisualFrames | None]:
    prepared = _prepare_omni_visual_frames(
        identity_packet.all_frames,
        fps=identity_packet.frame_info.fps,
        short_edge=short_edge,
        duration_s=_window_duration_s(identity_packet.frame_info),
    )
    if prepared is None:
        return [], None
    return _encode_image_frames(prepared), prepared


def _encode_batch_images(
    edge_packets: list[IdentityPacket],
    short_edge: int = _VIDEO_SHORT_EDGE,
) -> tuple[list[EncodedImageFrame], PreparedVisualFrames | None, IdentityPacket | None]:
    for packet in edge_packets:
        if not packet.all_frames:
            continue
        frames, prepared = _encode_images(packet, short_edge=short_edge)
        return frames, prepared, packet
    return [], None, None


def _encode_batch_crops(edge_packets: list[IdentityPacket]) -> list[dict[str, str]]:
    crops: list[dict[str, str]] = []
    for ep in edge_packets:
        crops.extend(_encode_crops(ep))
    return crops


# =============================================================================
# 自适应分辨率(Smart Crop): 推理前定向裁切活动区域 → crop 视频 + 全景参考帧
# =============================================================================
#
# 全链分辨率的来源与转换 —— 读本节前先过这张表,免得把中途某一档当成"源分辨率"。
# 每条都已对着当前代码核过,行号随代码漂移,按符号名找。
#
# ① 相机拍摄分辨率:本仓库**完全不参与**,也没有任何配置项表达它。
# ② 拉流档位:miot/client.py 的 `camera_instance.start_async(...)` 现在按配置
#    `perception.engine.input.camera_video_quality`(默认 high)传 qualities
#    (枚举只有 LOW=1 / HIGH=3,见 miot 包 types.py)。HIGH=主码流、LOW=子码流;
#    主码流像素由相机固件/机型决定(5 Pro 实测 3840x2160),改配置后需重启后端。
# ③ 解码:SDK decoder.py 只做 `frame.to_ndarray(format="bgr24")`,不缩放;
#    但感知入口 camera_adapter._on_decoded_video 会先做数码变焦裁切,再缩放到
#    `perception.engine.input.digital_zoom_output_short_edge`(默认 0=跟随
#    video_short_edge),
#    之后才放进 sync buffer —— 高分辨率主码流不会在缓冲/管线里长期驻留。
#    因此 packet.all_frames 是**裁切缩放后**的帧,是全链唯一的"源";任何消费者都
#    不得原地改它。
# ④ 中途消费者各自缩放,互不影响、也不回写 all_frames:
#    - 视觉门 gate/visual_gate.py `_preprocess` → 448x448 灰度(只用来算帧差比例)
#    - 人形检测 tracker/detector.py `preprocess` → 等比缩到 **ONNX 自带的 416x416**
#      + letterbox 填 114;postprocess 按 scale/pad 还原,故 last_detections、由它逐帧
#      累积的 main_det_boxes、以及 box_info 都是**原生像素坐标**(crop 读的是
#      main_det_boxes,因此不需要再换算)。注意 IdentityConfig.perception_input_width/
#      height(1280/720)是**死配置**:传进 RealTrackingService 存成 _input_width/
#      _input_height 后再没人读,真正决定输入尺寸的是模型的 416x416;engine/api.py
#      还把它当调试信息暴露出去,容易被读成"感知输入分辨率"。
#    - ReID tracker/human_reid.py `preprocess` → 人体 crop 缩到 ONNX 输入 shape
#    - 身份 crop 进 omni:本文件 _CROP_SIZE = (512,512)，保持比例 + 灰边 letterbox
# ⑤ omni 推理分辨率 = 目标框 `2*video_short_edge × video_short_edge`
#    (默认 512 → 1024×512):settings.yaml 默认 512、UI 档位 [360,512,768,1080]、
#    admin API 收 64..2160。输出按宽高比缩放进框,至少一条边贴住框、且不超过框。
#    上游 `digital_zoom_output_short_edge` 默认 0=跟随本值,让送入的帧已经对齐,
#    这里通常无重采样;若上游显式不同则缩放到目标框。该函数被 fused 全景 / query /
#    legacy / crop **四条路径共用**。
# ⑥ crop 分辨率(本 PR 新增):等比放大/缩小到**逐轴贴住「同档全景画面」**,即⑤那条
#    _encode_target_wh(原生帧, video_short_edge) 算出的网格,不另设预算(见
#    _maybe_encode_adaptive)。两条性质(与录制内容、与档位都无关)刻画了它:
#    - 像素开销 ≤ 同档全景画面,等号仅在区域与帧等比时取到(逐轴也不超),不存在扁长
#      区域反超的情形。
#    - 主体放大倍数 = min(帧宽/区域宽, 帧高/区域高) ≥ 1,即纯几何放大倍数,故主体像素
#      密度不低于同档全景 —— 取整后极扁区域会亏几个百分点,量级见 _maybe_encode_adaptive。
#    它**可以 > 区域原生短边**(即放大);档位高于源短边时甚至可以 > 原生帧 ——
#    因为⑤的全景本身就在放大,上限是跟那个放大后的画面比,不是跟原生帧比。
#    而同附的参考帧走 _resize_target_box、是**钳死只缩不放**的 —— 720p 源 + 1080 档、
#    区域与帧等比时 crop 视频编到 1920x1080,参考帧仍停在原生 720,两者口径不一致
#    (有意:参考帧只补裁切丢掉的全局视野、不承载坐标定位。不跟着放大是**成本**考量、
#     不是"放大无用"—— 按⑦的机制,放大它同样会抬高它分到的 token,但那份 token 花在
#     一张静态全局图上收益从未实测,不如留给 crop 视频里的主体;
#     bbox 已换算进 crop 坐标系锚视频,不读这张图)。
# ⑦ provider 端还有第二层"分辨率",按 **token** 不按像素、与①~⑥独立:MiMo adapter
#    硬编码 media_resolution="max";Gemini 读 input.media_resolution(""/low=66 tok
#    每帧、high=264);Qwen 不传、从 mp4 自读。见 omni/provider.py。
#    ⑥ 那个 +7.8pp 的收益,机制推测正落在这一层(像素网格大小 → 模型给主体分配多少
#    token,而非信息量),所以它**是 provider 相关的**,换模型/adapter 可能蒸发。

def _effective_panorama_short_edge() -> int:
    """全景视频短边 = 用户设定值;非正值兜回 512 默认。

    Smart Crop 与本值 **正交**(裁不裁看三闸相与:crop_enhance 的 enabled / user_enabled
    两个全局闸,加上该路自己的 per-camera 闸,见 _maybe_encode_adaptive;都不看这里),
    所以用户选的 768/1080 在 crop 回退全景时依然生效。非正值兜底纯属防御:admin API 已拒 <64,但历史
    config.json 可能残留过 0(早期「自适应」哨兵),0 会让 _encode_video_mp4 算出 scale=0 崩掉。
    """
    se = _get_video_short_edge()
    return _VIDEO_SHORT_EDGE if se <= 0 else se


def _resize_target_box(
    frame: NDArray[np.uint8], short_edge: int
) -> NDArray[np.uint8]:
    """等比缩小使画面不超过 2*short_edge × short_edge(只缩不放)。"""
    h, w = frame.shape[:2]
    if h <= 0 or w <= 0:
        return frame
    scale = min(1.0, (short_edge * 2) / w, short_edge / h)
    if scale >= 1.0:
        return frame
    return cv2.resize(
        frame, (max(1, int(w * scale)), max(1, int(h * scale))),
        interpolation=cv2.INTER_AREA,
    )


@dataclass
class _AdaptiveResult:
    video_b64: str
    media_info: "LocalMediaInfo | None"
    ref_image_jpeg: bytes  # 全景末帧 JPEG(不超过目标框),作场景上下文参考(帧序见下方注释)
    # crop 区域(全景像素 xyxy)与全景帧尺寸 (w, h) —— 供 prompt 层把名册 bbox 从全景
    # [0,1000] 换算进 crop 坐标系(remap_bbox_norm_to_crop),否则坐标与画面错配。
    region: tuple[int, int, int, int]
    frame_size: tuple[int, int]
    prepared_frames: PreparedVisualFrames
    crop_short_edge: int  # 目标短边


def _maybe_encode_adaptive(
    packets: list[IdentityPacket],
    *,
    region_ok: "Callable[[tuple[int, int, int, int], tuple[int, int]], bool] | None" = None,
    per_camera_enabled: bool = True,
    encode_video: bool = True,
) -> "_AdaptiveResult | None":
    """Smart Crop 开启时算 crop 区域并准备 canonical 帧。

    ``encode_video=True`` 保持现有视频路径；``False`` 只准备同一批 resized
    crop 帧，供图片路径编码。两条路径共享 crop region、帧顺序、目标尺寸和插值算法。

    返回 None = 回退全景(既有路径)。下表是 ``event=adaptive_crop_fallback`` 的**全部**
    ``reason=`` 取值。排查按 ``grep adaptive_crop_fallback`` 后看 reason,但**注意日志级别**:
    表里只有 ``per_camera_off`` 是 ``debug``,其余是 ``info`` / ``warning``,而默认
    ``log_level=info``(root logger 与 console handler 两层都按它设)。所以默认配置下
    grep **查不到** per_camera_off —— **0 命中不等于"这条路没走到"**,要确认逐机位关闭是否
    生效得先把级别调到 debug。别据 0 命中判定开关没生效。

    - ``per_camera_off``      —— per-camera 闸关。**本表唯一的 debug 级**(其余为 info /
                                 warning),默认 log_level=info 下 grep 不到,见上方说明。
                                 另注:发版级 enabled / 单机 user_enabled 两个全局闸为
                                 false 时**静默**返回 None、不打任何日志
    - ``no_frames``           —— 本窗无帧
    - ``no_activity``         —— 无检测框且无显著运动块,算不出裁切依据(空房间 / 静止画面下
                                 最常见的一条)
    - ``area_too_large``      —— 区域面积超 crop_max_area_ratio
    - ``area_too_small``      —— 区域面积不足 crop_min_area_ratio
    - ``degenerate``          —— 区域退化成零宽高
    - ``region_rejected``     —— 调用方的 ``region_ok`` 否决
    - ``crop_empty``          —— 裁切结果为空
    - ``video_too_short``     —— 编码产物过短
    - ``jpeg_too_short``      —— 参考帧 JPEG 过短
    - ``exception``           —— 兜底异常

    上面 no_frames / no_activity / area_too_large / area_too_small / degenerate 五项由
    compute_crop_region_detail 给出(no_frames 该函数也会返回,不只本函数自己打),其
    docstring 是这五项的权威处。

    ``region_ok`` 否决的**细节**另走 ``event=candidate_bbox_veto``(reason=multi_packet /
    unmappable)——**刻意不同名**,否则按单一 event 统计回退率会翻倍(见 build_fused_payload
    里 _candidate_bbox_ok 上方注释)。所以那两个 reason 用 grep adaptive_crop_fallback
    **查不到**,别把它们当本 event 的取值。

    **别在别处复制这份清单的子集** —— 要引用请指回本处,子集会让读者以为列全了。
    crop 视频与参考帧都跟随用户分辨率档,与「裁不裁」正交:crop 视频逐轴贴住同档全景画面
    (含放大),参考帧走 _resize_target_box 只缩不放 —— 口径差异见上方「全链分辨率」⑥。
    all_frames 只读不改。

    ``per_camera_enabled`` 是**机位级**闸,由调用方从 ``OmniContext.per_camera_crop_enabled``
    透传(源头是 KV CAMERA_CROP_DENY_LIST_KEY,按合成 did 逐路存、逐窗热读、默认 True)。
    裁不裁取决于该路镜头的视野,故与两个全局闸相与:门口窄视野机位可单独关掉,不牵动其它机位。

    ``region_ok(region, (w, h))`` 是调用方的区域准入校验,在**算出 region 之后、编码与
    ref.jpg/crop_meta 落盘之前**调用,返回 False 即回退全景。它必须在副作用之前:否则
    否决时盘上已留下 crop 产物,与模型实际所见的全景不一致。当前唯一用途是 fused 侧
    候选 bbox 的 all-or-nothing 换算校验(见 build_fused_payload)。
    """
    from .crop_enhance import (
        compute_crop_region_detail,
        compute_motion_blocks,
        crop_enhance_config_from_settings,
        crop_frames,
    )

    # 配置读取也在 try 内:crop_enhance 被写成非 mapping 时该函数已 fail-closed 退默认,
    # 但它仍可能因 settings 层的其它意外抛错,而本函数是推理主路径上唯一的兜底点
    # (调用方 build_fused_payload 没有 try,抛上去会被 omni.py 折成整相机 skipped)。
    try:
        cfg = crop_enhance_config_from_settings()
        smart_crop_enabled = bool(
            cfg.enabled and cfg.user_enabled and per_camera_enabled
        )
        _record_panorama_mode(smart_crop_enabled=smart_crop_enabled)
        # 三闸相与:发版级开关 AND 单机用户开关(下面这个 if) AND per-camera 开关(再下一个 if,
        # 单独判是为了打日志)。任一为 false → 回退全景路径(不裁切)。注意这不等于字节回到接本
        # 特性前 —— 全景走的 _encode_video_mp4 放大分支已换重采样核,见该函数注释。
        if not (cfg.enabled and cfg.user_enabled):
            return None
        # per-camera 闸单独判是为了能打这一行,用来确认"逐机位关闭这条路真的走到了"。
        # **降到 debug、与同函数其它 reason= 行不同级**,因为它是唯一由**用户配置**决定的回退:
        # 其它 reason 取决于画面内容(无帧 / 区域太小 / 编码失败),不会长期恒真;而机位一旦关掉
        # 就每窗必打 —— 4s 窗下约 2.2 万行/天/机位,default log_level=info 会被它灌满。
        # **带上 did**:IdentityPacket 确实没有该字段、日志器也不注入 DeviceContext,但 pipeline
        # 在调 omni 前已 set_device_context,本函数整个执行期都在该 ContextVar 作用域内 ——
        # 同函数末尾的 push_crop_meta 正是靠它取 device_id。不带 did 的话,
        # MAX_ENABLED_CAMERAS=4 路的日志交织在同一个文件里、行与行字节完全相同,这条日志自称
        # 的用途("确认这条路真的走到了")就无法完成:分不清是哪台走到了这里。取不到时退 unknown。
        if not per_camera_enabled:
            from miloco.observability.context import get_device_context

            _ctx = get_device_context()
            logger.debug(
                "event=adaptive_crop_fallback reason=per_camera_off device_id=%s",
                _ctx.device_id if _ctx else "unknown",
            )
            return None
        ep = next((p for p in packets if p.all_frames), None)  # 同 _encode_batch_video:首个有帧设备
        if ep is None:
            logger.info("event=adaptive_crop_fallback reason=no_frames")
            return None
        frames = ep.all_frames
        # 主体框取窗口内**每一抽帧**的 human/cat/dog 检测框(tracking 层累积、随 packet 透传):
        # 裁出的区域要包住窗口内出现过的一切,所以不能用 targets/box_info —— 那只有末帧一个框,
        # 且宠物永远不在其中(tracker 只对 HUMAN 建 track)。
        # motion_blocks 只算一次,既喂 compute_crop_region_detail 又用于诊断日志(免重复算 CV)。
        det_boxes = list(ep.main_det_boxes)
        motion_blocks = compute_motion_blocks(frames, cfg)
        n_det, n_motion = len(det_boxes), len(motion_blocks)
        region, reason = compute_crop_region_detail(
            det_boxes, frames, cfg, motion_blocks=motion_blocks
        )
        if region is None:
            # 灰度诊断。区域是"包住一切"的并集,所以回退时要打出并集框本身:超上限时能看出是
            # 哪一侧把它撑开(远处误检 / 大幅走动 / 运动块),否则日志只说面积不合格、查不出根因。
            # reason 取自 compute_crop_region_detail —— **不能**在这里拿并集面积反推:真正
            # 过闸的是扩展 + 最小面积放大之后的 region,其面积恒 ≥ 并集,据并集二分会把
            # 「并集已达下限、扩展后超上限」这一整段误标成 area_too_small(默认扩展比下并集
            # 面积比 ≥ 0.49/(1.8×1.6) ≈ 0.17 起就可能落进这段),
            # 而两者处置正相反:area_too_large 要查是什么撑开了并集;
            # area_too_small 是几何天花板(目标贴边、绕中心放大被 clamp 截断后仍不足下限),
            # 裁了也没有等效分辨率收益,无需处置。
            all_boxes = det_boxes + motion_blocks
            union = (
                (min(b[0] for b in all_boxes), min(b[1] for b in all_boxes),
                 max(b[2] for b in all_boxes), max(b[3] for b in all_boxes))
                if all_boxes else None
            )
            # n_det_boxes 是**框数**(逐帧累积,≈ 帧数 × 主体数),不是主体数 —— 与 n_frames
            # 一起看才有意义;旧字段名 n_det 曾是末帧主体数(0-3),别拿两版日志的数字直接比。
            logger.info(
                "event=adaptive_crop_fallback reason=%s n_det_boxes=%d n_frames=%d "
                "n_motion=%d union=%s",
                reason, n_det, len(frames), n_motion, union,
            )
            return None
        # 区域准入校验:必须在 crop/编码/落盘之前(见函数 docstring)。
        if region_ok is not None:
            fh0, fw0 = frames[0].shape[:2]
            if not region_ok(region, (fw0, fh0)):
                logger.info(
                    "event=adaptive_crop_fallback reason=region_rejected region=%s", region
                )
                return None
        cropped = crop_frames(frames, region)
        if not cropped or cropped[0].size == 0:
            logger.info("event=adaptive_crop_fallback reason=crop_empty region=%s", region)
            return None
        ch, cw = cropped[0].shape[:2]
        fh, fw = frames[0].shape[:2]
        pano_se = _effective_panorama_short_edge()
        # 区域小于目标网格时**放大**(不再只缩不放)。离线对照:720p 源下裁出区域短边中位
        # 283、够不上 360 的窗口占 57%,这批窗口原生裁切只有 +0.6pp(p=1.0),插值放大后
        # +7.8pp。机制疑在送进视觉 encoder 的像素网格尺寸决定主体分到多少 token
        # (两种插值核互比无差异 p=0.63,若靠恢复细节则更锐的核该更好)——因此它是 provider
        # 相关的,换模型/adapter 可能失效,别当成图像本身的性质。
        #
        # 尺寸口径:等比缩放到**逐轴贴住「同档全景画面」**——即同一原生帧在同一 video_short_edge
        # 档下会编出的那张网格(pano_w x pano_h,故必须复用 _encode_target_wh)。缩放比取两轴
        # 倍率的较小者,于是(下述数字来自四种源 x 四档 x 89 万种区域尺寸的穷举核对):
        # - 逐轴不超过画面:宽 <= pano_w 且 高 <= pano_h,且生效那一轴贴住画面(取整残差:间隙
        #   中位 0.22%、最坏 2.8%)。取整除而不是向上取整正是为了让这条**可证**——换成向上
        #   取整实测 21% 的组合会冲出画面。
        # - 像素开销 <= 同档全景画面,等号仅在区域与帧等比时取到:不存在扁长区域反超的情形。
        # - 主体不比同档全景更糊:理想算术下放大倍数(相对全景)= min(fw/cw, fh/ch) >= 1,即
        #   纯几何倍数,与档位无关;区域越大倍数越小,直至等于帧时退化为 1(不放大)。落到整数
        #   后被两处取整啃掉一点(cse 整除亏 <1px,按长宽比放大到长轴;//2*2 再亏 <2px),
        #   实测最差 0.957、0.89% 的组合落在 1 以下,都是输出轴只有几十像素的极扁区域。
        # 上限锚**同档全景画面**而不是原生帧:⑤的全景在 video_short_edge > 源短边时本就在放大
        # (scale 未钳 1.0),此时 crop 同样可以 > 原生帧像素,与全景保持同一口径。
        #
        # 两轴必须各夹一次、不能只夹一轴:帧 1920x1080、区域 360w x 720h、1080 档下只夹宽会
        # 编出 1920x3840(高是画面高的 3.6 倍),逐轴取 min 后回压到 540x1080。
        pano_w, pano_h = _encode_target_wh(fw, fh, pano_se)
        # 目标短边：crop 按短边缩放到 cse，scale = cse / min(cw, ch)。
        cm = min(ch, cw)
        cse = max(1, min(cm * pano_w // cw, cm * pano_h // ch))
        # _encode_target_wh 现在把参数当“目标框高度”解释；crop 的 cse 是短边
        # 标量，必须换算成显式 target_wh 再传给 canonical 帧准备，否则竖长/
        # 扁长区域会被缩到远小于全景画面。
        crop_scale = cse / max(1, cm)
        crop_w = max(1, int(cw * crop_scale)) // 2 * 2
        crop_h = max(1, int(ch * crop_scale)) // 2 * 2
        audio = (
            ep.audio_clip
            if _packet_audio_included(ep)
            else np.empty(0, dtype=np.int16)
        )
        # fps 沿用 frame_info.fps(下采样后真实帧间隔),与全景视频一致——crop 逐帧不抽帧,
        # 用独立帧率会让视频时长/音画错位(全景用的正是这个 fps)。先准备 canonical
        # 帧，再按最终表达方式编码，确保 image/video 两路看到的画面完全一致。
        prepared = _prepare_omni_visual_frames(
            cropped,
            fps=ep.frame_info.fps,
            short_edge=cse,
            target_wh=(crop_w, crop_h),
            duration_s=_window_duration_s(ep.frame_info),
        )
        if prepared is None:
            logger.info("event=adaptive_crop_fallback reason=crop_empty region=%s", region)
            return None
        video_b64 = ""
        media_info: LocalMediaInfo | None = None
        if encode_video:
            video_b64, media_info = _encode_prepared_video_mp4(
                prepared, audio, ep.sample_rate,
            )
            if not video_b64 or len(video_b64) < _MIN_VIDEO_B64_LEN:
                logger.info("event=adaptive_crop_fallback reason=video_too_short region=%s", region)
                return None
        # 参考帧取末帧:与 crop 视频的时间轴对齐(视频末帧正是这一帧的裁切结果),模型对照
        # 「全景 → 放大」时看到的是同一时刻的场景,不会被窗内位移错开。
        # 注:它**不**是 bbox 的坐标基准 —— bbox 已由 remap_bbox_norm_to_crop 换算进 crop
        # 坐标系、直接锚视频(见 build_fused_payload 的 bbox_remap)。
        # 短边跟用户分辨率档(不是硬编码 512):档位升高时全局场景上下文也该更清楚。
        ref_jpeg = encode_jpeg_bytes(_resize_target_box(frames[-1], pano_se))
        if not ref_jpeg or len(ref_jpeg) < _MIN_JPEG_BYTES:
            logger.info("event=adaptive_crop_fallback reason=jpeg_too_short region=%s", region)
            return None
        logger.info(
            "event=adaptive_crop region=%s crop_ratio=%.3f short_edge=%d upscale=%.2f "
            "n_det_boxes=%d n_frames=%d n_motion=%d",
            region,
            ((region[2] - region[0]) * (region[3] - region[1])) / (fw * fh),
            cse,
            # 灰度期要能从日志看出放大倍率的真实分布(>1 即放大)。注意它是**相对区域原生像素**
            # 的倍率 = 纯几何倍数 min(fw/cw,fh/ch) × 档位比 pano_se/源短边,所以档位低于源短边时
            # 可以 <1(缩小);要看「相对同档全景是否更清楚」得看前一项,它 >=1(取整亏损见上)。
            cse / max(1, min(ch, cw)),
            n_det, len(frames), n_motion,
        )
        # 旁路落盘:参考帧字节 + crop 元数据(坐标进 trace),供 badcase 复盘对照。
        # 图片编码失败时不能留下与实际请求不一致的 crop 产物,所以图片路径由调用方
        # 在 JPEG 编码成功后再调用同一段记录逻辑。
        if encode_video:
            from miloco.perception.snapshot_context import (
                push_crop_meta,
                push_ref_frame,
            )

            push_ref_frame(ref_jpeg)
            # short_edge 记的是**目标**短边;实际编码网格已在
            # _prepare_omni_visual_frames 中完成偶数对齐。
            push_crop_meta(region=region, frame_size=(fw, fh), short_edge=cse)
        # smart crop 已应用(region 已裁切、canonical 帧已生成),video/image 两条路
        # 都记录,遥测与实际编码行为一致。
        from miloco.perception.flow_context import record_smart_crop

        record_smart_crop(region=region, applied=True)
        return _AdaptiveResult(
            video_b64,
            media_info,
            ref_jpeg,
            region,
            (fw, fh),
            prepared,
            cse,
        )
    except Exception:  # noqa: BLE001 —— 任何失败都回退全景,不让 crop 打断推理
        # 统一 event 名(adaptive_crop_fallback),灰度期按单一 event grep 不漏异常回退
        logger.warning("event=adaptive_crop_fallback reason=exception 回退全景", exc_info=True)
        return None


# =============================================================================
# Active query user content (separate — different structure entirely)
# =============================================================================


def _build_query_user_content(
    edge_packets: list[IdentityPacket],
    query: str,
    last_caption: str | None,
    label_lookup: "dict[str, str] | None" = None,
    visual_input_mode: VisualInputMode = "video",
    *,
    video_packet_index: int | None = None,
) -> str:
    """query 路径的 user 文本。

    图片模式的措辞改写**只作用于本函数按模板生成的那几段**(检测结果/场景状态/
    音频), "当前场景参考"与"用户问题"原样拼接: 前者是上一窗模型输出的引文、后者
    是用户原话, 改写等于篡改引用 —— 用户问"视频里那个人是谁"会被改成"按时间排列
    的画面图片里那个人是谁"再送模型。fused 实时路径对用户话语(pending_speech)也
    是原样放进独立 user 消息、末尾的统一改写碰不到它, 两条路对齐。
    """
    parts: list[str] = []

    if video_packet_index is None:
        parts.append("本轮未提供有效视频，无法确认当前人员或场景。")
    for i, ep in enumerate(edge_packets):
        if len(edge_packets) > 1:
            parts.append(f"--- 设备 {i + 1} ---")
        if i != video_packet_index:
            parts.append("本轮未提供该设备视频，不据其检测结果判断当前人物。")
            continue
        parts.append("本轮视频来自此设备。")
        if not ep.targets:
            parts.append("检测定位线索：未检测到目标（不代表画面无人）")
        else:
            parts.append("检测定位线索（不代表当前有人）：")
            for t in ep.targets:
                if (
                    t.bbox_xyxy_norm is not None
                    and _is_confirmed_member_pid(t.person_id)
                    and not t.needs_omni_verify
                    and not t.suppress_as_prior
                ):
                    parts.append("已确认成员线索：" + _render_roster_entry(t, label_lookup))
                else:
                    parts.append("目标（不提供可沿用的身份标签）")
        parts.append(f"场景状态：{ep.scene_motion.value}")
        parts.append(f"音频：{ep.audio_analysis.type.value}（能量: {ep.audio_analysis.energy_level:.3f}）")
        parts.append("")

    # 历史场景参考是「引用」而非模板段:原样进 tail、不过 _adapt_visual_prompt 改写
    # (改写会把引文里的"视频"也换掉)。且沿用上游 query 护栏:历史描述对应首设备,
    # 编码选到其他设备(或无有效视频)时不借用其历史,以免旧画面替代当前判断。
    tail_parts: list[str] = []
    if last_caption and video_packet_index == 0:
        tail_parts.append(f"上一窗场景参考（仅历史，不证明本轮事实）：{last_caption}")
    tail_parts.append(f"\n用户问题：{query}")

    # 原实现是 "\n".join(parts + tail_parts) —— 这里等值展开成"改写前半段、后半段
    # 原样", video 模式下 _adapt_visual_prompt 是恒等变换, 输出逐字节不变。
    head = _adapt_visual_prompt("\n".join(parts), visual_input_mode)
    return "\n".join(([head] if parts else []) + tail_parts)


# =============================================================================
# 写 tier_c 前的 omni 1v1 同人校验(设计文档 E7)
# =============================================================================

# V12/V13 真实降质 crop 实证定稿的 prompt + confidence 语义。规则 1/2/4 是"踩坑→修复"
# 换来的(眼镜幻觉 + 略糊就拒曾让真本人 0/4); 少一条 TPR 就崩, 改动前务必回看设计文档。
_TIER_C_VERIFY_SYSTEM_PROMPT = """你需要判断 QUERY 与 GALLERY 是否为同一人。
GALLERY 是某已登记成员的多张参考(全身+人脸);QUERY 是一张待入库样本(全身+人脸,来自家用摄像头)。以人脸为主,结合体型、发型。

判据优先级:人脸五官(眼/鼻/嘴形状与间距)、脸型轮廓 > 体型 > 发型。

规则:
1. 性别:仅当确实看清且明显不同时才判为不同人;看不清/不确定性别时不要臆测,回到五官。
2. 眼镜:只有确实看清 GALLERY 或 QUERY 中至少一方戴眼镜时,才把眼镜作为线索。若没有明确看到任何一方戴眼镜,禁止提及眼镜、禁止以"眼镜差异"作判据。一方明确戴/另一方明确不戴,或镜框样式明显不同,偏向不同人。
3. 衣着颜色/款式不作强依据(会换衣服)。
4. 画质宽容:QUERY 来自家用摄像头可能偏小/偏糊。只要还能看出大致五官/脸型/体型轮廓,就基于可见信息判断并降低置信;不要仅因"略糊"就判不同人。只有完全无法辨认任何人物特征时,才 same_person=false 并注明"无法辨认"。

confidence 语义:你对本次 same_person 判断的信心(0-1)。判 true 时是"确为同一人"的信心、判 false 时是"确为不同人"的信心;二者互斥(同人信心 + 不同人信心 = 1.0)。

严格输出 JSON:{"same_person": true|false, "confidence": 0.0-1.0, "reason": "≤30字"}"""


def build_tier_c_verify_payload(
    query_body_crop: NDArray[np.uint8],
    query_face_crop: NDArray[np.uint8],
    gallery_body_crops: list[NDArray[np.uint8]],
    gallery_face_crops: list[NDArray[np.uint8]],
    *,
    height: int = 256,
    quality: int = 100,        # 历史签名保留;两图走 PNG 无损, 此值不生效(详见 docstring)
) -> dict | None:
    """构造"写 tier_c 前同人校验"(设计文档 E7)的 omni 调用 payload。

    QUERY = 本帧 body+face 合成一张;GALLERY = 该成员 tier_a body+face 合成一张。
    两侧合成都"限高不限宽"(``max_total_width=None``), 保住人脸分辨率(1v1 判别信号)。
    两图均 PNG 无损编码注入 omni;``quality`` 入参为历史签名保留, PNG 不受其影响。
    返回 None 表示图像无效(上层跳过本次校验)。
    """
    # QUERY 至少要有 body(调用方 _enqueue_tier_c_candidate 已保证 body/face 均非空,
    # 此守卫仅防未来误用传入 None/空)。hstack_to_height 会静默过滤 None 元素。
    if query_body_crop is None or query_body_crop.size == 0:
        return None
    query_img = hstack_to_height(
        [query_body_crop, query_face_crop], height, max_total_width=None,
    )
    gallery_img = hstack_to_height(
        [*gallery_body_crops, *gallery_face_crops], height, max_total_width=None,
    )
    if query_img is None or gallery_img is None:
        return None
    q_png = encode_png_bytes(query_img)
    g_png = encode_png_bytes(gallery_img)
    if not q_png or not g_png:
        return None
    return {
        "system_prompt": _TIER_C_VERIFY_SYSTEM_PROMPT,
        "user_content": "图序:第一张是 QUERY(待入库样本),第二张是 GALLERY(已登记成员参考)。",
        "crops": [
            {"media_type": "image/png", "data": base64.b64encode(q_png).decode("ascii")},
            {"media_type": "image/png", "data": base64.b64encode(g_png).decode("ascii")},
        ],
    }
