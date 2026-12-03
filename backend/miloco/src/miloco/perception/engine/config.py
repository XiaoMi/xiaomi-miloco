"""Perception Engine MVP — Configuration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

VisualInputMode = Literal["video", "image"]


def _validate_zoom_rect(rect: str, *, name: str = "digital_zoom_rect") -> None:
    """校验 ``"x,y,w,h"`` 归一化框选；空串表示不裁切，直接放行。"""
    if not rect:
        return
    parts = [p.strip() for p in rect.split(",")]
    if len(parts) != 4:
        raise ValueError(f"{name} must be 'x,y,w,h', got {rect!r}")
    try:
        rx, ry, rw, rh = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"{name} has non-numeric values: {rect!r}") from exc
    if not (
        0.0 <= rx <= 1.0
        and 0.0 <= ry <= 1.0
        and 0.0 < rw <= 1.0
        and 0.0 < rh <= 1.0
        and rx + rw <= 1.0001
        and ry + rh <= 1.0001
    ):
        raise ValueError(f"{name} out of range: {rect!r}")


@dataclass
class InputConfig:
    # 帧率旋钮集中在此(+ settings.yaml 的 perception.engine.input 块),不在代码各处散落:
    #   fps      —— 下发/pipeline 帧率 = tracker 帧率(下采后 tracker 逐帧消费全部, 无独立节流)
    #   omni_fps —— 送给 omni 的视频帧率, 独立解耦; omni 已是瓶颈(~3900ms/窗), 不随 fps 涨
    # 关系: omni 视频在 pipeline 内由 fps 帧再下采到 omni_fps(见 pipeline._downsample_for_omni)。
    fps: int = 3
    omni_fps: int = 1
    period_sec: int = 4
    audio_overlap_ms: int = (
        100  # overlap window to reduce audio truncation at boundaries
    )
    # 仅为接住 InputConfig(**engine_cfg["input"]) 的 kwargs（settings.yaml 的 engine.input
    # 默认含此键，config.json 亦可覆盖）。
    # 与 fps / omni_fps 不同：运行时真值由 _get_video_short_edge() 每帧读 settings 字典
    # （见 prompt_builder），不从此 dataclass 字段读——故改分辨率免重启。别照 fps 的先例
    # 在构造前设 config.input.video_short_edge 期望生效，那样会被静默忽略。
    video_short_edge: int = 512
    # media_resolution: 仅 Gemini 生效的「每帧视觉 token 预算」档位。""/"low" = 66 tok/帧
    # (默认、最省);"high" = 264 tok/帧(小目标/文字更清但 4× token)。mimo/qwen 忽略此字段。
    # 实测:小目标清晰度主要由输入像素分辨率(video_short_edge)决定,本档位只控每帧 token 预算,
    # 故默认 low;identity 等细节敏感场景可经 CLI 切 high。运行时由 GeminiAdapter 实时读 settings。
    media_resolution: str = ""
    omni_visual_input_mode: VisualInputMode = "video"
    # 拉流画质 / 数码变焦。运行时真值同样由感知入口(camera_adapter._on_decoded_video)
    # 每帧读 settings 字典，不从这个 dataclass 字段读；这里保留字段只为接住
    # settings.yaml / config.json 的键，避免 InputConfig(**input_cfg) 因未知键报错。
    #   camera_video_quality —— low=子码流，high=主码流(变焦需要更高像素)
    #   digital_zoom         —— 1.0=不裁切；>1 时按中心(或 x/y)裁切后缩到短边
    #   digital_zoom_output_short_edge —— 裁切后送入 sync buffer 的**目标框高度**
    #     (宽度=2×高度)；0=跟随 video_short_edge(Omni 目标框)，让上游对齐 Omni
    camera_video_quality: str = "high"
    digital_zoom: float = 1.0
    digital_zoom_x: float = 0.5
    digital_zoom_y: float = 0.5
    digital_zoom_output_short_edge: int = 0
    # 归一化框选 "x,y,w,h"（相对整帧，0-1）；非空时优先于 digital_zoom 的中心裁切。
    # 由网页框选写入，支持任意宽高比。这是全局缺省值，仅在摄像头没有独立条目时生效。
    digital_zoom_rect: str = ""
    # 按摄像头 DID 的独立框选：命中时完全覆盖全局 digital_zoom_rect 与中心变焦
    # （值为空串 = 该机位显式不裁切，不回落到全局）。网页框选按当前摄像头写入这里。
    digital_zoom_rects: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.omni_visual_input_mode not in ("video", "image"):
            raise ValueError(
                "omni_visual_input_mode must be 'video' or 'image', got "
                f"{self.omni_visual_input_mode!r}"
            )
        if self.camera_video_quality not in ("low", "high"):
            raise ValueError(
                "camera_video_quality must be 'low' or 'high', got "
                f"{self.camera_video_quality!r}"
            )
        if not 1.0 <= self.digital_zoom <= 16.0:
            raise ValueError(
                f"digital_zoom must be within 1.0-16.0, got {self.digital_zoom!r}"
            )
        for name in ("digital_zoom_x", "digital_zoom_y"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within 0.0-1.0, got {value!r}")
        if self.digital_zoom_output_short_edge != 0 and not (
            64 <= self.digital_zoom_output_short_edge <= 4096
        ):
            raise ValueError(
                "digital_zoom_output_short_edge must be 0 (follow video_short_edge) "
                f"or within 64-4096, got {self.digital_zoom_output_short_edge!r}"
            )
        _validate_zoom_rect(self.digital_zoom_rect)
        for did, rect in (self.digital_zoom_rects or {}).items():
            if not isinstance(did, str) or not did:
                raise ValueError(
                    "digital_zoom_rects keys must be non-empty camera DIDs"
                )
            if not isinstance(rect, str):
                raise ValueError(
                    f"digital_zoom_rects[{did!r}] must be a string, got {rect!r}"
                )
            _validate_zoom_rect(rect, name=f"digital_zoom_rects[{did!r}]")


@dataclass
class CropEnhanceConfig:
    """自适应分辨率(Smart Crop)配置。

    默认值来自离线评测结论(原始实验产物未入库,取值依据写在下方各字段注释里)。
    与 InputConfig 不同,本配置**不**注册进
    PerceptionConfig / _create_engine——那样会在建引擎时缓存、失去热更新;运行时由
    crop_enhance.crop_enhance_config_from_settings() 每窗口热读 settings 字典
    (perception.engine.crop_enhance),同 video_short_edge 的模式,改配置免重启。

    激活条件:enabled **且** user_enabled **且** per-camera 闸。前两个是本配置里的全局闸;
    第三个不在本配置里 —— 它按机位存在 KV(CAMERA_CROP_DENY_LIST_KEY,deny-list / 默认开),
    经 OmniContext.per_camera_crop_enabled 透传进
    omni/prompt_builder._maybe_encode_adaptive 与这两个相与(裁不裁取决于该路镜头的视野,
    故可单独关掉某个机位)。全局两闸分两个 key 不是访问控制(本地部署,用户对两个
    配置文件都有全权、拦不住),而是配置层与用途不同:
      · enabled = 发版级开关(随包默认层 settings.yaml,不由 admin API 写)——团队随包关/开
        整个能力、或线上出问题时发一版止损;false 时前端开关随之置灰。
      · user_enabled = 单机用户开关(默认值同样来自随包 yaml;拨 UI「智能裁切增强」时经
        admin API 写进 config.json 覆盖)。
    两层是**按 key 深合并**的(pydantic-settings),所以用户拨过 UI 开关、config.json 里只多
    出 user_enabled 这一个 key 时,enabled 仍继承随包 yaml —— 发版级开关对这些机器照样生效。
    但 CLI 白名单里也有这条(`miloco-cli config set perception.engine.crop_enhance.enabled`),
    它写的是 config.json:哪台机器执行过,之后就固定读 config.json 的值,发版改 yaml 对它无效。
    与 video_short_edge **正交** —— 裁不裁是本配置管,多清晰是 video_short_edge 管,
    互不作废(早期版本曾用 video_short_edge==0 哨兵表达「自适应」,会让用户选的
    768/1080 在回退全景时静默降到 512,已废弃)。
    """

    # 双闸的**产品默认值在随包 settings.yaml(两闸均已放开为 true),不在这里** —— yaml 是合并
    # 的基础层,用户 config.json 缺这一块时继承的是 yaml 的 true。这里的 False 只在连 yaml 都
    # 缺 key 时兜底(理论路径),别拿它当"默认关"的依据。
    enabled: bool = False  # 发版级开关,置 false 时用户开关也不生效
    user_enabled: bool = False  # 单机用户开关(UI「智能裁切增强」,admin API 可写)
    expand_ratio_h: float = 0.40  # crop 区域水平扩展比(适应人形竖长 + 16:9)
    expand_ratio_v: float = 0.30  # 垂直扩展比
    motion_diff_threshold: int = 40  # 帧差分二值化阈值
    motion_min_block_ratio: float = 0.005  # 运动块面积占比下限(<则丢,点状噪声)
    motion_min_fill_ratio: float = 0.20  # 紧凑度 fill_ratio 下限(<则丢,条纹噪声)
    motion_global_drift_ratio: float = 0.50  # 整帧变化占比 >此值 → 全局漂移,丢弃全部运动块
    crop_min_area_ratio: float = 0.10  # crop 面积下限(防小目标过度放大截断主体)
    crop_max_area_ratio: float = 0.49  # crop 面积上限;超过则回退全景(语义上限,见下)
    # 0.49 是「区域大到接近半个画面就没必要裁」的**语义**上限,不是像素预算 —— crop 视频没有
    # 独立的短边配置,它等比缩放到逐轴贴住**同档全景画面**(见 _maybe_encode_adaptive),故编码
    # 像素恒 <= 同档全景、等号仅在区域与帧等比时取到。像素开销由那条几何上限封住,与本值无关。
    #
    # 区域小于目标网格时**放大**(离线实测:720p 源下该情形占 57% 窗口,原生裁切 +0.6pp、
    # 放大后 +7.8pp)。
    # 注:crop 视频帧率不设独立配置——crop 逐帧裁切、不抽帧,时序与全景视频完全一致,
    # 编码必须沿用 packet.frame_info.fps(下采样后真实间隔),否则时长/音画错位。


@dataclass
class PersonCropInjectConfig:
    """单帧人像注入配置。

    能力本身见 ``omni/person_crop_inject.py``:给每个待识别 track 附一张"外观单帧"。
    与 CropEnhanceConfig 同款,**不**注册进 PerceptionConfig —— 那样会在建引擎时快照、连"下一窗
    重读"都做不到;运行时由 person_crop_inject.person_crop_inject_config_from_settings() 每窗口
    热读 settings 字典(perception.engine.person_crop_inject)。

    ⚠️ 「每窗热读」**不等于**「免重启」:get_settings() 背后是进程级 lru_cache,json/yaml 只在
    构造那一次读盘,进程内唯一清缓存的地方是 admin 配置写入路径(update_shared_config →
    reset_settings)。本能力没有 admin/UI 入口,所以手改 config.json 或 settings.yaml 不会当场
    生效。**支持的关闸方式是 CLI**(`miloco-cli config set perception.engine.person_crop_inject.enabled false`)
    —— 它写 config.json 并默认顺手重启后端,即"写盘 + 重启"后生效;带 `--no-restart` 就同样不生效。
    这与 crop_enhance 不同:那条有 UI 开关走 admin API,故它确实能热更。

    只设一个闸(不像 Smart Crop 的双闸):双闸的第二层是给 UI 开关用的,本能力没有 UI 入口,
    多一个 key 只是死配置。要止损改 settings.yaml(随包层)或 config.json(本机层,深合并覆盖)
    都能关。

    与 CropEnhanceConfig **正交**:那个改造视频本身(裁到活动区域),这个不动画面、额外附一张
    人像近景。离线评测显示两者收益不可相加(有注入时裁切不再有额外贡献),但目标态是二者同开
    —— 裁切对场景描述等其它能力的价值不在身份评测范围内。
    """

    # 产品默认值在随包 settings.yaml,不在这里 —— yaml 是合并的基础层,用户 config.json 缺这
    # 一块时继承 yaml 的 true。这里的 False 只在连 yaml 都缺 key 时兜底(理论路径),别拿它当
    # "默认关"的依据。同 CropEnhanceConfig 的惯例。
    enabled: bool = False
    # 注入图归一高度。256 是离线评测的效率前沿:往下掉得快且显著(½ 档 −3.36pp、¼ 档 −2.79pp),
    # 往上检测不到增益(原生档 +0.42pp、ns,置信区间同时含 0 与负值,而 token 要 12.5×)。
    # 增益靠的是"人像占的像素数"而非高频细节 —— 同尺寸只降清晰度到 50% 仅 −0.10pp(ns)。
    # 改这个值等于换一个未验证档位,须重跑等价性 A/B。
    crop_height: int = 256
    # 原生框高低于此值的帧不参与选帧:远处小框放大只会得到一张糊图,反而误导。
    min_bbox_height_px: int = 40


@dataclass
class GateConfig:
    check_fps: int = 1
    change_threshold: float = 0.005
    cooldown_ms: int = 1000
    audio_energy_threshold: float = 0.015
    # VAD(silero)门控 speeches 字段:音频过能量 gate 后,再用 VAD 判本窗有没有真人声。
    # 无人声 → 只从 schema 剥掉 speeches(env_sounds / 喂音频照旧),根除模型在键鼠敲击 /
    # 办公底噪上脑补"像指令的话"。纯能量分不开人声与机械瞬态噪声,故独立加 VAD 这道。
    speech_vad_enabled: bool = True
    # threshold=0.4 + min_chunks=3：在 82 幻觉 + 149 真实语音 clip 上实测 FP 4% / FN 5%
    # 的拐点(对话 peak 概率中位 0.998、键鼠噪声 0.10,分得很开)。残留 FP 由下游
    # needs_response 佐证兜底。speech_prob 进 traces.timing_detail,可据线上分布再调。
    speech_vad_threshold: float = 0.4  # 单帧人声概率阈(silero)
    speech_vad_min_speech_chunks: int = 3  # 需 >= 此数的 512 样本帧过阈才判有人声(抗单次咔哒尖峰)
    # visual 滞回时长(秒)。visual 最近通过过、距今 <= 此值时,本窗 visual
    # 不通过也强制生成 packet 并打 hold 标志。0 = 关闭。
    # 默认 90s:过长(如 6min)在画面间歇有变化的场景会持续刷新 last_visual_pass_ts、
    # hold 窗反复续命,期间纯静默窗也被拉起跑下游,浪费 omni 调用。运维侧可在
    # settings.yaml 的 perception.engine.gate.hold_duration_sec 覆盖。
    hold_duration_sec: float = 90.0


@dataclass
class IdentityConfig:
    static_displacement_threshold: float = (
        0.05  # ratio of displacement to bbox diagonal
    )
    crop_padding_ratio: float = 0.2
    static_frame_resolution: str = "high"
    dynamic_frame_resolution: str = "medium"
    tracking_service_mode: str = "mock"  # "mock" | "real" | "deep_sort"（v1.2 加 deep_sort：含 ReID 给陌生人池复用）
    tracking_service_url: str = ""
    # Real tracking service config
    perception_model_dir: str = ""  # empty = auto-detect
    perception_use_gpu: bool = False
    perception_input_width: int = 1280
    perception_input_height: int = 720


# =============================================================================
# IdentityEngineConfig —— omni 身份识别系统总配置
# =============================================================================


@dataclass
class SortConfigDC:
    """SortTracker 调参。

    ``max_age_sec`` 是真实世界秒数；SortTracker 实例化时按 fps 换算成帧数：
        max_age_frames = max_age_sec × fps
    """

    n_init: int = 1
    max_age_sec: float = 1.0  # track 丢失多久（秒）后注销
    iou_threshold: float = 0.3
    detector_conf_threshold: float = 0.5
    track_human_only: bool = True


@dataclass
class DeepSortConfigDC:
    """DeepSORT 跟踪器调参。

    与 ``SortConfigDC`` 同名字段语义对齐;额外加 fast 模式开关与 ReID 抽取频率。
    yaml 仅暴露用户可能调的 7 字段:
        - 跟踪基本:n_init/max_age_sec/iou_threshold/detector_conf_threshold/track_human_only
        - fast 模式:mode/human_reid_skip_windows

    内部走代码默认值的:max_cosine_distance(DeepSORT 标准 0.2) / reid_model_path /
    use_gpu 等部署/接口级配置;static_displacement_ratio / static_min_abs_px 等
    几何固定阈值(位移/对角线比 0.05 + 绝对位移 10px,业务无关,在 TrackerConfig
    里有默认值)。
    """

    # 跟踪基本参数(与 SortConfigDC 同名同义)
    n_init: int = 1
    max_age_sec: float = 1.0
    iou_threshold: float = 0.3
    detector_conf_threshold: float = 0.5
    track_human_only: bool = True

    # fast 模式(静止 track 跳过 ReID 推理)
    mode: str = "fast"                       # "normal" / "fast"
    human_reid_skip_windows: int = 4         # 静止 track 每 N 个 window 才抽一次 ReID


@dataclass
class StabilityConfigDC:
    """Pending State 置信度感知 commit 阈值。

    omni 单次识别可能误判，按 ``best_conf`` 决定需要几次同答才能 commit：
    高置信 1 次即落定、中/低置信各 3 次（越不确定要越多票，阈值单调不降）。
    """

    high_conf_threshold: float = 0.85
    mid_conf_threshold: float = 0.65
    low_conf_threshold: float = 0.50
    commit_threshold_high: int = 1
    commit_threshold_mid: int = 3
    commit_threshold_low: int = 3
    pending_timeout_sec: float = 60.0
    # 重审周期用**秒**标定(墙钟语义), 由 needs_omni_call 入口按 engine_fps 运行时换算成
    # frame_index 帧数(round(sec × fps))——与 max_age_sec 同款"秒标定、运行时换算", 改 fps
    # 自动跟随、墙钟周期不漂移。
    recheck_interval_sec: float = (
        30.0  # confirmed / unknown 状态下重审周期
        # 30s 盲窗的取舍: unknown 状态下太长(如 60s)会"离开回来后卡 unknown 数分钟",
        # 太短则 omni 调用频率高。同时用作 confirmed track 写库**冷却期内**的慢重审间隔。
    )
    # confirmed track 处于"攒写库资格"阶段(非冷却)的快重审间隔, 比 recheck_interval_sec 短,
    # 让"连续 N 次一致"更快凑齐。代价: 攒库阶段 omni 调用更密(仅 confirmed 且非冷却时;
    # 攒满即写并进冷却转慢, 不会持续高频)。
    recheck_interval_accumulating_sec: float = 10.0
    # 身份库(persons)为空时 unknown track 的重派慢周期（秒）。库空=没有任何成员可匹配，
    # unknown 常规 30s 重派唯一价值（等人转身/走近再匹配成员）恒为 0 → 放慢到此周期，只保留
    # 周期性给 omni 翻 no_person 的机会（静物误检的延迟纠正），不破坏"永不永久静音"不变式。
    # 只作用于 unknown；pending 不放慢（no_person 落定靠 pending 期连续投票，见 needs_omni_call）。
    # 库非空自动回落到 recheck_interval_sec。按 engine_fps 换算成帧，与其它周期同款秒标定。
    gallery_empty_recheck_sec: float = 600.0
    hysteresis_unmatched_count: int = 2
    # 时序一致性写库门 (tier_c 污染修复): 同一 person_id **连续 N 次 confirmed 重审一致**
    # 才允许写入 tier_c。把"显示用 commit"(灵敏, conf-aware 1/2/3 次) 跟"写库资格"(严格)
    # 解耦, 挡偶发高置信误判 / ID-switch 残留。严格连续: 中途 None(弃权) / 矛盾 / coasting
    # 任一打断即清 0 重攒; commit(pending→confirmed) 时也清 0, 保证攒库发生在确认之后。
    write_eligible_min_count: int = 6
    # tier_c 写库冷却: 攒满 write_eligible_min_count 写一张后进入冷却期不再晋升,
    # 冷却时长(秒) = mult × write_eligible_min_count × 快重审间隔(秒) = 2×6×10 = 120s
    # (engine 内按 engine_fps 换算成帧计冷却; 秒标定、改 fps 不漂移)。
    # 冷却期内: 慢重审验身份(矛盾仍能退回)、不写、不攒(write_eligible 冻结在 0)。
    tier_c_cooldown_mult: int = 2

    # 翻转专用 commit 阈值: 仅"由 confirmed 退回的 pending"重确认用, 比首次严防误翻。
    # 首次识别仍用上面的 commit_threshold_*(高1/中3/低3), 保高置信单票快速上名。
    flip_commit_threshold_high: int = 2
    flip_commit_threshold_mid: int = 2
    flip_commit_threshold_low: int = 3
    # 翻转黏滞: 退回 pending 后显示保持旧名的最大重审窗数; 超了仍未定则放手交还正常状态机。
    flip_sticky_max_recheck: int = 2


@dataclass
class DispatchConfigDC:
    """识别派发节流参数（避免每帧调 omni 浪费 token）。"""

    min_interval_sec: float = 5.0
    max_queries_per_call: int = 4
    stale_threshold_sec: float = 30.0
    max_retries: int = 1


@dataclass
class GalleryConfigDC:
    """omni prompt 中 gallery snapshot 渲染参数。

    每人渲染 1 张 body composite + 1 张 face composite 给 omni 做识别参考；
    人脸用于精准匹配，全身用于体型 / 衣着辅助。
    """

    body_refs_per_person: int = 3
    face_refs_per_person: int = 3
    library_root: str = "data/identity_lib"


@dataclass
class StrangerConfigDC:
    """陌生人编号策略。

    默认 false：不维持陌生人身份编号；所有未识别目标归为 ``"unknown"``。
    设 true 时启用 ``unknown_<n>`` 自增编号；仅 ``tracking=track_based`` 时合法
    （track_free 没有 track_id 持久性，无法稳定分配编号，启动会报错）。
    """

    distinguish: bool = False


@dataclass
class TierCClearConfig:
    """tier_c 闲时定期清:每晚低活跃窗口整池清空该相机 tier_c(对错都清),把污染寿命压到
    ≤1 天 + 让 tier_c 只反映"今天"的外观。清空 = 退纯 tier_a(安全态)。

    默认 ``require_absence=False``:凌晨到点**无条件清**(不判在场)。代价:若有人在场,
    其当天好样本也一并清掉,需重新累积。置 True 恢复旧"确认无人"漏斗(mtime/gate 静默 +
    live 检测收口),见 ``api._tierc_clear_tick``。
    """

    enabled: bool = True
    # False(默认):到点无条件清。True:走"确认无人"漏斗(下方三项仅此模式生效)
    require_absence: bool = False
    # 清理时间窗(本地 24h):[start_hour, end_hour) 内才评估。无条件模式在窗起点(凌晨3点)首轮即清一次。
    window_start_hour: int = 3
    window_end_hour: int = 5
    poll_interval_sec: int = 3600        # 窗内轮询间隔(60min);幂等键=日历日,同日窗每相机
                                         # 每晚至多清一次(跨午夜窗按日历日各算一次,但二次必遇
                                         # 空池前置→标记跳过,详见 api._tierc_clear_tick)
    # —— 以下三项仅 require_absence=True(确认无人模式)时生效 ——
    # 前置过滤:该相机所有 person 的 tier_c 最新写入 mtime ≥ 此秒数(近期没在写)
    pool_quiet_sec: float = 1800.0
    # 前置过滤:该相机距上次 visual gate pass ≥ 此秒数(近期画面无变化)
    gate_quiet_sec: float = 600.0
    # 收口:主动拉一帧跑检测,无 conf≥此值的人才判"确无人"(唯一能抓静止人的闸)
    detect_person_conf: float = 0.8


@dataclass
class DriftCheckConfigDC:
    """Track 身份漂移自检参数（commit 后人物交叉/交互致 track 跟错人的纠正安全网）。

    每窗对每个"已绑成员的 confirmed track"，用该 person 近期同摄 TierC body 质心
    作参考，比对 track 当前外观质心(cos)；累计 ``consecutive_windows`` 个低窗
    （``sim < threshold``；无数据窗不计不清）入嫌疑集。三档（``mode``）：

      - ``enforce`` —— 撤嫌疑集回 pending 丢回 omni 重判 + 采信复认护栏（默认）。
      - ``observe`` —— 只算 sim + 打 ``[Identity/drift]`` 日志、不撤（调试 / 抓阈值分布）。
      - ``off``     —— 完全不算、不打、不撤。

    全程 body-only、零额外推理（复用 tracker 已有 ReID 特征 + 库里已落盘 .npy）。
    """

    mode: str = "enforce"              # "off" | "observe" | "enforce"
    recency_sec: float = 900.0         # 参考样本时间窗 15min（跨天旧外观对今天不可比）
    threshold: float = 0.55            # sim < 此值视为不同人；0.55 = 该 ReID 模型区分"绝对不同人"的既定经验阈值(误撤极少)
    consecutive_windows: int = 2       # 累计 M 个低窗才入嫌疑集（无数据窗不计不清）
    min_track_emb: int = 3             # track 质心要求最少 emb 数（不足跳过，不拿噪声质心误判）


@dataclass
class NoPersonConfigDC:
    """无人误检（no_person）抑制参数。

    检测模型偶尔把静态杂物 / 家具误报成人体框 → 形成 track → 注入 omni → caption 据框
    脑补"陌生人在做某事"。omni 在 identities 里把"框内确无人"判为 ``no_person``（区别于
    ``unknown``=有人但不认识，见 ``field_registry``），本配置控制引擎侧如何消费该判定：
    连续 ``vote_threshold`` 次 no_person 才落定 ``no_person`` 状态（停派发 omni、身份不导出、
    不进陌生人池）。

    召回保护偏"少误判无人"——落定后有三重解除通道，确保任何 track 都不会被永久静音：
      1) 落定需连续 ``vote_threshold`` 票（防单次误判掉背对 / 遮挡的真人）；
      2) 框相对落定锚点明显移动 → 立即回 pending（会动的真人即时自愈，走
         ``clear_no_person_on_motion``）；
      3) 每 ``no_person_recheck_sec`` 放行一次慢重审，重审判到人即回 pending（走
         ``clear_no_person_to_pending``）。这条是最后兜底的"不永久卡死"自愈不变式，非主恢复
         通道：只为极少数"未注册真人一动不动、被连判两票误压、又不触发移动解除"的残留兜底。
         注意急性摔倒 / 倒地动作由上游动作 / 事件检测捕获、不依赖本状态，故此周期可放得很长。
    """

    enabled: bool = True
    # 连续命中 no_person 多少次才落定状态（防单次误判把背对 / 遮挡的真人误当无人）
    vote_threshold: int = 2
    # 落定后"明显移动"判据：中心位移 ≥ min_abs_px **且** ≥ ratio×bbox 对角线，两者同时满足才算移动
    motion_clear_displacement_ratio: float = 0.15
    motion_clear_min_abs_px: float = 30.0
    # 慢重审自愈周期（秒）：落定后每此秒数放行一次 omni 重审，判到人即回 pending。这是"任何状态
    # 都不会被永久卡死"的最后兜底（主恢复靠上面的移动解除 + 上游动作检测），故可放长；
    # needs_omni_call 入口按 engine_fps 换算成帧。默认 1200s(20min)，现场想更懒可调 1800/3600。
    no_person_recheck_sec: float = 1200.0

    # reject_region（P3，默认关）：把 no_person 的屏幕区域登记为"禁新建 track 区"，
    # 直到真人 track 与之明显重叠或区域 TTL 到期才失效。默认关闭——需现场验证后再开
    # （误开会挡住门口 / 座位等真人常现位置的新 track）。
    reject_region_enabled: bool = False
    reject_region_ttl_sec: float = 300.0      # 区域登记后多久自动过期失效
    reject_region_clear_iou: float = 0.3      # 真人 track 与禁区 IoU ≥ 此值即解除该禁区


@dataclass
class IdentityEngineConfig:
    """omni 身份识别系统总配置。"""

    enabled: bool = True

    # 跟踪策略：track_based 维持跨帧身份连续性；track_free 暂未实施
    tracking: str = "track_based"  # "track_based" | "track_free"
    # omni 调用方式：
    #   "fused"    —— 主调用同时输出 environments / speeches / identity_assignments
    #   "separate" —— 占位，未实施
    omni_call_mode: str = "fused"

    # 子组件
    sort: SortConfigDC = field(default_factory=SortConfigDC)
    deep_sort: DeepSortConfigDC = field(default_factory=DeepSortConfigDC)   # v1.2 新增
    stability: StabilityConfigDC = field(default_factory=StabilityConfigDC)
    dispatch: DispatchConfigDC = field(default_factory=DispatchConfigDC)
    gallery: GalleryConfigDC = field(default_factory=GalleryConfigDC)
    stranger: StrangerConfigDC = field(default_factory=StrangerConfigDC)
    tierc_clear: TierCClearConfig = field(default_factory=TierCClearConfig)
    drift_check: DriftCheckConfigDC = field(default_factory=DriftCheckConfigDC)
    no_person: NoPersonConfigDC = field(default_factory=NoPersonConfigDC)   # 无人误检抑制

    # crop / 累积
    body_crop_padding_ratio: float = 0.05
    tier_c_accumulate_on_commit: bool = True
    # 写 tier_c 前用 omni 做一次"待入库样本 vs 该成员权威库(tier_a)"的同人校验(设计文档 E7),
    # 挡非本人误判落库。默认开;也是 tier_c 回喂 gallery(C3)的前提。需配合注入 omni_config,
    # 开了却没注入则降级为仅 pHash 把关(启动打 ERROR, 不崩溃)。
    tier_c_verify_enabled: bool = True
    # 上述校验的放行门:omni 判 same_person 且 confidence >= 此值才写库。
    tier_c_verify_conf_threshold: float = 0.8

    # response 中低于此置信度的 person_id 强制视作 unknown，防 omni 幻觉
    confidence_cutoff: float = 0.5

    # 暂未启用的开关（对应功能尚未实施）
    ensemble_grounding: bool = False  # ensemble grounding 兜底
    body_attr_text: bool = False  # 人体特征文本
    alias_frequency: bool = False  # AliasFrequencyTracker（track_free 专用）


@dataclass
class OmniConfig:
    model: str = "mimo-v2.6-flash"
    api_key: str = ""  # Set via MILOCO_MODEL__OMNI__API_KEY env var or config
    base_url: str = "https://api.xiaomimimo.com/v1"
    max_completion_tokens: int = 512
    temperature: float = 0.1  # 低温更利于结构化感知判定：实测 grounded prompt 下温度越低误报/坏 JSON 越少
    top_p: float = 0.95
    timeout: float = 30.0
    stream: bool = False


@dataclass
class PerceptionConfig:
    input: InputConfig = field(default_factory=InputConfig)
    gate: GateConfig = field(default_factory=GateConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)
    omni: OmniConfig = field(default_factory=OmniConfig)
    identity_engine: IdentityEngineConfig = field(default_factory=IdentityEngineConfig)


# =============================================================================
# 配置加载 helper：dict（来自 yaml）→ 嵌套 dataclass
# =============================================================================


def identity_engine_config_from_dict(d: dict | None) -> IdentityEngineConfig:
    """把 settings.yaml 中 ``perception.engine.identity_engine`` 字典转为
    嵌套 dataclass 树。缺失字段走 dataclass 默认值，未知字段被忽略（向前兼容）。
    """
    if not d:
        return IdentityEngineConfig()

    def _filter(cls, sub: dict | None) -> dict:
        """只保留 cls 定义的字段；丢弃 yaml 里 unknown key。"""
        if not sub:
            return {}
        from dataclasses import fields

        valid_keys = {f.name for f in fields(cls)}
        return {k: v for k, v in sub.items() if k in valid_keys}

    sub_factories = {
        "sort": SortConfigDC,
        "deep_sort": DeepSortConfigDC,    # v1.2 主动注册改造 · 漏加导致 yaml 走 dict 不转 dataclass
        "stability": StabilityConfigDC,
        "dispatch": DispatchConfigDC,
        "gallery": GalleryConfigDC,
        "stranger": StrangerConfigDC,
        "tierc_clear": TierCClearConfig,
        "drift_check": DriftCheckConfigDC,
        "no_person": NoPersonConfigDC,
    }
    kwargs: dict = {}

    # 顶层 scalar 字段
    from dataclasses import fields

    top_level_keys = {f.name for f in fields(IdentityEngineConfig)}
    for k, v in d.items():
        if k in top_level_keys and k not in sub_factories:
            kwargs[k] = v

    # 嵌套子 dataclass
    for k, cls in sub_factories.items():
        kwargs[k] = cls(**_filter(cls, d.get(k)))

    return IdentityEngineConfig(**kwargs)
