import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getPerceptionConfig,
  getSchedulerConfig,
  updatePerceptionConfig,
  updateSchedulerConfig,
  type MinSuggestionUrgency,
  type OmniVisualInputMode,
  type PerceptionConfig,
  type PerceptionScheduleMode,
} from "@/api";
import { ApiError } from "@/api/client";
import { useEscClose } from "@/hooks/useEscClose";
import { toast } from "./Toast";

// PerceptionConfig 里 min_suggestion_urgency 声明为可选(老 backend 不返此字段);
// 但组件 state 需要确定值,单独拎一个具体类型的默认常量兜住:接口"可能没"、控件"永远有"。
const DEFAULT_MIN_URGENCY: MinSuggestionUrgency = "low";

// 与 backend 默认值对齐：video_short_edge / omni_fps 见 settings.yaml 的
// perception.engine.input，window_size 见 perception.collect，smart_crop_enabled 见
// perception.engine.crop_enhance.user_enabled。min_suggestion_urgency 例外——它的默认值
// 不在 yaml 里，只在 settings.py::PerceptionSettings 的 pydantic Field（照 yaml 找会找不到）。
const DEFAULTS: PerceptionConfig = {
  fast_mode: false,
  fast_window_sec: 4,
  fast_step_sec: 2,
  video_short_edge: 512,
  omni_fps: 1,
  omni_visual_input_mode: "video",
  window_size: 4,
  smart_crop_enabled: true,
  min_suggestion_urgency: DEFAULT_MIN_URGENCY,
};

const SHORT_EDGE_OPTIONS = [360, 512, 768, 1080] as const;
const FPS_OPTIONS = [1, 2, 3] as const;
const WINDOW_MIN = 2;
const WINDOW_MAX = 10;
// slider 顺序即 URGENCY_RANK,index == pydantic Literal 顺序 → 双向 O(1) 映射。
const URGENCY_LEVELS: readonly MinSuggestionUrgency[] = ["low", "medium", "high"] as const;

interface Props {
  open: boolean;
  onClose: () => void;
}

export function SettingsDrawer({ open, onClose }: Props) {
  const { t } = useTranslation();
  const [config, setConfig] = useState<PerceptionConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);

  const [videoShortEdge, setVideoShortEdge] = useState(DEFAULTS.video_short_edge);
  const [omniFps, setOmniFps] = useState(DEFAULTS.omni_fps);
  const [visualInputMode, setVisualInputMode] = useState<OmniVisualInputMode>(
    DEFAULTS.omni_visual_input_mode,
  );
  const [windowSize, setWindowSize] = useState(DEFAULTS.window_size);
  const [fastMode, setFastMode] = useState(DEFAULTS.fast_mode === true);
  const [fastWindowSec, setFastWindowSec] = useState(DEFAULTS.fast_window_sec ?? 4);
  const [fastStepSec, setFastStepSec] = useState(DEFAULTS.fast_step_sec ?? 2);
  const [perceptionScheduleMode, setPerceptionScheduleMode] =
    useState<PerceptionScheduleMode>("batch");
  // Smart Crop 用户开关。与分辨率档正交（各自独立 dirty / 各自独立生效），
  // 不是第五个分辨率档 —— crop 视频的短边本身也按所选档等比跟随。
  const [smartCrop, setSmartCrop] = useState(DEFAULTS.smart_crop_enabled === true);
  const [minUrgency, setMinUrgency] = useState<MinSuggestionUrgency>(
    DEFAULT_MIN_URGENCY,
  );

  // 内置定时任务自动管理开关（scheduler.enabled）。缺省 true = 自动管理。
  const [schedulerLoaded, setSchedulerLoaded] = useState<boolean | null>(null);
  const [schedulerEnabled, setSchedulerEnabled] = useState(true);

  useEscClose(open, onClose);

  useEffect(() => {
    if (!open) {
      setConfig(null);
      setLoading(true);
      return;
    }
    setLoading(true);
    // 抽屉靠 `if (!open) return null` 隐藏而非卸载，state 会跨「关闭→重开」保留。
    // 每次重载先把调度值复位为 null：本次读不到就稳定退回 unavailable（disable 开关），
    // 不留用上次会话的旧值，与 e107541 的「读不到就禁用」保持一致。
    setSchedulerLoaded(null);
    // 感知参数与调度开关是两个正交接口，用 allSettled 各自独立成败——
    // 任一接口出错（如版本错位）只影响自己那块，不把另一块也拖进错误态。
    Promise.allSettled([
      getPerceptionConfig().then((c) => {
        setConfig(c);
        setVideoShortEdge(c.video_short_edge);
        setOmniFps(c.omni_fps);
        setVisualInputMode(c.omni_visual_input_mode ?? "video");
        setWindowSize(c.window_size);
        setFastMode(c.fast_mode === true);
        setFastWindowSec(c.fast_window_sec ?? 4);
        setFastStepSec(c.fast_step_sec ?? 2);
        setPerceptionScheduleMode(c.schedule_mode ?? "batch");
        setSmartCrop(c.smart_crop_enabled === true);
        // 老 backend 若不返 min_suggestion_urgency 时回退到"不过滤"默认,与 backend 的
        // Literal default 对齐,不误导用户以为拿到了远端值。
        setMinUrgency(c.min_suggestion_urgency ?? DEFAULT_MIN_URGENCY);
      }),
      getSchedulerConfig().then((s) => {
        setSchedulerLoaded(s.enabled);
        setSchedulerEnabled(s.enabled);
      }),
    ])
      .then((rs) => {
        // 只有感知参数（rs[0]，核心设置）加载失败才报错；调度开关（rs[1]）失败
        // 已由 schedulerLoaded=null 优雅降级为「不可配置」（置灰 + 专属 hint），
        // 不应再弹「加载设置失败」——否则老后端(无 /scheduler-config)每次打开
        // 设置都会看到与降级体验自相矛盾的误导性红条。
        if (rs[0].status === "rejected") {
          toast(t("settings.loadFailed"), "danger");
        }
      })
      .finally(() => setLoading(false));
  }, [open, t]);

  // 发版级开关没放开时开关不可用（同 schedulerAvailable 的降级套路）：拨动不写盘，
  // 故置灰 + 换 hint，避免呈现「看着能动、实则**发版级闸**没开」的控件。
  // 老后端不返 smart_crop_available → undefined → 同样置灰。
  // 注意本抽屉只覆盖三闸里的**全局两闸**：开关既亮又可点、拨到 ON 之后，某个机位仍可能
  // 被 per-camera 闸（逐路 deny-list，`miloco-cli scope camera crop-on/crop-off` 配）
  // 单独关掉而不裁。逐机位生效态本抽屉不透出，在 /api/miot/scope/cameras 每行的
  // crop_effective。UI 暂无逐机位控件，故 hint 文案（i18n smartCropHint）刻意不提它。
  // 已知该文案本身与三闸口径不一致：它把「开启」讲成充分条件，且把回退成因说成只有
  // 「识别不到活动区域」一种——实际 _maybe_encode_adaptive 的 docstring 列了 11 项
  // reason，其中只有 per_camera_off 由**开关**决定，其余 10 项都不由任何开关决定：
  // 或由逐窗画面内容触发（无检测框且无显著运动块、区域退化、本窗无帧、产物过短），
  // 或是兜底异常。注意「面积超上限 / 不足下限」虽由画面内容触发，判据本身
  // （crop_max_area_ratio=0.49 / crop_min_area_ratio=0.10）仍是可热改的配置项——
  // 广角机位反馈「开了没效果」而日志全是 reason=area_too_large 时，抬这个阈值就是
  // 处置办法，别因为它不是「开关」就排除掉配置这条路。
  // 本 PR 不改文案：改产品措辞是产品
  // 决定，且此刻在小字里指向 CLI 会让用户去找一个界面上不存在的开关。待前端补上
  // 逐机位控件时，与该控件一并订正这行文案。
  const smartCropAvailable = config?.smart_crop_available === true;
  const perceptionScheduleAvailable = config?.schedule_available === true;
  const fastModeDirty =
    config != null && fastMode !== (config.fast_mode === true);
  const fastCfgDirty =
    config != null &&
    fastMode &&
    (fastWindowSec !== (config.fast_window_sec ?? 4) ||
      fastStepSec !== (config.fast_step_sec ?? 2));
  const perceptionScheduleDirty =
    perceptionScheduleAvailable &&
    (perceptionScheduleMode !== (config?.schedule_mode ?? "batch") ||
      perceptionScheduleMode !== (config?.schedule_effective ?? "batch"));
  const perceptionDirty =
    config != null &&
    (fastModeDirty ||
      fastCfgDirty ||
      videoShortEdge !== config.video_short_edge ||
      omniFps !== config.omni_fps ||
      (config.omni_fps_effective != null && omniFps !== config.omni_fps_effective) ||
      visualInputMode !== (config.omni_visual_input_mode ?? "video") ||
      windowSize !== config.window_size ||
      (config.window_size_effective != null && windowSize !== config.window_size_effective) ||
      perceptionScheduleDirty ||
      // 不可用时恒 false：置灰的开关不该产出待保存改动
      (smartCropAvailable && smartCrop !== (config.smart_crop_enabled === true)) ||
      minUrgency !== (config.min_suggestion_urgency ?? DEFAULT_MIN_URGENCY));
  // schedulerLoaded === null 表示这次没读到服务端值（接口缺失 / 版本错位）：
  // 此时 schedulerDirty 恒 false，拨动开关不会写盘，故置灰禁用避免呈现「看着能动、
  // 实则静默丢弃」的控件。
  const schedulerAvailable = schedulerLoaded != null;
  const schedulerDirty =
    schedulerAvailable && schedulerEnabled !== schedulerLoaded;

  async function handleSaveAndRestart() {
    setBusy(true);
    // 调度开关先于感知参数提交；记录其是否已写盘，供 catch 区分「部分成功」——
    // 开关已存但感知失败时不应笼统报「保存失败」，那会让用户误以为开关也没存住。
    let schedulerSaved = false;
    let perceptionPending = false;
    try {
      // scheduler 开关仅写盘 config.json（agent 网关下次启动读取生效），
      // 与感知参数各自独立 PUT——只在各自变更时提交，避免仅改开关却重启引擎。
      if (schedulerDirty) {
        const s = await updateSchedulerConfig({ enabled: schedulerEnabled });
        setSchedulerLoaded(s.enabled);
        setSchedulerEnabled(s.enabled);
        schedulerSaved = true;
      }
      // PUT 等待写盘和应用。写盘后应用失败时保留差异，允许用户用原值重试。
      if (perceptionDirty) {
        const updated = await updatePerceptionConfig({
          ...(fastModeDirty ? { fast_mode: fastMode } : {}),
          ...(fastMode && (fastModeDirty || fastCfgDirty)
            ? { fast_window_sec: fastWindowSec, fast_step_sec: fastStepSec }
            : {}),
          video_short_edge: videoShortEdge,
          omni_fps: omniFps,
          omni_visual_input_mode: visualInputMode,
          window_size: windowSize,
          ...(perceptionScheduleDirty ? { schedule_mode: perceptionScheduleMode } : {}),
          // 只在发版级开关放开时才提交,不可用时不往后端写一个用户按不动的值
          ...(smartCropAvailable ? { smart_crop_enabled: smartCrop } : {}),
          min_suggestion_urgency: minUrgency,
        });
        setConfig(updated);
        setFastMode(updated.fast_mode === true);
        setFastWindowSec(updated.fast_window_sec ?? 4);
        setFastStepSec(updated.fast_step_sec ?? 2);
        setWindowSize(updated.window_size);
        setPerceptionScheduleMode(updated.schedule_mode ?? "batch");
        setSmartCrop(updated.smart_crop_enabled === true);
        if (updated.restart_ok === false) {
          const fpsPending =
            updated.omni_fps_effective != null && updated.omni_fps_effective !== updated.omni_fps;
          const windowPending =
            updated.window_size_effective != null &&
            updated.window_size_effective !== updated.window_size;
          const modePending = updated.schedule_effective !== updated.schedule_mode;
          perceptionPending = fpsPending || windowPending || modePending;
          const message = modePending ? "settings.perceptionSchedule.pending" :
            windowPending ? "settings.windowApplyPending" :
            fpsPending ? "settings.omniFpsApplyPending" : "settings.restartFailed";
          toast(t(message), "warn");
        } else {
          toast(t("settings.applySuccess"), "ok");
        }
      }
      // 调度开关写盘当下并不生效（要等 agent 网关下次重启），与感知参数「即时生效」
      // 区分。独立于感知分支单发：仅改开关时是唯一 toast；与感知同改时在感知 toast
      // 之上再堆一条，补全开关的「延迟生效」措辞——否则双改会只走感知的
      // applySuccess，把开关也说成已即时生效（过度承诺）。
      if (schedulerSaved) {
        toast(t("settings.schedulerSaved"), "ok");
      }
      if (!perceptionPending) onClose();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409 && error.message === "schedule_stop_deferred") {
        if (schedulerSaved) toast(t("settings.schedulerSaved"), "ok");
        toast(t("settings.perceptionApplyDeferred"), "warn");
        return;
      }
      // 部分成功(开关已存、感知失败)与全败区分:前者 schedulerDirty 已随
      // schedulerLoaded 收敛为 false,重试只补发感知那半,故文案要如实说明。
      toast(
        schedulerSaved
          ? t("settings.partialSaveFailed")
          : t("settings.saveFailed"),
        "danger",
      );
    } finally {
      setBusy(false);
    }
  }

  function handleToggleFastMode() {
    setFastMode((prev) => {
      const next = !prev;
      // 快速模式是一组预设：UI 同步显示预设值，保存时后端会再次强制写盘
      // （window_size=fast_step_sec / omni_lookback_sec=fast_window_sec / per_camera）。
      if (next) {
        setWindowSize(fastStepSec);
        setPerceptionScheduleMode("per_camera");
      } else {
        setWindowSize(DEFAULTS.window_size);
        setPerceptionScheduleMode("batch");
      }
      return next;
    });
  }

  function handleReset() {
    setVideoShortEdge(DEFAULTS.video_short_edge);
    setOmniFps(DEFAULTS.omni_fps);
    setVisualInputMode(DEFAULTS.omni_visual_input_mode);
    setWindowSize(DEFAULTS.window_size);
    setFastMode(DEFAULTS.fast_mode === true);
    setFastWindowSec(DEFAULTS.fast_window_sec ?? 4);
    setFastStepSec(DEFAULTS.fast_step_sec ?? 2);
    if (perceptionScheduleAvailable) setPerceptionScheduleMode("batch");
    // 同 scheduler：不可用（发版级开关未放开，置灰）时不动视觉，否则会拨出一个恒不 dirty 的值
    if (smartCropAvailable) setSmartCrop(DEFAULTS.smart_crop_enabled === true);
    setMinUrgency(DEFAULT_MIN_URGENCY);
    // 仅在开关可配置时才回默认 ON；不可用（schedulerLoaded===null，置灰）时保持
    // 当前视觉，避免把置灰的开关拨到 ON 且 schedulerDirty 恒 false 无从写盘。
    if (schedulerAvailable) setSchedulerEnabled(true);
  }

  const dirty = perceptionDirty || schedulerDirty;

  if (!open) return null;

  return (
    <>
      <div
        className="fixed inset-0 z-[50] bg-black/40 transition-opacity"
        onClick={onClose}
      />
      <div className="fixed right-0 top-0 bottom-0 z-[51] w-80 max-w-[90vw] bg-bg-secondary border-l border-border shadow-xl flex flex-col">
        {/* header */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-border">
          <h2 className="text-lg font-semibold text-text-primary">
            {t("settings.title")}
          </h2>
          <button
            type="button"
            onClick={onClose}
            className="text-text-tertiary hover:text-text-primary p-1"
          >
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M18 6L6 18M6 6l12 12" />
            </svg>
          </button>
        </div>

        {/* body */}
        <div className="flex-1 overflow-y-auto px-5 py-6 space-y-7">
          {loading ? (
            <div className="space-y-7 animate-pulse">
              <div className="space-y-2.5">
                <div className="h-4 w-16 bg-border rounded" />
                <div className="flex gap-2">
                  {Array.from({ length: 4 }, (_, i) => (
                    <div key={i} className="flex-1 h-11 bg-border rounded-xl" />
                  ))}
                </div>
              </div>
              <div className="space-y-2.5">
                <div className="h-4 w-12 bg-border rounded" />
                <div className="flex gap-2">
                  {Array.from({ length: 3 }, (_, i) => (
                    <div key={i} className="flex-1 h-11 bg-border rounded-xl" />
                  ))}
                </div>
              </div>
              <div className="space-y-2.5">
                <div className="h-4 w-20 bg-border rounded" />
                <div className="h-2 bg-border rounded-full" />
              </div>
              <div className="space-y-2.5">
                <div className="h-4 w-20 bg-border rounded" />
                <div className="h-6 w-11 bg-border rounded-full" />
              </div>
            </div>
          ) : !config ? (
            <div className="text-caption text-text-tertiary text-center py-8">
              {t("settings.loadFailed")}
            </div>
          ) : (
            <>
              {/* 分辨率 */}
              <div className="space-y-2.5">
                <label className="text-body font-medium text-text-primary block">
                  {t("settings.videoShortEdge")}
                </label>
                <div className="flex gap-2">
                  {SHORT_EDGE_OPTIONS.map((v) => (
                    <button
                      key={v}
                      type="button"
                      onClick={() => setVideoShortEdge(v)}
                      className={`flex-1 py-2.5 rounded-xl text-body transition-colors ${
                        videoShortEdge === v
                          ? "bg-brand-primary text-white shadow-sm"
                          : "bg-bg-primary border border-border text-text-primary hover:border-brand-primary"
                      }`}
                    >
                      {v}p
                    </button>
                  ))}
                </div>
                <p className="text-caption text-text-tertiary">
                  {t("settings.videoShortEdgeHint")}
                </p>
              </div>

              {/* 智能裁切增强（Smart Crop）——独立开关，不是第五个分辨率档：
                  分辨率决定「多清晰」，裁切决定「看哪一块」，两者叠加生效
                  （crop 视频短边按上面所选档等比跟随）。 */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <label className="text-body font-medium text-text-primary">
                    {t("settings.smartCrop")}
                  </label>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={smartCrop}
                    aria-label={t("settings.smartCrop")}
                    disabled={!smartCropAvailable}
                    onClick={() => setSmartCrop((v) => !v)}
                    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                      smartCrop ? "bg-brand-primary" : "bg-border"
                    } ${smartCropAvailable ? "" : "opacity-50 cursor-not-allowed"}`}
                  >
                    <span
                      className={`inline-block h-5 w-5 transform rounded-full bg-white shadow-sm transition-transform ${
                        smartCrop ? "translate-x-[22px]" : "translate-x-0.5"
                      }`}
                    />
                  </button>
                </div>
                <p className="text-caption text-text-tertiary">
                  {smartCropAvailable
                    ? t("settings.smartCropHint")
                    : t("settings.smartCropUnavailable")}
                </p>
              </div>

              {/* Omni 视觉输入模式 */}
              <div className="space-y-2.5">
                <label className="text-body font-medium text-text-primary block">
                  {t("settings.visualInputMode")}
                </label>
                <div className="flex gap-2">
                  {(["video", "image"] as const).map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => setVisualInputMode(mode)}
                      className={`flex-1 py-2.5 rounded-xl text-body transition-colors ${
                        visualInputMode === mode
                          ? "bg-brand-primary text-white shadow-sm"
                          : "bg-bg-primary border border-border text-text-primary hover:border-brand-primary"
                      }`}
                    >
                      {t(`settings.visualInputMode${mode === "video" ? "Video" : "Image"}`)}
                    </button>
                  ))}
                </div>
                <p className="text-caption text-text-tertiary">
                  {t("settings.visualInputModeHint")}
                </p>
              </div>

              {/* 帧率 */}
              <div className="space-y-2.5">
                <label className="text-body font-medium text-text-primary block">
                  {t("settings.omniFps")}
                </label>
                <div className="flex gap-2">
                  {FPS_OPTIONS.map((v) => (
                    <button
                      key={v}
                      type="button"
                      onClick={() => setOmniFps(v)}
                      className={`flex-1 py-2.5 rounded-xl text-body transition-colors ${
                        omniFps === v
                          ? "bg-brand-primary text-white shadow-sm"
                          : "bg-bg-primary border border-border text-text-primary hover:border-brand-primary"
                      }`}
                    >
                      {v} fps
                    </button>
                  ))}
                </div>
                <p className="text-caption text-text-tertiary">
                  {t("settings.omniFpsHint")}
                </p>
              </div>

              {/* 快速模式：2s 一窗 + omni 最近 4s/4 帧 + 同相机窗口并发，完成即投递。
                  开启时窗口/调度由预设决定，下面两个控件置灰。 */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <label className="text-body font-medium text-text-primary">
                    {t("settings.fastMode")}
                  </label>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={fastMode}
                    aria-label={t("settings.fastMode")}
                    disabled={!perceptionScheduleAvailable || busy}
                    onClick={handleToggleFastMode}
                    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                      fastMode ? "bg-brand-primary" : "bg-border"
                    } ${perceptionScheduleAvailable && !busy ? "" : "opacity-50 cursor-not-allowed"}`}
                  >
                    <span
                      className={`inline-block h-5 w-5 transform rounded-full bg-white shadow-sm transition-transform ${
                        fastMode ? "translate-x-[22px]" : "translate-x-0.5"
                      }`}
                    />
                  </button>
                </div>
                <p className="text-caption text-text-tertiary">
                  {t("settings.fastModeHint")}
                </p>
              </div>

              <div className="space-y-2.5">
                <label
                  htmlFor="perception-schedule-mode"
                  className="text-body font-medium text-text-primary block"
                >
                  {t("settings.perceptionSchedule.label")}
                </label>
                <select
                  id="perception-schedule-mode"
                  aria-describedby="perception-schedule-status"
                  disabled={!perceptionScheduleAvailable || busy || fastMode}
                  value={perceptionScheduleMode}
                  onChange={(event) =>
                    setPerceptionScheduleMode(event.target.value === "per_camera" ? "per_camera" : "batch")
                  }
                  className="w-full rounded-xl border border-border bg-bg-primary px-3 py-2.5 text-body text-text-primary disabled:opacity-60"
                >
                  <option value="batch">{t("settings.perceptionSchedule.batch")}</option>
                  <option value="per_camera">{t("settings.perceptionSchedule.per_camera")}</option>
                </select>
                <div id="perception-schedule-status" className="space-y-1 text-caption text-text-tertiary">
                  {config.schedule_effective && (
                    <p>{t("settings.perceptionSchedule.effective", {
                      mode: t(`settings.perceptionSchedule.${config.schedule_effective}`),
                    })}</p>
                  )}
                  {!perceptionScheduleAvailable && <p>{t("settings.perceptionSchedule.unavailable")}</p>}
                </div>
              </div>

              {/* 快速模式：窗口大小（观察跨度）+ 步长（触发间隔） */}
              {fastMode && (
                <>
                  <div className="space-y-2.5">
                    <div className="flex items-center justify-between">
                      <label className="text-body font-medium text-text-primary">
                        {t("settings.fastWindow")}
                      </label>
                      <span className="text-body text-text-primary font-semibold">
                        {fastWindowSec} {t("settings.windowSizeUnit")}
                      </span>
                    </div>
                    <input
                      type="range"
                      min={2}
                      max={10}
                      step={1}
                      value={fastWindowSec}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        setFastWindowSec(v);
                        // 步长不能超过窗口；窗口调小时同步夹住步长与 legacy 窗长。
                        setFastStepSec((s) => Math.min(s, v));
                        setWindowSize((s) => Math.min(s, v));
                      }}
                      className="settings-slider w-full"
                      style={{
                        background: `linear-gradient(to right, var(--color-brand-primary, #ff6900) ${((fastWindowSec - 2) / 8) * 100}%, var(--color-border, #e5e5e5) ${((fastWindowSec - 2) / 8) * 100}%)`,
                      }}
                    />
                    <div className="flex justify-between text-caption text-text-tertiary">
                      <span>2 {t("settings.windowSizeUnit")}</span>
                      <span>10 {t("settings.windowSizeUnit")}</span>
                    </div>
                  </div>

                  <div className="space-y-2.5">
                    <div className="flex items-center justify-between">
                      <label className="text-body font-medium text-text-primary">
                        {t("settings.fastStep")}
                      </label>
                      <span className="text-body text-text-primary font-semibold">
                        {fastStepSec} {t("settings.windowSizeUnit")}
                      </span>
                    </div>
                    <input
                      type="range"
                      min={1}
                      max={fastWindowSec}
                      step={1}
                      value={fastStepSec}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        setFastStepSec(v);
                        setWindowSize(v);
                      }}
                      className="settings-slider w-full"
                      style={{
                        background: `linear-gradient(to right, var(--color-brand-primary, #ff6900) ${
                          fastWindowSec > 1 ? ((fastStepSec - 1) / (fastWindowSec - 1)) * 100 : 100
                        }%, var(--color-border, #e5e5e5) ${
                          fastWindowSec > 1 ? ((fastStepSec - 1) / (fastWindowSec - 1)) * 100 : 100
                        }%)`,
                      }}
                    />
                    <div className="flex justify-between text-caption text-text-tertiary">
                      <span>1 {t("settings.windowSizeUnit")}</span>
                      <span>{fastWindowSec} {t("settings.windowSizeUnit")}</span>
                    </div>
                    <p className="text-caption text-text-tertiary">
                      {t("settings.fastWindowHint")}
                    </p>
                  </div>
                </>
              )}

              {/* 感知窗口（快速模式关闭时的旧窗口/步长口径） */}
              {!fastMode && (
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <label className="text-body font-medium text-text-primary">
                    {t("settings.windowSize")}
                  </label>
                  <span className="text-body text-text-primary font-semibold">
                    {windowSize} {t("settings.windowSizeUnit")}
                  </span>
                </div>
                <input
                  type="range"
                  min={WINDOW_MIN}
                  max={WINDOW_MAX}
                  step={1}
                  value={windowSize}
                  disabled={fastMode}
                  onChange={(e) => setWindowSize(Number(e.target.value))}
                  className="settings-slider w-full disabled:opacity-60"
                  style={{
                    background: `linear-gradient(to right, var(--color-brand-primary, #ff6900) ${((windowSize - WINDOW_MIN) / (WINDOW_MAX - WINDOW_MIN)) * 100}%, var(--color-border, #e5e5e5) ${((windowSize - WINDOW_MIN) / (WINDOW_MAX - WINDOW_MIN)) * 100}%)`,
                  }}
                />
                <div className="flex justify-between text-caption text-text-tertiary">
                  <span>{WINDOW_MIN} {t("settings.windowSizeUnit")}</span>
                  <span>{WINDOW_MAX} {t("settings.windowSizeUnit")}</span>
                </div>
              </div>
              )}

              {/* 事件提醒 —— urgency 过滤(3-stop slider,与感知窗口视觉对齐) */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <label className="text-body font-medium text-text-primary">
                    {t("settings.minUrgency")}
                  </label>
                  <span className="text-body text-text-primary font-semibold">
                    {t(`settings.minUrgencyStatus.${minUrgency}`)}
                  </span>
                </div>
                {(() => {
                  const idx = URGENCY_LEVELS.indexOf(minUrgency);
                  const pct = (idx / (URGENCY_LEVELS.length - 1)) * 100;
                  return (
                    <input
                      type="range"
                      min={0}
                      max={URGENCY_LEVELS.length - 1}
                      step={1}
                      value={idx}
                      onChange={(e) =>
                        setMinUrgency(URGENCY_LEVELS[Number(e.target.value)])
                      }
                      className="settings-slider w-full"
                      style={{
                        background: `linear-gradient(to right, var(--color-brand-primary, #ff6900) ${pct}%, var(--color-border, #e5e5e5) ${pct}%)`,
                      }}
                    />
                  );
                })()}
                <div className="flex justify-between text-caption text-text-tertiary">
                  {URGENCY_LEVELS.map((v) => (
                    <span key={v}>{t(`settings.minUrgencyTick.${v}`)}</span>
                  ))}
                </div>
                <p className="text-caption text-text-tertiary">
                  {t("settings.minUrgencyHint")}
                </p>
              </div>

              {/* 内置定时任务自动管理开关 */}
              <div className="space-y-2.5 pt-1 border-t border-border">
                <div className="flex items-center justify-between pt-5">
                  <label className="text-body font-medium text-text-primary">
                    {t("settings.autoSchedule")}
                  </label>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={schedulerEnabled}
                    disabled={!schedulerAvailable}
                    onClick={() => setSchedulerEnabled((v) => !v)}
                    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                      schedulerEnabled ? "bg-brand-primary" : "bg-border"
                    } ${schedulerAvailable ? "" : "opacity-50 cursor-not-allowed"}`}
                  >
                    <span
                      className={`inline-block h-5 w-5 transform rounded-full bg-white shadow-sm transition-transform ${
                        schedulerEnabled ? "translate-x-[22px]" : "translate-x-0.5"
                      }`}
                    />
                  </button>
                </div>
                <p className="text-caption text-text-tertiary">
                  {schedulerAvailable
                    ? t("settings.autoScheduleHint")
                    : t("settings.autoScheduleUnavailable")}
                </p>
              </div>

              {/* 恢复默认 */}
              <div className="flex justify-end">
                <button
                  type="button"
                  onClick={handleReset}
                  className="text-caption text-text-tertiary hover:text-text-primary transition-colors"
                >
                  {t("settings.resetDefaults")}
                </button>
              </div>
            </>
          )}
        </div>

        {/* footer */}
        <div className="px-5 py-4 border-t border-border">
          <button
            type="button"
            onClick={handleSaveAndRestart}
            disabled={busy || !dirty}
            className="w-full px-4 py-3 rounded-xl bg-brand-primary text-white text-body font-medium hover:opacity-90 disabled:opacity-60 transition-opacity"
          >
            {busy ? t("settings.applying") : t("settings.apply")}
          </button>
        </div>
      </div>
    </>
  );
}
