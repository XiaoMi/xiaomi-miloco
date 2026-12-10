/**
 * 真实 backend 接口包装。
 *
 * 每个函数返回 backend 的 normalized 数据；调用方失败可 catch 后回退 mock。
 * 与 mock 对齐返回类型（types.ts），让 src/api/index.ts 能透明切换。
 */

import { ApiError, apiFetch, resolveToken } from "./client";
import { textResidual } from "@/lib/usageTokens";
import { authHeaders } from "./register";
import i18n from "@/i18n";
import type {
  ActionExecutionMode,
  ActivityEvent,
  Device,
  DeviceCategory,
  DeviceProperty,
  EventCropMeta,
  HomeEntries,
  HomeEntry,
  HomeEntrySource,
  HomeEntryType,
  HomeStatus,
  MiotAuthorizeResult,
  Features,
  PerceptionCamera,
  Person,
  Pet,
  PetObserveResult,
  Scene,
  ScopeCamera,
  ScopeHome,
  Task,
  TokenBreakdown,
  UsageCallType,
  UsageGroup,
  UsagePeriod,
  UsageRow,
  UsageStats,
  UsageTimelinePoint,
  OmniConfigState,
  OmniConfigUpdate,
  OmniHealth,
  OmniProfileRef,
  OmniTestResult,
  OmniModelsResult,
  UpgradeCheck,
  UpgradeStatus,
  TaskAction,
  TaskRuleDirection,
  TaskRuleSourceType,
} from "@/lib/types";

export async function realGetPerceptionFlow(
  deviceId?: string,
): Promise<unknown> {
  const query = deviceId
    ? `?device_id=${encodeURIComponent(deviceId)}`
    : "";
  return apiFetch<unknown>(`/api/perf/perception-flow${query}`);
}

// backend NormalResponse 包装：{ code, message, data }
interface Normal<T> {
  code: number;
  message: string;
  data: T;
}

// ── 米家绑定状态 ───────────────────────────────────────────
interface MiotStatus {
  is_bound: boolean;
  user_info?: { uid: string; nickname: string; icon?: string };
  /** 最多投喂数(后端 MAX_ENABLED_CAMERAS)，随状态下发。 */
  max_enabled_cameras?: number;
  /** 授权健康度。与 is_bound 正交：令牌续期被云端拒绝、但 access_token 还没
   *  到期时 is_bound 仍是 true，只看它会漏报。老后端不返回此字段。 */
  auth_state?: "ok" | "degraded";
  auth_degraded_since?: number | null;
}

// 太短 / 全标点 / 数字 ID / 全是零宽字符 的 nickname 不算可读名字
function cleanAccountName(n: string | undefined): string | undefined {
  if (!n) return undefined;
  // 剥离零宽 / RTL 控制字符（U+200B-U+200D / U+FEFF）
  const trimmed = n.replace(/[​-‍﻿]/g, "").trim();
  if (trimmed.length < 2) return undefined;
  if (/^[\d\s.\-_*]+$/.test(trimmed)) return undefined;
  return trimmed;
}

interface PerceptionEngineStatus {
  running: boolean;
  engine?: {
    ready: boolean;
    status: string;
    message: string;
  };
  interval_seconds: number;
  today_inference_count: number;
  active_sources: { did: string; name: string }[];
}

interface MiotHome {
  // 注:backend 仍返 home_name 字段(给 cli home_info 缓存用),但前端 family-ui
  // 走 /api/miot/scope/homes 拿 ScopeHome[] 显示家名,不读这里。声明保留兼容
  // backend response shape 但前端不消费,避免误用引入跟 scopeHomes 不一致的家名源。
  home_name?: string | null;
  devices: BackendDevice[];
  areas: { name: string }[];
  scenes: { scene_id: string; scene_name: string }[];
  persons: BackendPerson[];
}

// 首屏 useAsync 会并行触发 realHomeStatus / realListDevicesMeta / realListScenes，
// 三者底下都打 /api/miot/home。加一个 5s TTL 的请求级缓存避免重复打 backend
// （后者会再去打小米云 MiOT API，慢 + 浪费配额）。
// **5s 内返同一个 promise 是有意为之**——首屏 useAsync 并发触发 status/persons/devices
// 时三路 fetch 合并成一次 backend 调用。住户主动刷新（reload）超过 5s 后才会拿新值；
// 如果 5s 内 reload 拿到 stale resolve 是可接受的（家庭名 / 设备数变化频率远低于 5s）。
let homeCache: Promise<Normal<MiotHome>> | null = null;
let homeCacheTs = 0;
const HOME_TTL_MS = 5000;

function fetchMiotHome(): Promise<Normal<MiotHome>> {
  if (homeCache && Date.now() - homeCacheTs < HOME_TTL_MS) return homeCache;
  const p = apiFetch<Normal<MiotHome>>("/api/miot/home");
  homeCache = p;
  homeCacheTs = Date.now();
  // 失败时立即 invalidate(同时清 ts),不让 5s TTL 把所有 caller 绑死在同一个
  // rejected promise 上,reload 按钮重试也能立即去 backend。
  p.catch(() => {
    if (homeCache === p) {
      homeCache = null;
      homeCacheTs = 0;
    }
  });
  return homeCache;
}

/** 测试用:清掉 /api/miot/home 的请求级缓存。5s TTL 会让相邻用例拿到上一个用例的
 *  mock 数据,表现为「改了 mock 却不生效」——与本文件 usage 那边的 _resetUsageStatsCache 同款。 */
export function _resetMiotHomeCache(): void {
  homeCache = null;
  homeCacheTs = 0;
}

// PUT 后写穿 cache:把 cache 直接换成新一轮的 fetch promise,不等下次 caller
// 触发 fetch。同时盖掉可能仍 in-flight 的旧 promise(它会 resolve 出 PUT 前的
// 旧数据)。这样新 caller(典型:status.reload 紧接着 switchScopeHome)拿到的
// 就是 PUT 后的数据,消除"罕见 race 读旧值"窗口。
function invalidateMiotHomeCache(): void {
  const fresh = apiFetch<Normal<MiotHome>>("/api/miot/home");
  homeCache = fresh;
  homeCacheTs = Date.now();
  fresh.catch(() => {
    if (homeCache === fresh) {
      homeCache = null;
      homeCacheTs = 0;
    }
  });
}

interface BackendDevice {
  did: string;
  name: string;
  online: boolean;
  model: string;
  room?: string;
  category?: string;
  spec?: Record<string, BackendPropSpec>;
  sub_devices?: unknown;
}

export interface BackendPropSpec {
  description?: string;
  prop_description?: string;
  format?: string;
  writeable?: boolean;
  readable?: boolean;
  type_name?: string;
  service_type_name?: string;
  service_description?: string;
  unit?: string;
  value_list?: { name: string; value: number | string }[];
  value_range?: number[];
  /** 仅 action 有：入参的名字与格式，按顺序对齐台账 value_json 里的入参数组。 */
  in_params?: { name: string; format: string }[];
}

interface BackendDeviceStatus {
  properties: { iid: string; value: unknown; code: number }[];
}

interface BackendPerson {
  id: string;
  name: string;
  role?: string;
  face_enrolled: boolean;
  voice_enrolled: boolean;
  // v2:主 backend list_persons 直接合并 identity_lib 样本计数,
  // 不再需要单跑 register_server 拉 tier_a_body / tier_a_face。
  num_tier_a_body?: number;
  num_tier_c?: number;
  has_tier_a?: boolean;
  // 手动上传的显式头像后缀（avatars/persons/<id>.<ext>）；无则 null
  avatar_ext?: string | null;
  created_at?: string;
  updated_at?: string;
}

interface BackendCamera {
  did: string;
  name: string;
  device_type: string;
  online: boolean;
  room_id?: string;
  room_name?: string;
}

// ── 状态条聚合 ────────────────────────────────────────────
export async function realHomeStatus(): Promise<HomeStatus> {
  const [miot, home, engine] = await Promise.all([
    apiFetch<Normal<MiotStatus>>("/api/miot/status").catch(() => null),
    fetchMiotHome().catch(() => null),
    apiFetch<Normal<PerceptionEngineStatus>>(
      "/api/perception/engine/status",
    ).catch(() => null),
  ]);

  // 三路全灭 = 后端不可达，不是「未绑定」也不是「未失效」。单路失败仍按原逻辑
  // 降级（那是局部故障，其余数据还有意义）；全灭时必须抛错，让上层保留上一份
  // 数据——否则会合成一份「成功的假状态」（未绑定、设备数 0、失效档消失），
  // 状态条在后端重启的十几秒里退回黄色「未连」，红色失效提示也被一并吞掉。
  if (!miot && !home && !engine) {
    throw new Error("home status unavailable: all upstream calls failed");
  }

  // areas 里偶尔混入 home_id（纯数字字符串），过滤掉
  const realAreas = (home?.data.areas ?? []).filter(
    (a) => !/^\d+$/.test(a.name),
  );

  return {
    miot: {
      bound: !!miot?.data.is_bound,
      accountName: cleanAccountName(miot?.data.user_info?.nickname),
      userIcon: miot?.data.user_info?.icon,
      userUid: miot?.data.user_info?.uid,
      // 请求整个失败时 miot 为 null——此时不该报「授权异常」，那是网络问题不是
      // 授权问题。只有后端明确说 degraded 才算。老后端没有这个字段，同样按 ok。
      authDegraded: miot?.data.auth_state === "degraded",
      authDegradedSince: miot?.data.auth_degraded_since ?? undefined,
      devicesCount: home?.data.devices.length ?? 0,
      roomsCount: realAreas.length,
    },
    perception: {
      running: !!engine?.data.running,
      // engine 字段在当前 backend schema 强制存在，?? 兜底防御 OpenAPI client
      // 编译期 type narrow 失败 / 运行时手改 settings 导致字段缺位的极端边界。
      // 兜 false 而非 running——engine 字段缺失(schema 不一致 / 旧 backend)时按
      // ready=false 让 StatusRibbon 显"还没准备好"安全态,而不是装作正常运行掩盖
      // 模型缺失警告。
      ready: engine?.data.engine?.ready ?? false,
      engineMessage: engine?.data.engine?.message,
    },
    // 后端 MAX_ENABLED_CAMERAS（唯一来源）；status 拿不到时兜底 4。
    maxEnabledCameras: miot?.data.max_enabled_cameras ?? 4,
  };
}

// ── 家人 ──────────────────────────────────────────────────
// "已认识 / 还没认识" 的真值看主 backend list_persons 合并出来的 has_tier_a
// (识别库 identity_lib/persons/<id>/tier_a/ 下有 body 或 face 样本即视为已登记)。
// 旧的 biometric 表 + face_enrolled 字段已停写,只作为最后兜底。
export async function realListPersons(): Promise<Person[]> {
  const r = await apiFetch<Normal<BackendPerson[]>>("/api/identity/persons");
  return r.data.map((p, i) => {
    return {
      id: p.id,
      name: p.name,
      // role 直接透传：后端已是干净的家庭角色(SQL 迁移清掉了 role==name 镜像)，
      // 不再需要前端 alias!==name 的防御性兜底。
      role: p.role,
      // has_tier_a 来自主 backend 合并 identity_lib 的样本计数(num_tier_a_body / face);
      // 老字段 face_enrolled 留作兜底(老部署 backend 没 has_tier_a 时)。
      faceEnrolled: p.has_tier_a ?? p.face_enrolled,
      voiceEnrolled: p.voice_enrolled,
      avatarHue: i % 6,
      avatarExt: p.avatar_ext ?? null,
    };
  });
}

export async function realCreatePerson(payload: {
  name: string;
  role?: string;
}): Promise<Person> {
  const r = await apiFetch<Normal<{ person_id: string }>>(
    "/api/identity/persons",
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
  return {
    id: r.data.person_id,
    name: payload.name,
    role: payload.role,
    faceEnrolled: false,
    voiceEnrolled: false,
    avatarHue: Math.floor(Math.random() * 6),
  };
}

export async function realUpdatePerson(
  id: string,
  payload: { name?: string; role?: string },
): Promise<void> {
  await apiFetch<Normal<null>>(`/api/identity/persons/${id}`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export async function realDeletePerson(id: string): Promise<void> {
  await apiFetch<Normal<null>>(`/api/identity/persons/${id}`, {
    method: "DELETE",
  });
}

// 录入身份样本：multipart 上传 base64 图给 /persons/{id}/samples
export async function realEnrollPersonSample(
  personId: string,
  imageBase64: string,
): Promise<void> {
  // base64（不含 data: 前缀）→ Uint8Array → Blob
  const raw = imageBase64.replace(/^data:image\/[a-z]+;base64,/, "");
  const bytes = Uint8Array.from(atob(raw), (c) => c.charCodeAt(0));
  const blob = new Blob([bytes], { type: "image/jpeg" });

  const form = new FormData();
  form.append("body_image", blob, "snapshot.jpg");
  form.append("source", "family_ui");

  // 直接 fetch，不走 apiFetch（避免被设上 Content-Type: application/json）
  const resp = await fetch(`/api/identity/persons/${personId}/samples`, {
    method: "POST",
    body: form,
    headers: authHeaders(),
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.message ?? body.detail ?? `HTTP ${resp.status}`);
  }
}

// ── 宠物（非人家庭成员）──────────────────────────────────────
interface BackendPet {
  id: string;
  name: string;
  species: string;
  avatar_ext?: string | null;
  reference_crop_count?: number;
  created_at?: string;
  updated_at?: string;
}

function mapBackendPet(p: BackendPet): Pet {
  return {
    id: p.id,
    name: p.name,
    species: p.species,
    avatarExt: p.avatar_ext ?? null,
    referenceCropCount: p.reference_crop_count ?? 0,
    createdAt: p.created_at,
    updatedAt: p.updated_at,
  };
}

export async function realListPets(): Promise<Pet[]> {
  const r = await apiFetch<Normal<{ pets: BackendPet[] }>>("/api/identity/pets");
  return r.data.pets.map(mapBackendPet);
}

export async function realCreatePet(payload: {
  name: string;
  species?: string;
}): Promise<Pet> {
  const r = await apiFetch<Normal<BackendPet>>("/api/identity/pets", {
    method: "POST",
    body: JSON.stringify({ name: payload.name, species: payload.species ?? "" }),
  });
  return mapBackendPet(r.data);
}

export async function realUpdatePet(
  petId: string,
  payload: { name?: string; species?: string },
): Promise<Pet> {
  const r = await apiFetch<Normal<BackendPet>>(
    `/api/identity/pets/${encodeURIComponent(petId)}`,
    {
      method: "PATCH",
      body: JSON.stringify(payload),
    },
  );
  return mapBackendPet(r.data);
}

export async function realDeletePet(petId: string): Promise<void> {
  await apiFetch<Normal<unknown>>(`/api/identity/pets/${encodeURIComponent(petId)}`, {
    method: "DELETE",
  });
}

export async function realObservePet(
  files: File[],
  grounding?: boolean,
  signal?: AbortSignal,
): Promise<PetObserveResult> {
  const form = new FormData();
  // 多图走 medias（视频恒单个也走 medias，后端按内容判定）；向后兼容仍接单个 media 键
  for (const f of files) form.append("medias", f, f.name);
  if (grounding !== undefined) form.append("grounding", String(grounding));
  // 直接 fetch，避免 apiFetch 设上 Content-Type: application/json
  // signal：调用方给客户端超时——本请求耗时长（上传 + 60 帧 CPU 推理 + omni），
  // 而 UI 在 busy 期间会禁掉所有出口，没有超时就只能刷新页面。
  const resp = await fetch("/api/identity/pets:observe", {
    method: "POST",
    body: form,
    headers: authHeaders(),
    signal,
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.message ?? body.detail ?? `HTTP ${resp.status}`);
  }
  const r = (await resp.json()) as Normal<{
    detected: boolean;
    description: Record<string, unknown> | null;
    head_bbox: number[] | null;
    primary_crop_b64: string;
    primary_index?: number;
    refs_inconsistent?: boolean | null;
    warnings?: { type: string; level: string; message: string }[];
    candidates: {
      track_id: number | null;
      species_guess: string;
      crop_b64: string;
      head_bbox?: number[] | null;
      conf?: number;
      sharpness?: number;
      area_ratio?: number;
      bbox?: number[] | null;
      frame_idx?: number | null;
    }[];
  }>;
  const d = r.data;
  return {
    detected: d.detected,
    description: d.description,
    headBbox: d.head_bbox,
    primaryCropB64: d.primary_crop_b64,
    primaryIndex: d.primary_index ?? 0,
    refsInconsistent: d.refs_inconsistent ?? null,
    warnings: d.warnings ?? [],
    candidates: (d.candidates ?? []).map((c) => ({
      trackId: c.track_id,
      speciesGuess: c.species_guess,
      cropB64: c.crop_b64,
      headBbox: c.head_bbox,
      conf: c.conf,
      sharpness: c.sharpness,
      areaRatio: c.area_ratio,
      bbox: c.bbox,
      frameIdx: c.frame_idx,
    })),
  };
}

export async function realUploadPetAvatar(
  petId: string,
  image: Blob,
  filename: string,
): Promise<Pet> {
  const form = new FormData();
  form.append("image", image, filename);
  const resp = await fetch(`/api/identity/pets/${encodeURIComponent(petId)}/avatar`, {
    method: "POST",
    body: form,
    headers: authHeaders(),
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.message ?? body.detail ?? `HTTP ${resp.status}`);
  }
  const r = (await resp.json()) as Normal<BackendPet>;
  return mapBackendPet(r.data);
}

export async function realUploadPersonAvatar(
  personId: string,
  image: Blob,
  filename: string,
): Promise<void> {
  const form = new FormData();
  form.append("image", image, filename);
  const resp = await fetch(`/api/identity/persons/${personId}/avatar`, {
    method: "POST",
    body: form,
    headers: authHeaders(),
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.message ?? body.detail ?? `HTTP ${resp.status}`);
  }
}

// 清显式头像（恢复默认→读取回落 tier_a face[0]）
export async function realDeletePersonAvatar(personId: string): Promise<void> {
  await apiFetch<Normal<unknown>>(`/api/identity/persons/${personId}/avatar`, {
    method: "DELETE",
  });
}

/**
 * 上传客户端已裁好的参考 crop（③ 多姿态参照图）。服务端只存不裁（同 avatar 范式）。
 * mode=replace 整组替换（注册一次性写 ≤3）；append 追加（后端按绝对分留 top-3）。
 * scores 与 crops 对齐（绝对质量分 conf×sharpness×area_ratio），缺省补 0。
 */
export async function realUploadPetReferenceCrops(
  petId: string,
  crops: { blob: Blob; score?: number }[],
  mode: "replace" | "append" = "replace",
): Promise<Pet> {
  const form = new FormData();
  crops.forEach((c, i) => form.append("crops", c.blob, `ref_${i}.jpg`));
  crops.forEach((c) => form.append("scores", String(c.score ?? 0)));
  form.append("mode", mode);
  const resp = await fetch(
    `/api/identity/pets/${encodeURIComponent(petId)}/reference-crops`,
    {
      method: "POST",
      body: form,
      headers: authHeaders(),
    },
  );
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.message ?? body.detail ?? `HTTP ${resp.status}`);
  }
  const r = (await resp.json()) as Normal<BackendPet>;
  return mapBackendPet(r.data);
}

// ── 实验性功能开关 ───────────────────────────────────────────
interface BackendFeatures {
  pet_recognition: boolean;
  pet_head_grounding: boolean;
  pet_body_grounding: boolean;
  pet_reid_diverse: boolean;
}

function mapFeatures(f: BackendFeatures): Features {
  return {
    petRecognition: f.pet_recognition,
    petHeadGrounding: f.pet_head_grounding,
    petBodyGrounding: f.pet_body_grounding,
    petReidDiverse: f.pet_reid_diverse,
  };
}

export async function realGetFeatures(): Promise<Features> {
  const r = await apiFetch<Normal<BackendFeatures>>("/api/admin/features");
  return mapFeatures(r.data);
}

export async function realSetFeatures(patch: Partial<Features>): Promise<Features> {
  const body: Record<string, boolean> = {};
  if (patch.petRecognition !== undefined) body.pet_recognition = patch.petRecognition;
  if (patch.petHeadGrounding !== undefined)
    body.pet_head_grounding = patch.petHeadGrounding;
  if (patch.petBodyGrounding !== undefined)
    body.pet_body_grounding = patch.petBodyGrounding;
  if (patch.petReidDiverse !== undefined)
    body.pet_reid_diverse = patch.petReidDiverse;
  const r = await apiFetch<Normal<BackendFeatures>>("/api/admin/features", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return mapFeatures(r.data);
}

// ── 家庭档案（home_profile：候选区 / 正式区记忆）─────────────
// backend Entry 走 snake_case + 兜底字段；前端 HomeEntry 是 camelCase。
interface BackendHomeEntry {
  id: string;
  type: HomeEntryType;
  subject_id?: string | null;
  subject_name?: string | null;
  content: string;
  confidence: number;
  evidence_count: number;
  first_seen: string;
  last_seen: string;
  source: HomeEntrySource;
  evidence_log?: string[];
  archived?: boolean;
}

interface BackendHomeEntries {
  profile?: BackendHomeEntry[];
  candidates?: BackendHomeEntry[];
  ready_to_promote?: string[];
}

export interface HomeOpResult {
  op: string;
  id: string;
  ok: boolean;
  message?: string | null;
}

// agent 证据累加语义的 op 输入（snake_case，直达 backend）。content/type 等
// 由 UI 填，subject_* 也透传——成员记忆带 person_id，非人记忆留空。
export interface HomeEntryPayload {
  type: HomeEntryType;
  content: string;
  subject_id?: string | null;
  subject_name?: string | null;
  confidence?: number;
  source?: HomeEntrySource;
}

export interface HomeProfileOp {
  op: "add" | "merge" | "replace" | "update" | "delete";
  id?: string;
  from?: string;
  date?: string;
  entry?: HomeEntryPayload;
  edit?: Partial<HomeEntryPayload>;
}

export interface HomeCandidateOp {
  op: "add" | "merge" | "update" | "delete";
  id?: string;
  // backend CandidateOp.date 必填
  date: string;
  entry?: HomeEntryPayload;
  edit?: Partial<HomeEntryPayload>;
}

function mapHomeEntry(e: BackendHomeEntry): HomeEntry {
  return {
    id: e.id,
    type: e.type,
    subjectId: e.subject_id ?? null,
    subjectName: e.subject_name ?? null,
    content: e.content,
    confidence: e.confidence,
    evidenceCount: e.evidence_count,
    firstSeen: e.first_seen,
    lastSeen: e.last_seen,
    source: e.source,
    evidenceLog: e.evidence_log ?? [],
    archived: e.archived,
  };
}

// 设备 spec 文案随 UI 语言切换；这些字符串在取数映射时烘焙进 device 对象,
// LanguageSwitcher 切语言后整页 reload 重新拉取,故此处按当前语言查表即可。
// langKey() 取当前语言基码(zh/en/…),用于查下方 PROP_LABEL/UNIT/ENUM_VALUE/
// STATUS_TEXT 这些"语言列"表;加一门语言只需给每张表补一列(+ 补 i18n JSON),
// 不动判断逻辑——取代了原先散落的 isEn() 三元。命中不上回退到 zh 列。
function langKey(): string {
  return i18n.language?.split("-")[0] || "zh";
}

// 任一 op 失败即抛——让 useAsync / toast 把 backend 的 message 透给住户，
// 避免「请求 200 但条目没动」的静默失败。
function assertOpsOk(results: HomeOpResult[]): void {
  const failed = results.find((r) => !r.ok);
  if (failed)
    throw new Error(failed.message ?? i18n.t("miot.opFail", { op: failed.op }));
}

export async function realListHomeEntries(
  target: "profile" | "candidates" | "both" = "both",
): Promise<HomeEntries> {
  const r = await apiFetch<Normal<BackendHomeEntries>>(
    `/api/home-profile/entries?target=${target}`,
  );
  return {
    profile: (r.data.profile ?? []).map(mapHomeEntry),
    candidates: (r.data.candidates ?? []).map(mapHomeEntry),
    readyToPromote: r.data.ready_to_promote ?? [],
  };
}

export async function realProfileWrite(
  ops: HomeProfileOp[],
  userEdit = true,
): Promise<HomeOpResult[]> {
  const r = await apiFetch<Normal<HomeOpResult[]>>(
    "/api/home-profile/profile:write",
    {
      method: "POST",
      body: JSON.stringify({ ops, user_edit: userEdit }),
    },
  );
  assertOpsOk(r.data);
  return r.data;  // add op 回新条目 id，供调用方做「失败重试改走 update」的续做
}

export async function realCandidateWrite(
  ops: HomeCandidateOp[],
): Promise<void> {
  const r = await apiFetch<Normal<HomeOpResult[]>>(
    "/api/home-profile/candidates:write",
    {
      method: "POST",
      body: JSON.stringify({ ops }),
    },
  );
  assertOpsOk(r.data);
}

export async function realCommitHomeProfile(): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/home-profile/commit", {
    method: "POST",
  });
}

// ── 设备 ──────────────────────────────────────────────────
const CATEGORY_MAP: Record<string, DeviceCategory> = {
  light: "light",
  "ceiling-light": "light",
  "wall-switch": "light",
  "air-conditioner": "aircond",
  "air-purifier": "purifier",
  fan: "fan",
  "smart-curtain": "curtain",
  curtain: "curtain",
  lock: "lock",
  "smart-lock": "lock",
  tv: "tv",
  television: "tv",
  "set-top-box": "tv",
  camera: "camera",
};

function mapCategory(raw: string | undefined): DeviceCategory {
  if (!raw) return "other";
  return CATEGORY_MAP[raw] ?? "other";
}

// backend 偶尔把 home_id（纯数字字符串）当 room 返回，把这种归到"未分配"
function cleanRoom(raw: string | undefined): string {
  const unassigned = i18n.t("miot.unassigned");
  if (!raw) return unassigned;
  if (/^\d+$/.test(raw)) return unassigned;
  return raw;
}

// 去掉米家设备名常见的脏前缀（`.的XXX`、`*的XXX` 等）
function cleanDeviceName(raw: string): string {
  return raw.replace(/^[\s.\-_*]*的?\s*/, "") || raw;
}

const DANGEROUS_CATEGORIES = new Set(["lock", "smart-lock", "gas-stove"]);

// 米家 spec 给的 description / value 多半是英文——按 UI 语言译成住户能看懂的文案。
// 仅家庭面板常见字段;命中不上回退原文(英文模式天然回退到原始英文 spec 名)。
// 结构:每张表按语言分列(zh/en/…),加语言补一列即可,无 isEn() 三元。
const PROP_LABEL: Record<string, Record<string, string>> = {
  zh: {
    "Switch Status": "开关",
    "Device Fault": "故障状态",
    Mode: "模式",
    "Relative Humidity": "湿度",
    "PM2.5 Density": "PM2.5",
    Temperature: "温度",
    "Target Temperature": "目标温度",
    "Air Quality": "空气质量",
    "Filter Life Level": "滤芯剩余",
    "Filter Used Time": "已用时长",
    "Filter Left Time": "剩余天数",
    Alarm: "提示音",
    Brightness: "屏幕亮度",
    "Physical Control Locked": "童锁",
    "Fan Level": "风量档位",
    Volume: "音量",
    Mute: "静音",
    "Indicator Light": "指示灯",
    "Battery Level": "电量",
    Lock: "门锁",
    Locked: "已锁",
  },
  // 仅列需要更友好英文的字段;其余命中不上由 zhLabel 回退到原始英文 spec 名。
  en: {
    "Physical Control Locked": "Child Lock",
    "Filter Life Level": "Filter Life",
    "Filter Used Time": "Used Time",
    "Filter Left Time": "Days Left",
    Brightness: "Screen Brightness",
    Alarm: "Alarm Sound",
    Lock: "Door Lock",
    Locked: "Locked",
  },
};

// 符号类单位(%/°C/µg/m³)语言无关,各列一致;词类单位按语言给词。
const UNIT: Record<string, Record<string, string>> = {
  zh: {
    percentage: "%",
    celsius: "°C",
    hours: "小时",
    days: "天",
    "µg/m3": "µg/m³",
    "ug/m3": "µg/m³",
    minutes: "分",
    seconds: "秒",
    none: "",
  },
  en: {
    percentage: "%",
    celsius: "°C",
    hours: "h",
    days: "d",
    "µg/m3": "µg/m³",
    "ug/m3": "µg/m³",
    minutes: "min",
    seconds: "s",
    none: "",
  },
};

// 枚举值本身即英文 spec 名,英文模式直接回退原文,故 en 列留空。
const ENUM_VALUE: Record<string, Record<string, string>> = {
  zh: {
    Auto: "自动",
    Sleep: "睡眠",
    Favorite: "收藏",
    Close: "关",
    Closed: "关",
    Open: "开",
    Bright: "亮",
    Brightest: "最亮",
    Dim: "暗",
    Off: "关",
    On: "开",
    Cool: "制冷",
    Heat: "制热",
    Dry: "除湿",
    Fan: "送风",
    Low: "低",
    Mid: "中",
    Middle: "中",
    Medium: "中",
    High: "高",
  },
  en: {},
};

// 命中给译名,未命中回退原始英文 spec 名(英文模式天然就是原文)。
function zhLabel(en: string): string {
  return (PROP_LABEL[langKey()] ?? PROP_LABEL.zh)[en] ?? en;
}
function zhUnit(en: string | undefined): string | undefined {
  if (!en) return en;
  return (UNIT[langKey()] ?? UNIT.zh)[en] ?? en;
}
function zhEnumValue(en: string | number): string {
  if (typeof en !== "string") return String(en);
  const map = ENUM_VALUE[langKey()] ?? ENUM_VALUE.zh;
  if (map[en]) return map[en];
  // "Level0".."Level14" → 中文档位 "0 档"…;非中文语言回退原始 spec 名("Level3")。
  if (langKey() === "zh") {
    const m = en.match(/^Level(\d+)$/);
    if (m) return `${m[1]} 档`;
  }
  return en;
}

// 给单个 fetch 包一层超时（毫秒）；超时返回 fallback。
// Camera 这类 spec 大的设备 backend status 拉取可能 5-6 秒，
// 不能让一个慢设备卡住整个设备列表的 loading。
function withTimeout<T>(p: Promise<T>, ms: number, fallback: T): Promise<T> {
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(fallback), ms);
    p.then((v) => {
      clearTimeout(timer);
      resolve(v);
    }).catch(() => {
      clearTimeout(timer);
      resolve(fallback);
    });
  });
}

// 并发上限控制：N 路 worker 跑完 task 列表。结果保持原顺序。
// 用途：30+ 设备首屏时不要全打满 → MiOT 云端有 ~10 QPS 上限。
async function batchWithConcurrency<T>(
  tasks: (() => Promise<T>)[],
  concurrency: number,
): Promise<T[]> {
  const results: T[] = new Array(tasks.length);
  let idx = 0;
  const run = async (): Promise<void> => {
    while (idx < tasks.length) {
      const i = idx++;
      results[i] = await tasks[i]();
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(concurrency, tasks.length) }, run),
  );
  return results;
}

/** did → 该设备的 spec 表（iid → spec）。日志页拿它把台账里的 iid 翻成人话。
 *
 *  走的是与设备控制页同一个 home 请求（5s TTL 缓存共享），**不拉每台设备的 status**
 *  ——realListDevices 会为每台设备各打一次 /status（并发 6 路、单次 2.5s 超时），
 *  日志页只要 spec，付不起那个代价，也会撞 MiOT 云端限频。
 *  取不到 spec 的行由调用方回落成原始 iid，不是错误路径。 */
export async function realDeviceSpecs(): Promise<
  Map<string, Record<string, BackendPropSpec>>
> {
  const r = await fetchMiotHome();
  const byDid = new Map<string, Record<string, BackendPropSpec>>();
  for (const d of r.data.devices) {
    if (d.spec) byDid.set(d.did, d.spec);
  }
  return byDid;
}

// 按 (room, name) 排序，避免 backend 返回顺序抖动。
function sortDevices(rows: Device[]): Device[] {
  return rows.sort((a, b) => {
    if (a.room !== b.room) return a.room.localeCompare(b.room, "zh");
    return a.name.localeCompare(b.name, "zh");
  });
}

function toDevice(
  d: BackendDevice,
  props: BackendDeviceStatus["properties"],
  withStatus: boolean,
): Device {
  const valueByIid = new Map(props.map((p) => [p.iid, p.value]));
  const cat = mapCategory(d.category);
  const dangerous = DANGEROUS_CATEGORIES.has(d.category ?? "");

  // mainSwitch：约定 prop.2.1（开关）。除了 withStatus，还必须真的拿到了这个叶子 ——
  // 状态容器按叶子稀疏（读失败 / 离线就没有），缺 2.1 是「没读到」而不是「已关」。
  const mainSwitchSpec = d.spec?.["prop.2.1"];
  const mainSwitch =
    withStatus &&
    mainSwitchSpec?.format === "bool" &&
    valueByIid.has("prop.2.1")
      ? {
          iid: "prop.2.1",
          current: Boolean(valueByIid.get("prop.2.1")),
        }
      : undefined;

  const allProps: DeviceProperty[] = withStatus
    ? Object.entries(d.spec ?? {})
        .filter(([iid]) => iid.startsWith("prop."))
        .map(([iid, spec]) => mapProp(iid, spec, valueByIid.get(iid)))
    : [];
  const statusKind: Device["statusKind"] = withStatus
    ? deviceStatusKind(d, mainSwitch?.current, valueByIid)
    : d.online
      ? "connected"
      : "offline";
  const meta = mapDeviceMeta(d);

  return {
    did: meta.did,
    name: meta.name,
    category: cat,
    // 设备页保留「未分配」分组：那是它自己的展示口径，与任务详情的括号无关
    room: meta.room ?? cleanRoom(d.room),
    online: d.online,
    statusText: humanDeviceStatus(
      d,
      withStatus ? valueByIid : new Map(),
      statusKind,
    ),
    statusKind,
    dangerous,
    mainSwitch,
    props: allProps,
  };
}

export async function realListDevices(): Promise<Device[]> {
  const r = await fetchMiotHome();
  const devices = r.data.devices;

  // 拉每个设备的属性 status；单个 2.5s 超时——超了就当空属性。
  // 并发上限 6 路：30+ 设备的大户型同时打出 30 个请求会触发 MiOT 云端 -704
  // 限频（同 uid 约 10 QPS），导致部分设备属性静默丢失。
  // 当前没有生产调用方：概览走 realListDevicesMeta，设备页走
  // realListDevicesFromState（读状态容器）。保留作容器链路失效时的回退路径，
  // 也仍被测试覆盖。
  const statusResults = await batchWithConcurrency(
    devices.map(
      (d) => () =>
        withTimeout(
          apiFetch<Normal<BackendDeviceStatus>>(
            `/api/miot/devices/${d.did}/status`,
          )
            .then((s) => s.data.properties)
            .catch(() => [] as BackendDeviceStatus["properties"]),
          2500,
          [] as BackendDeviceStatus["properties"],
        ),
    ),
    6,
  );

  return sortDevices(
    devices.map((d, i) => toDevice(d, statusResults[i], true)),
  );
}

/** 首屏用的轻量设备列表：只取设备元数据，不逐台打 /status。
 *
 * 概览页只需要设备名/分类/在线态（判有没有摄像头、给设备名映射），
 * 131 台设备逐台拉状态会拖到十几秒。完整状态由设备 tab 在后台补。 */
export async function realListDevicesMeta(): Promise<Device[]> {
  const r = await fetchMiotHome();
  return sortDevices(r.data.devices.map((d) => toDevice(d, [], false)));
}

interface BackendDeviceState {
  online: boolean | null;
  props: Record<string, unknown>;
}

/** 设备页用的完整属性：一次读状态容器快照，不逐台打 /status。
 *
 * 容器由启动对齐 + MiOT 属性推送维护，路径口径是 ``iot/device/<did>/prop/<iid>``，
 * 属性名不带 ``prop.`` 前缀，这里补齐后再交给 ``toDevice``。
 * 容器里没有的设备（刚重启还没对齐 / 离线）退回元数据的在线态展示 —— 不能把
 * “没有属性”当成“开关是关的”。 */
export async function realListDevicesFromState(): Promise<Device[]> {
  const [home, state] = await Promise.all([
    fetchMiotHome(),
    apiFetch<Normal<{ devices: Record<string, BackendDeviceState> }>>(
      "/api/miot/state/devices",
    ),
  ]);
  const byDid = state.data.devices ?? {};
  return sortDevices(
    home.data.devices.map((d) => {
      const s = byDid[d.did];
      const entries = Object.entries(s?.props ?? {});
      const props: BackendDeviceStatus["properties"] = entries.map(
        ([iid, value]) => ({
          iid: iid.startsWith("prop.") ? iid : `prop.${iid}`,
          value,
          code: 0,
        }),
      );
      // 容器里的在线态比 /home 元数据新；有就用它。
      const device =
        s && typeof s.online === "boolean" ? { ...d, online: s.online } : d;
      return toDevice(device, props, entries.length > 0);
    }),
  );
}

/** iid → 住户能读的名字。`prop_description` 是 miot spec 的英文原名，`description`
 *  是云端译好的「服务名 属性名」——先取英文原名再过 zhLabel 词表，表外原样回退
 *  （英文模式天然就是原文）。导出给日志页复用：同一个属性在两个页面必须同名。 */
export function specLabel(iid: string, spec: BackendPropSpec): string {
  return zhLabel(spec.prop_description || spec.description || iid);
}

/** 能力名：`prop.*` 与 `specLabel` 完全一致；`action.*` 在中文界面改取云端译名。
 *
 *  动作 spec 的 `prop_description` 是英文的人类可读名（``Play Text``），中文词表里
 *  没有，`specLabel` 只能原样回退——中文界面会露出英文。云端译名在 `description`，
 *  形如「服务名 动作名」，而设备名里通常已含服务名，剥掉前缀只留动作名；译名为空
 *  （老 spec）才回落 `specLabel`。
 *
 *  `description` 是后端按 zh-Hans 固定译好的、不随界面语言变，所以只有中文界面能
 *  用它——英文等其他界面仍走 `specLabel`（`prop_description` 本身就是英文）。
 *
 *  与 `specLabel` 一样导出给动作台账（活动流）复用：同一个能力在任务详情和活动流
 *  必须同名，否则住户拿两页的串对不上。 */
export function capabilityLabel(iid: string, spec: BackendPropSpec): string {
  if (!iid.startsWith("action.") || langKey() !== "zh") {
    return specLabel(iid, spec);
  }
  const full = spec.description?.trim();
  if (!full) return specLabel(iid, spec);
  const service = spec.service_description?.trim();
  if (service && full.startsWith(`${service} `)) {
    const rest = full.slice(service.length + 1).trim();
    if (rest) return rest;
  }
  return full;
}

/** spec + 值 → 一句话。分支与 mapProp 同源（bool / value_list / unit 三种），
 *  差别只在输出形态：mapProp 给的是控件（开关、下拉、滑杆），这里给的是文本。
 *  读不出意思时返回 null，由调用方回落成原始 JSON——不猜。 */
export function propValueText(
  spec: BackendPropSpec,
  value: unknown,
): string | null {
  if (value === null || value === undefined) return null;
  if (spec.format === "bool") {
    // 借枚举词表译「开/关」：bool 与枚举 On/Off 在同一个词表里不该有两种译法。
    return zhEnumValue(value ? "On" : "Off");
  }
  if (spec.value_list && spec.value_list.length > 0) {
    // 用字符串比对：台账的 value_json 过了一次 JSON 往返，数值与字符串的边界会漂。
    const hit = spec.value_list.find((v) => String(v.value) === String(value));
    // 值不在枚举里（固件 / 规格漂移）→ 不贴一个近似的名，交给回落。
    return hit ? zhEnumValue(hit.name) : null;
  }
  if (typeof value === "number") return `${value}${zhUnit(spec.unit) ?? ""}`;
  if (typeof value === "string") return value;
  return null;
}

function mapProp(
  iid: string,
  spec: BackendPropSpec,
  value: unknown,
): DeviceProperty {
  const label = specLabel(iid, spec);
  const unit = zhUnit(spec.unit);
  const writeable = !!spec.writeable;

  if (!writeable) {
    return {
      iid,
      label,
      type: "readonly",
      value: (value as DeviceProperty["value"]) ?? "—",
      unit,
    };
  }
  if (spec.format === "bool") {
    return {
      iid,
      label,
      type: "switch",
      value: Boolean(value ?? false),
    };
  }
  if (spec.value_list && spec.value_list.length > 0) {
    return {
      iid,
      label,
      type: "enum",
      value: (value as string | number) ?? spec.value_list[0]?.value,
      options: spec.value_list.map((v) => ({
        label: zhEnumValue(v.name),
        value: v.value,
      })),
    };
  }
  if (spec.value_range && spec.value_range.length >= 2) {
    return {
      iid,
      label,
      type: "number",
      value: Number(value ?? spec.value_range[0]),
      unit,
      min: spec.value_range[0],
      max: spec.value_range[1],
      step: spec.value_range[2] ?? 1,
    };
  }
  return {
    iid,
    label,
    type: "readonly",
    value: (value as DeviceProperty["value"]) ?? "—",
    unit,
  };
}

type StatusText = {
  offline: string;
  locked: string;
  unlocked: string;
  connected: string;
  off: string;
  running: string;
  sleepMode: string;
  autoMode: string;
  on: string;
};
const STATUS_TEXT: Record<string, StatusText> = {
  zh: {
    offline: "已离线",
    locked: "已锁",
    unlocked: "未锁",
    connected: "已连接",
    off: "关闭",
    running: "运行中",
    sleepMode: "睡眠档",
    autoMode: "自动档",
    on: "开着",
  },
  en: {
    offline: "Offline",
    locked: "Locked",
    unlocked: "Unlocked",
    connected: "Connected",
    off: "Off",
    running: "Running",
    sleepMode: "Sleep",
    autoMode: "Auto",
    on: "On",
  },
};

function lockStatusKind(
  d: BackendDevice,
  values: Map<string, unknown>,
): Device["statusKind"] {
  const stateProp = Object.entries(d.spec ?? {}).find(([, spec]) => spec.type_name === "door-state");
  if (stateProp) {
    const [iid, spec] = stateProp;
    const value = values.get(iid);
    const optionName = spec.value_list?.find((item) => item.value === value)?.name;
    if (optionName?.includes("Unlocked") || optionName?.includes("Ajar") || optionName?.includes("Not Close")) {
      return "unlocked";
    }
    if (optionName?.includes("Locked") || optionName?.includes("Closed Properly")) {
      return "locked";
    }
  }
  const v = values.get("prop.2.1");
  if (typeof v === "boolean") return v ? "locked" : "unlocked";
  return "connected";
}

function deviceStatusKind(
  d: BackendDevice,
  mainOn: boolean | undefined,
  values: Map<string, unknown>,
): Device["statusKind"] {
  if (!d.online) return "offline";
  if (mapCategory(d.category) === "lock") return lockStatusKind(d, values);
  if (mainOn === undefined) return "connected";
  return mainOn ? "on" : "off";
}

function humanDeviceStatus(
  d: BackendDevice,
  values: Map<string, unknown>,
  kind: Device["statusKind"],
): string {
  const s = STATUS_TEXT[langKey()] ?? STATUS_TEXT.zh;
  if (kind === "offline") return s.offline;
  if (kind === "locked") return s.locked;
  if (kind === "unlocked") return s.unlocked;
  if (kind === "connected") return s.connected;

  const cat = mapCategory(d.category);
  if (cat === "aircond") {
    if (kind === "off") return s.off;
    const t = values.get("prop.2.5") ?? values.get("prop.2.4");
    if (typeof t === "number") return `${t}°C`;
    return s.running;
  }
  if (cat === "purifier") {
    if (kind === "off") return s.off;
    const mode = values.get("prop.2.4");
    if (mode === 1) return s.sleepMode;
    if (mode === 0) return s.autoMode;
    return s.running;
  }
  return kind === "on" ? s.on : s.off;
}

export async function realControlDeviceProp(
  did: string,
  iid: string,
  value: number | string | boolean,
): Promise<void> {
  await apiFetch<Normal<unknown>>(`/api/miot/devices/${did}/control`, {
    method: "POST",
    body: JSON.stringify({ type: "set_property", iid, value }),
  });
}

// ── 场景 ──────────────────────────────────────────────────
export async function realListScenes(): Promise<Scene[]> {
  const r = await fetchMiotHome();
  return r.data.scenes.map((s) => ({ id: s.scene_id, name: s.scene_name }));
}

// ── 任务详情用：设备名 / 房间 / spec（不拉状态） ──────────────
export interface TaskDeviceMeta {
  did: string;
  name: string;
  /** 有房间时的房间名；未分配 / 脏值（纯数字 home_id）为 undefined。
   *
   *  任务详情据此决定要不要渲染括号。**不能复用 cleanRoom 的返回值**：它把
   *  「未分配」这个**设备页分组文案**当房间名返回，而详情页的括号语义是
   *  「这台设备在哪个房间」——没有真实房间时就不该出括号。 */
  room?: string;
  spec?: Record<string, BackendPropSpec>;
}

/** 一台设备的「展示元数据」取数口径：did / 名字 / 房间 / spec。
 *  设备页与任务详情都从这里取，避免哪天清洗规则改了只改一边。
 *  房间的**呈现**仍分两套：这里把未分配 / 脏值（纯数字 home_id）归成 undefined，
 *  设备页再 `meta.room ?? cleanRoom(d.room)` 回落进「未分配」分组——那是设备页
 *  的分组语义；详情页的括号只回答「这台设备在哪个房间」，没有就不画。 */
function mapDeviceMeta(d: BackendDevice): TaskDeviceMeta {
  const raw = d.room;
  return {
    did: d.did,
    name: cleanDeviceName(d.name),
    room: raw && !/^\d+$/.test(raw) ? raw : undefined,
    spec: d.spec,
  };
}

/** 任务详情把动作翻成人话要的全部目录：did → 名字/房间/spec + 场景表。
 *
 * 不复用 ``realListDevices``：那个会为**每台设备**打一次 /status（30+ 设备时几十个
 * 请求，受 MiOT 云端限频），而详情页只做文案翻译，一个状态都用不到。
 * 场景表直接复用 ``realListScenes``，两者共用 ``fetchMiotHome`` 的缓存 promise。 */
export async function realListDeviceMeta(): Promise<{
  devices: TaskDeviceMeta[];
  scenes: Scene[];
}> {
  const [r, scenes] = await Promise.all([fetchMiotHome(), realListScenes()]);
  return {
    devices: r.data.devices.map(mapDeviceMeta),
    scenes,
  };
}

export async function realTriggerScene(id: string): Promise<void> {
  await apiFetch<Normal<unknown>>(`/api/miot/scenes/${id}/trigger`, {
    method: "POST",
  });
}

// ── 摄像头 ────────────────────────────────────────────────
export async function realListCameras(): Promise<PerceptionCamera[]> {
  const r = await apiFetch<Normal<BackendCamera[]>>("/api/perception/devices");
  return r.data
    .filter((c) => c.device_type === "camera" || !c.device_type)
    .map((c) => ({
      did: c.did,
      name: c.name,
      roomName: c.room_name,
    }));
}

// ── 米家账号绑定 OAuth ────────────────────────────────────
// 流程跟 cli/src/miloco_cli/commands/account.py 同源：
//   ① POST /api/miot/bind → backend 返 oauth_url（小米授权页）
//   ② 用户浏览器打开 oauth_url 走授权 → 回调到
//      https://mico.api.mijia.tech/login_redirect 显示 base64 payload
//   ③ 用户复制 payload → 前端解 base64 → POST /api/miot/authorize {code, state}
// redirect_uri 写死小米域名（manager.py），webUI 无法直接拿到 code/state，
// 必须靠用户复制粘贴；这是小米 OAuth 的硬约束。
export async function realBindMiot(): Promise<{ oauthUrl: string }> {
  const r = await apiFetch<Normal<{ oauth_url: string }>>("/api/miot/bind", {
    method: "POST",
  });
  return { oauthUrl: r.data.oauth_url };
}

export async function realAuthorizeMiot(
  code: string,
  state: string,
): Promise<MiotAuthorizeResult> {
  const r = await apiFetch<
    Normal<{ account_changed?: boolean; scope_preserved?: boolean } | null>
  >("/api/miot/authorize", {
    method: "POST",
    body: JSON.stringify({ code, state }),
  });
  // 老后端不返回这两个字段（data 为 null）：取不到就按原行为走——当成换了账号、
  // 配置未保留，于是照旧跑选家流程。宁可多问一次，不要静默跳过而把配置丢了。
  return {
    accountChanged: r.data?.account_changed ?? true,
    scopePreserved: r.data?.scope_preserved ?? false,
  };
}

export async function realUnbindMiot(): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/miot/unbind", { method: "POST" });
}

// ── 米家 scope 家庭（多家庭启用/停用切换）──────────────────────
interface BackendScopeHome {
  home_id: string;
  home_name: string | null;
  in_use: boolean;
}

export async function realListScopeHomes(): Promise<ScopeHome[]> {
  const r = await apiFetch<Normal<BackendScopeHome[]>>("/api/miot/scope/homes");
  return r.data.map((h) => ({
    homeId: h.home_id,
    homeName: h.home_name ?? h.home_id,
    inUse: h.in_use,
  }));
}

export async function realSwitchScopeHome(homeId: string): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/miot/scope/homes", {
    method: "PUT",
    body: JSON.stringify({ home_id: homeId }),
  });
  // 写后立即 invalidate + 主动 prefetch homeCache:消除"PUT 后立即调 status.reload()
  // 但拿到 in-flight 旧 promise"的 race 窗口。invalidateMiotHomeCache 内部把 cache
  // 直接换成新一轮 fetch promise,新 caller 等的就是 PUT 后的数据。
  invalidateMiotHomeCache();
}

// ── 米家 scope 摄像头（启用 / 禁用全集）────────────────────────
// 飞书 docx WImSdXQHEobWMaxFWoxcUsBpnjz 设计规范：
//   - GET 返全部相机 + 状态（含已禁用）
//   - PUT in_use=false 时 backend 校验 did 必须存在；in_use=true 任意（清理脏数据）
interface BackendScopeCamera {
  did: string;
  name: string | null;
  room_name?: string | null;
  // 三个正交可用性指标。旧后端只有 is_online 时用它兜底 cloud+lan。
  cloud_online?: boolean;
  lan_reachable?: boolean;
  awake?: boolean | null;
  is_online: boolean;
  in_use: boolean;
  // 拾音存储偏好（在拾音白名单即 true，**默认 false**，opt-in）。false = 该相机声音
  // 完全不被处理。旧后端无此字段时兜底 false（默认关，与后端默认姿态一致）。
  voice_in_use?: boolean;
  perception_prompt?: string;
  connected: boolean;
  channel?: number;  // 通道号，用于多通道摄像头
  channel_count?: number;  // 通道总数；判多通道的权威信号（旧后端无则兜底 1）
  stream_error?: "cross_subnet_nat" | null;
}

export async function realListScopeCameras(): Promise<ScopeCamera[]> {
  const r = await apiFetch<Normal<BackendScopeCamera[]>>(
    "/api/miot/scope/cameras",
  );
  return r.data.map((c) => ({
    did: c.did,
    name: c.name ?? c.did,
    roomName: c.room_name ?? undefined,
    // 旧后端无三指标时用 is_online 兜底：cloud/lan 都取 is_online、awake 未知。
    cloudOnline: c.cloud_online ?? c.is_online,
    lanReachable: c.lan_reachable ?? c.is_online,
    awake: c.awake ?? null,
    inUse: c.in_use,
    voiceInUse: c.voice_in_use ?? false,
    perceptionPrompt: c.perception_prompt ?? "",
    connected: c.connected,
    channel: c.channel ?? 0,  // 传递通道号，默认为 0
    channelCount: c.channel_count ?? 1,  // 通道总数，判多通道用；旧后端兜底 1
    streamError: c.stream_error ?? undefined,
  }));
}

// 轻量刷新相机「云端 online」状态——list_cameras_with_state 只读内存缓存
// (_camera_info_dict),相机重新上线后该缓存不会自愈,网页刷新拉到的是旧值(一直显
// "已离线")。加载相机列表前先调这个,让在线状态真实。**走 /refresh_camera_online
// (只更新缓存元数据、不碰解码/流),不是 /refresh_miot_cameras(会过 update_camera_info
// 在共用 SDK 实例上重注册解码 → 瞬时卡流)**。
// 8s 节流:防住户连续刷新「此刻」页狂打米家云(米家 -704 限频);失败静默,调用方
// 仍能拿到上一份缓存,不阻断列表渲染。
let lastCamRefreshTs = 0;
const CAM_REFRESH_THROTTLE_MS = 8000;
export async function realRefreshCameraOnline(force = false): Promise<void> {
  const now = Date.now();
  // force = 手动刷新按钮:绕过 8s 节流(用户主动点应即时响应);自动加载(force=false)
  // 仍走节流,防列表频繁 / 并发加载狂打后端 → 米家云限频。
  if (!force && now - lastCamRefreshTs < CAM_REFRESH_THROTTLE_MS) return;
  lastCamRefreshTs = now;
  await apiFetch<Normal<unknown>>("/api/miot/refresh_camera_online");
}

export async function realToggleScopeCamera(
  dids: string[],
  inUse: boolean,
): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/miot/scope/cameras", {
    method: "PUT",
    body: JSON.stringify({
      items: dids.map((did) => ({ did, in_use: inUse })),
    }),
  });
  // 写后立即 invalidate + 主动 prefetch homeCache(同 switchScopeHome 同款消 race)。
  invalidateMiotHomeCache();
}

// 拾音开关走独立端点 PUT /api/miot/scope/cameras/voice（不复用相机启用端点：
// 拾音无投喂上限/离线校验、不重启感知引擎）。关闭 = mic-off：该相机声音完全不被处理
// （引擎入口剥离音频）。后端只接受对 in_use=true 相机的设置,
// 感知已关闭的相机会被拒（前端已把其开关置灰,这是二次兜底）。
// 不 invalidate homeCache:拾音状态只存在于 /scope/cameras,调用方 reload scopeCameras 即可。
export async function realToggleScopeCameraVoice(
  dids: string[],
  voiceInUse: boolean,
): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/miot/scope/cameras/voice", {
    method: "PUT",
    body: JSON.stringify({
      items: dids.map((did) => ({ did, voice_in_use: voiceInUse })),
    }),
  });
}

export async function realSetScopeCameraPrompt(
  did: string,
  text: string,
): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/miot/scope/cameras/prompt", {
    method: "PUT",
    body: JSON.stringify({ items: [{ did, prompt: text }] }),
  });
}

export async function realClearScopeCameraPrompt(did: string): Promise<void> {
  // did 走 query（?did=…），不带 body：DELETE body 语义未定义、易被代理丢弃。
  const qs = new URLSearchParams({ did }).toString();
  await apiFetch<Normal<unknown>>(`/api/miot/scope/cameras/prompt?${qs}`, {
    method: "DELETE",
  });
}

// ── 今天发生了什么(meaningful_events)───────────────────────

/** GET /api/events 返回单元(对齐后端 MeaningfulEvent Pydantic 模型). */
interface BackendMeaningfulEvent {
  event_id: string;
  timestamp: number;
  text: string;
  has_rule_hit?: boolean;
  has_suggestion?: boolean;
  has_asr?: boolean;
  snapshot_count: number;
  device_ids: string[];
  rule_names?: Record<string, string>;
  /** 服务端根据落盘文件后缀计算:"mp4" 视频路径 / "m4a" audio-only / null 未落盘. */
  clip_kind?: "mp4" | "m4a" | null;
  has_trace?: boolean;
  /** 任一 device 目录下有 ref.jpg → 本事件走了 Smart Crop,有全景参考帧可取. */
  has_ref?: boolean;
  visual_artifact_kind?: "video" | "images" | "audio" | "none";
  image_frame_counts?: Record<string, number>;
  has_audio_artifact?: boolean;
  has_feedback?: boolean;
  feedback_pack_path?: string | null;
  feedback_pack_size?: number | null;
}

/** 拉有意义事件列表。
 *
 *  `eventId` 是**按主键单查**那条路(反查动作的宿主事件):命中就返回那一条、不看时间窗,
 *  查不到返回空数组而不是报错——「没有这条事件」是正常答案。调用方是折叠视图里那枚
 *  「触发事件未加载」的 chip:它要的是**说实话**(那条事件在不在、在哪一刻),不是把它
 *  抓进列表,所以这里拿到的结果只用于提示、不并进 events。 */
export async function realListActivity(opts?: {
  since?: number;
  before?: number;
  limit?: number;
  offset?: number;
  eventId?: string;
}): Promise<ActivityEvent[]> {
  const params = new URLSearchParams();
  if (opts?.since !== undefined) params.set("since", String(opts.since));
  if (opts?.before !== undefined) params.set("before", String(opts.before));
  if (opts?.eventId) params.set("event_id", opts.eventId);
  params.set("limit", String(opts?.limit ?? 50));
  if (opts?.offset !== undefined) params.set("offset", String(opts.offset));
  const qs = params.toString();
  const resp = await apiFetch<Normal<{ events: BackendMeaningfulEvent[] }>>(
    qs ? `/api/events?${qs}` : "/api/events",
  );
  return resp.data.events.map(
    (e): ActivityEvent => ({
      id: e.event_id,
      timestamp: e.timestamp,
      text: e.text,
      has_rule_hit: e.has_rule_hit,
      has_suggestion: e.has_suggestion,
      has_asr: e.has_asr,
      snapshot_count: e.snapshot_count,
      device_ids: e.device_ids,
      rule_names: e.rule_names,
      clip_kind: e.clip_kind,
      has_trace: e.has_trace,
      has_ref: e.has_ref,
      visual_artifact_kind: e.visual_artifact_kind,
      image_frame_counts: e.image_frame_counts,
      has_audio_artifact: e.has_audio_artifact,
      has_feedback: e.has_feedback,
      feedback_pack_path: e.feedback_pack_path,
      feedback_pack_size: e.feedback_pack_size,
    }),
  );
}

// ── On-demand logs ──────────────────────────────────────────

export async function realListOnDemandLogs(opts?: {
  since?: number;
  before?: number;
  before_id?: string;
  limit?: number;
}): Promise<import("@/lib/types").OnDemandLogEntry[]> {
  const params = new URLSearchParams();
  if (opts?.since !== undefined) params.set("since", String(opts.since));
  if (opts?.before !== undefined) params.set("before", String(opts.before));
  if (opts?.before_id !== undefined) params.set("before_id", opts.before_id);
  params.set("limit", String(opts?.limit ?? 50));
  const qs = params.toString();
  const resp = await apiFetch<
    Normal<{ logs: import("@/lib/types").OnDemandLogEntry[] }>
  >(qs ? `/api/perception/on-demand-logs?${qs}` : "/api/perception/on-demand-logs");
  return resp.data.logs;
}

export function realOnDemandClipUrl(logId: string, deviceId: string): string {
  const token = resolveToken();
  const base = `/api/perception/on-demand-logs/${encodeURIComponent(logId)}/clip/${encodeURIComponent(deviceId)}`;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

export function realOnDemandImageUrl(
  logId: string,
  deviceId: string,
  frameIndex: number,
): string {
  const token = resolveToken();
  const base = `/api/perception/on-demand-logs/${encodeURIComponent(logId)}/images/${encodeURIComponent(deviceId)}/${frameIndex}`;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

export async function realSubmitOnDemandFeedback(
  logId: string,
  errorTypes: string[],
  feedbackText: string,
): Promise<{ pack_path: string; pack_size_bytes: number }> {
  const resp = await apiFetch<
    Normal<{ log_id: string; pack_path: string; pack_size_bytes: number }>
  >(`/api/perception/on-demand-logs/${encodeURIComponent(logId)}/feedback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      error_types: errorTypes,
      feedback_text: feedbackText,
    }),
  });
  return { pack_path: resp.data.pack_path, pack_size_bytes: resp.data.pack_size_bytes };
}

/**
 * 拼事件 clip mp4 URL,带 `?token=...` query 鉴权(<video> 无法设 Authorization header).
 * 后端 `verify_token_query_fallback` 支持 query token.
 *
 * clip = omni 上传给 LLM 的字节级 mp4(零重编):
 * - 视频路径:含 H264 + AAC
 * - audio-only 路径:仅 AAC(浏览器 <video> 控件能 render audio-only track)
 */
export function realEventClipUrl(event_id: string, device_id: string): string {
  const token = resolveToken();
  const base = `/api/events/${encodeURIComponent(event_id)}/clip/${encodeURIComponent(device_id)}`;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

export function realEventImageUrl(
  event_id: string,
  device_id: string,
  frame_index: number,
): string {
  const token = resolveToken();
  const base = `/api/events/${encodeURIComponent(event_id)}/images/${encodeURIComponent(device_id)}/${frame_index}`;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

/**
 * 拼事件全景参考帧 ref.jpg URL(同款 `?token=...` query 鉴权,<img> 也不能设 header).
 *
 * 仅 Smart Crop 事件有:该模式下送 LLM 的是裁切放大的局部视频 + 这张整帧参考图.
 * 调用方应先看 `event.has_ref` 再请求;非 crop 事件后端返 410.
 */
export function realEventRefUrl(
  event_id: string,
  device_id: string,
): string {
  const token = resolveToken();
  const base = `/api/events/${encodeURIComponent(event_id)}/ref/${encodeURIComponent(device_id)}`;
  return token ? `${base}?token=${encodeURIComponent(token)}` : base;
}

/**
 * 拉 Smart Crop 裁切区域坐标,用于在参考帧上画框.
 *
 * 后端从 omni_trace 里投影出来.410 = 「这台 device 这次没裁切」(非 crop 事件 /
 * 落到全景兜底 / 事件目录已被 cleanup 清),这是**预期结果不是错误**,所以在这里就折成
 * `null`,调用方拿 null 即可判定「无 crop」而不必 import ApiError 去认状态码
 * (组件层一律只依赖 `@/api` 门面).其余错误(网络抖动 / 5xx)照旧 reject,
 * 让调用方区分「确定没有」和「暂时没拿到」——前者隐藏参考卡,后者只是不画框.
 *
 * trace 读坏(裁过但坐标解不出来)后端走的是 500 而**不是** 410,正是为了落进后一档:
 * 参考帧还在盘上,不该因为少一个框就把整张卡藏掉.所以这里的 410 判定不能放宽成
 * `e.status >= 400`.
 */
export async function realEventCropMeta(
  event_id: string,
  device_id: string,
): Promise<EventCropMeta | null> {
  try {
    const resp = await apiFetch<{ data: EventCropMeta }>(
      `/api/events/${encodeURIComponent(event_id)}/crop/${encodeURIComponent(device_id)}`,
    );
    return resp.data;
  } catch (e) {
    if (e instanceof ApiError && e.status === 410) return null;
    throw e;
  }
}

/**
 * 订阅 `/api/events/stream` SSE,新事件来时 callback `(ActivityEvent)`.
 * 返回 unsubscribe 函数.
 *
 * 注:EventSource 也无法设 Authorization header,用 `?token=...` 兜底.
 *
 * onOpen 可选:**仅在断线后重连成功时**触发(EventSource 'open' 事件首次也会 fire,
 * 我们用 firstOpenSkipped 旗标跳过初次连接).调用方典型用法是借此 reload 一次列表,
 * 补回断开期间错过的事件(spec B13).
 *
 * S3 修复:首次 open 不触发 onOpen — 避免跟父组件的 initial fetchPage 重复;
 * 父组件已经在挂载时通过 useAsync(listActivity) 拉过一次列表了.
 */
export function realSubscribeEvents(
  onEvent: (e: ActivityEvent) => void,
  onOpen?: () => void,
): () => void {
  const token = resolveToken();
  const url = token
    ? `/api/events/stream?token=${encodeURIComponent(token)}`
    : "/api/events/stream";
  const es = new EventSource(url);
  let firstOpenSeen = false;
  if (onOpen) {
    es.addEventListener("open", () => {
      if (!firstOpenSeen) {
        firstOpenSeen = true; // 跳过首次连接,只在重连时回调
        return;
      }
      onOpen();
    });
  }
  es.addEventListener("new_event", (ev) => {
    try {
      const payload = JSON.parse(
        (ev as MessageEvent).data,
      ) as BackendMeaningfulEvent;
      onEvent({
        id: payload.event_id,
        timestamp: payload.timestamp,
        text: payload.text,
        has_rule_hit: payload.has_rule_hit,
        has_suggestion: payload.has_suggestion,
        has_asr: payload.has_asr,
        snapshot_count: payload.snapshot_count,
        device_ids: payload.device_ids,
        rule_names: payload.rule_names,
        clip_kind: payload.clip_kind,
        has_trace: payload.has_trace,
        has_ref: payload.has_ref,
        visual_artifact_kind: payload.visual_artifact_kind,
        image_frame_counts: payload.image_frame_counts,
        has_audio_artifact: payload.has_audio_artifact,
        has_feedback: payload.has_feedback,
        feedback_pack_path: payload.feedback_pack_path,
        feedback_pack_size: payload.feedback_pack_size,
      });
    } catch {
      // ignore malformed payload
    }
  });
  return () => es.close();
}

// ── 事件反馈 ────────────────────────────────────────────────
export async function realSubmitEventFeedback(
  eventId: string,
  errorTypes: string[],
  feedbackText: string,
  includeGallery: boolean,
): Promise<{
  uploaded: boolean;
  upload_key?: string;
  pack_path: string;
  pack_size_bytes: number;
}> {
  const resp = await apiFetch<
    Normal<{
      event_id: string;
      pack_path: string;
      pack_size_bytes: number;
      uploaded: boolean;
      upload_key: string | null;
    }>
  >("/api/admin/events/feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      event_id: eventId,
      error_types: errorTypes,
      feedback_text: feedbackText,
      include_gallery: includeGallery,
    }),
  });
  return {
    uploaded: resp.data.uploaded,
    upload_key: resp.data.upload_key ?? undefined,
    pack_path: resp.data.pack_path,
    pack_size_bytes: resp.data.pack_size_bytes,
  };
}

export async function realRevealDir(path: string): Promise<void> {
  await apiFetch<Normal<null>>("/api/admin/reveal-dir", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
}

// ── 唤醒 / 重启 ────────────────────────────────────────────
export async function realResumePerception(): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/perception/engine/start", {
    method: "POST",
  });
}

export async function realRestartPerception(): Promise<boolean> {
  const response = await apiFetch<Normal<{ running: boolean }>>("/api/perception/engine/restart", {
    method: "POST",
  });
  return response.data.running;
}

// ── Token 用量统计（用量 tab）─────────────────────────────────
// 数据全部来自 omni/MiMo 计费。backend 两个接口：
//   today      → /api/admin/token-usage/buckets  服务端按桶聚合（bin 分钟粒度）
//   week/month → /api/admin/token-usage/daily    按 date/model/base_url/type 聚合（滚动近 N 天）
// 这里把两种形态都归一成 Unit[] 再折算成 UsageStats。

// today：服务端已按 (时间桶 × model × base_url × type) 聚合，每行是一个桶的小计。
interface BucketRow {
  bucket_ms: number; // 桶起始 ms epoch
  model: string;
  base_url: string;
  type: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  video_tokens: number;
  audio_tokens: number;
}

interface DailyRow {
  date: string; // YYYY-MM-DD（backend 已按 localtime 归日）
  model: string;
  base_url: string;
  type: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  video_tokens: number;
  audio_tokens: number;
}

/** bucket / daily 聚合行的统一形态。 */
interface UsageUnit {
  model: string;
  /** 完整 URL 原文；'' = 老数据未记录（见 UsageRow.base_url）。 */
  base_url: string;
  type: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  video_tokens: number;
  audio_tokens: number;
}

/**
 * 今天的绝对时间窗 [startMs, endMs)。终点走日历取次日 00:00，而不是起点加固定 24 小时：
 * 带夏令时的浏览器时区下本地一天是 23 或 25 小时——回拨那天加 24 小时落在当天 23:00，
 * 最后一小时既查不到也画不出；前拨那天落到次日 01:00，把次日头一小时算进今日。两者都
 * 不报错，因为查询窗与桶骨架用同一个数、只是整体偏了。与 dailyTimeline 和近 7/30 天的
 * 查询窗共用同一条日历链（都靠 setDate 走日历，不减毫秒）。
 */
function todayWindow(): { startMs: number; endMs: number } {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  const end = new Date(start);
  end.setDate(end.getDate() + 1);
  return { startMs: start.getTime(), endMs: end.getTime() };
}

function emptyBreakdown(): TokenBreakdown {
  return { input: 0, output: 0, cache: 0, video: 0, audio: 0 };
}

function asCallType(t: string): UsageCallType {
  return t === "on_demand" ? "on_demand" : "realtime";
}

/** 把一个 Unit 的各模态计入 breakdown 累加器。 */
function accBreakdown(acc: TokenBreakdown, u: UsageUnit): void {
  acc.input += u.input_tokens || 0;
  acc.output += u.output_tokens || 0;
  acc.cache += u.cache_tokens || 0;
  acc.video += u.video_tokens || 0;
  acc.audio += u.audio_tokens || 0;
}

/** 总量口径：input 已含全部模态，故总 = input + output。 */
function breakdownTotal(b: TokenBreakdown): number {
  return b.input + b.output;
}

/** YYYY-MM-DD（本地时区，与 backend daily 的 localtime 归日对齐）。 */
function localDateStr(d: Date): string {
  const y = d.getFullYear();
  const m = `${d.getMonth() + 1}`.padStart(2, "0");
  const day = `${d.getDate()}`.padStart(2, "0");
  return `${y}-${m}-${day}`;
}

/** 空的时间序列桶。tokens 为口径总量，其余为分模态拆分（见 UsageTimelinePoint）。 */
function emptyPoint(ts: string): UsageTimelinePoint {
  return { ts, tokens: 0, text: 0, video: 0, audio: 0, output: 0, cache: 0, targets: [] };
}

/** 桶内按「模型名 + endpoint」找/建目标。分隔符用 \u001f：两者都可能含空格。 */
function targetOf(p: UsageTimelinePoint, model: string, baseUrl: string) {
  const key = `${model}\u001f${baseUrl}`;
  // 一个桶里的目标个数是「本周期用过几个 endpoint」，个位数，线性找足够
  let t = p.targets.find((x) => `${x.model}\u001f${x.base_url}` === key);
  if (!t) {
    t = { model, base_url: baseUrl, text: 0, video: 0, audio: 0, output: 0, cache: 0 };
    p.targets.push(t);
  }
  return t;
}

/**
 * 把一行聚合结果累加进某个桶。text 是 `input − video − audio` 的**残差**——后端未单列
 * image 模态，残差里含图片与系统提示，故它不是「纯文本」。残差规则与环形图共用
 * 同一个定义（textResidual），不在两处各写一遍。
 */
function accPoint(p: UsageTimelinePoint, r: UsageUnit): void {
  const video = r.video_tokens || 0;
  const audio = r.audio_tokens || 0;
  const input = r.input_tokens || 0;
  const output = r.output_tokens || 0;
  p.text += textResidual(input, video, audio);
  p.video += video;
  p.audio += audio;
  p.output += output;
  p.cache += r.cache_tokens || 0;
  p.tokens += input + output;

  // 同一份数值再落一份到所属目标上：桶字段与目标之和必须恒等，少加一处，浮层里
  // 各 endpoint 的数就与柱高对不上（且不会有任何报错）。
  const t = targetOf(p, r.model, r.base_url ?? "");
  t.text += textResidual(input, video, audio);
  t.video += video;
  t.audio += audio;
  t.output += output;
  t.cache += r.cache_tokens || 0;
}

/**
 * today：把服务端返回的桶行铺满一整天（00:00 → 次日 00:00），缺的桶补 0。
 * 服务端已按 bin 聚合，这里只负责对齐到整天的连续桶骨架。
 * 每桶除总量外一并保留分模态拆分，供时间分布图按模态堆叠。
 */
function bucketTimeline(
  rows: BucketRow[],
  binMinutes: number,
  // 必须与拼查询串用的是同一份：自己再取一次的话，跨本地午夜的那次刷新会「查昨天、
  // 铺今天」——服务端返回的是昨天的桶行，而骨架起点已是今天 00:00，每行算出的下标
  // 全为负、被下面的范围判断整体丢掉，于是图表切空态说「还没有用量」，而同一次返回
  // 的行没过骨架、直接进了合计，左栏与明细仍显示昨天一整天的数。
  win: { startMs: number; endMs: number },
): UsageTimelinePoint[] {
  const { startMs, endMs } = win;
  const binMs = Math.max(1, binMinutes) * 60_000;
  // 覆盖整天：按实际窗长算，夏令时切换那天不是 24 小时
  const n = Math.max(1, Math.ceil((endMs - startMs) / binMs));
  const buckets = Array.from({ length: n }, (_, i) =>
    emptyPoint(new Date(startMs + i * binMs).toISOString()),
  );
  for (const r of rows) {
    const idx = Math.floor((r.bucket_ms - startMs) / binMs);
    if (idx >= 0 && idx < n) accPoint(buckets[idx], r);
  }
  return buckets;
}

/** week/month：连续 N 天（含今天），缺数据的天补 0。同样保留分模态拆分。 */
function dailyTimeline(
  rows: DailyRow[],
  days: number,
  // 与算 since/until 用的是同一个 Date，理由同 bucketTimeline：各取各的话跨午夜那次
  // 刷新会最左挤掉一天、最右多出一个恒空的新日期。
  today: Date,
): UsageTimelinePoint[] {
  // 先按 date 聚成桶（同一天可有多行：model × base_url × type 各一行——同名模型挂
  // 两个 endpoint 时同一天就会多出行）
  const byDate = new Map<string, UsageTimelinePoint>();
  for (const r of rows) {
    let p = byDate.get(r.date);
    if (!p) {
      p = emptyPoint(r.date);
      byDate.set(r.date, p);
    }
    accPoint(p, r);
  }
  const out: UsageTimelinePoint[] = [];
  for (let i = days - 1; i >= 0; i--) {
    // 走日历而不是减毫秒：带夏令时的浏览器时区下，跨过 spring-forward 那天减 24 小时
    // 会落到前一天的 23:00，localDateStr 就返回错的一天，整周的格子从那天起集体错位、
    // 而且不报错。查询窗口那侧同法，两处共用同一条日历链。
    const d = new Date(today);
    d.setDate(d.getDate() - i);
    const hit = byDate.get(localDateStr(d));
    // ts 统一成 ISO，与 today 分支一致（byDate 的 key 是 YYYY-MM-DD，不能直接用）
    // 浅拷贝只换 ts；targets 与源共享同一个数组，此后只读不再累加
    out.push(hit ? { ...hit, ts: d.toISOString() } : emptyPoint(d.toISOString()));
  }
  return out;
}

/** Unit[] → UsageStats：汇总 totals、按调用类型聚合、按「模型名 + endpoint + 类型」出明细行。 */
function unitsToStats(
  period: UsagePeriod,
  units: UsageUnit[],
  timeline: UsageTimelinePoint[],
  // 顺序与后端 daily_date_range() 的返回一致（早, 晚）：两个同类型参数相邻时,顺序不一致
  // 就是个迟早会传反的坑,而传反了两个判据都还会「正常」返回 false。也不给默认值——
  // 漏传要在编译期报错,不能降级成那句提示永远不显示。
  dailyEarliestDate: string | null,
  dailyLatestDate: string | null,
): UsageStats {
  const totals = emptyBreakdown();
  let calls = 0;
  // 预置两种调用类型，保证 realtime / on_demand 都恒显示（无数据则为 0）。
  const byType = new Map<UsageCallType, UsageGroup>([
    [
      "realtime",
      { key: "realtime", calls: 0, tokens: 0, breakdown: emptyBreakdown() },
    ],
    [
      "on_demand",
      { key: "on_demand", calls: 0, tokens: 0, breakdown: emptyBreakdown() },
    ],
  ]);
  const rowMap = new Map<string, UsageRow>();

  for (const u of units) {
    accBreakdown(totals, u);
    calls += u.calls || 0;

    const tk = asCallType(u.type);
    const g = byType.get(tk)!;
    g.calls += u.calls || 0;
    accBreakdown(g.breakdown, u);
    g.tokens = breakdownTotal(g.breakdown);

    // key 含 base_url：模型身份是 (model, base_url)，只按模型名并行会把两个
    // endpoint 的用量合成一行，哪个 endpoint 用了多少就再也分不出来。
    // 分隔符用 \u001f 而不是空格：模型名与 URL 都可能含空格，用空格会让
    // ("a b", "c") 与 ("a", "b c") 撞同一个 key。
    const rk = `${u.model}\u001f${u.base_url ?? ""}\u001f${tk}`;
    let row = rowMap.get(rk);
    if (!row) {
      row = {
        model: u.model,
        base_url: u.base_url ?? "",
        type: tk,
        calls: 0,
        tokens: 0,
        breakdown: emptyBreakdown(),
      };
      rowMap.set(rk, row);
    }
    row.calls += u.calls || 0;
    accBreakdown(row.breakdown, u);
    row.tokens = breakdownTotal(row.breakdown);
  }

  // 每个出现过的 (模型, endpoint) 都补齐 realtime + on_demand 两行（缺的填 0），
  // 与 by_type 恒显示一致。按**对**补而不是只按模型名补——否则同名的两个 endpoint
  // 会共用一次补齐，其中一个缺失的调用类型永远不出现。
  // 注意：分隔符必须与主循环的 rowMap key 完全一致，否则 has() 命中失败会补出重复行。
  const seenPairs = new Map<string, { model: string; base_url: string }>();
  for (const r of rowMap.values()) {
    seenPairs.set(`${r.model}\u001f${r.base_url}`, {
      model: r.model,
      base_url: r.base_url,
    });
  }
  for (const { model, base_url } of seenPairs.values()) {
    for (const tk of ["realtime", "on_demand"] as UsageCallType[]) {
      const rk = `${model}\u001f${base_url}\u001f${tk}`;
      if (!rowMap.has(rk)) {
        rowMap.set(rk, {
          model,
          base_url,
          type: tk,
          calls: 0,
          tokens: 0,
          breakdown: emptyBreakdown(),
        });
      }
    }
  }

  // 明细排序：模型名按字母序分组；组内固定 realtime（实时感知）在前、on_demand（用户感知）在后。
  const typeRank = (t: string): number => (t === "realtime" ? 0 : 1);
  const rows = [...rowMap.values()].sort((a, b) => {
    if (a.model !== b.model) return a.model < b.model ? -1 : 1;
    // 同模型名的多个 endpoint 之间也要有确定顺序，否则每次刷新行序都可能跳
    if (a.base_url !== b.base_url) return a.base_url < b.base_url ? -1 : 1;
    return typeRank(a.type) - typeRank(b.type);
  });

  return {
    period,
    total_tokens: breakdownTotal(totals),
    calls,
    totals,
    by_type: [...byType.values()].sort((a, b) => b.tokens - a.tokens),
    rows,
    timeline,
    daily_earliest_date: dailyEarliestDate,
    daily_latest_date: dailyLatestDate,
  };
}

function bucketToUnit(b: BucketRow): UsageUnit {
  return { ...b };
}

function rowToUnit(d: DailyRow): UsageUnit {
  return { ...d };
}

// 请求级缓存：按 (period, bin) 合并并发请求 + 5s TTL，避免重复打较重的 token-usage
// 接口（同 fetchMiotHome 思路）。两个组件在取数：用量页（带周期与粒度）和首页那个
// 今日小读数——后者不传粒度、落到默认的 60，与用量页默认档**同键**，所以「合并并发
// 请求」这条至今仍在生效，不只是挡「切周期来回点」与自动刷新撞手动刷新。
const usageCache = new Map<string, { ts: number; p: Promise<UsageStats> }>();
const USAGE_TTL_MS = 5000;

/** 测试用：清空用量请求缓存，避免跨用例命中陈旧数据。 */
export function _resetUsageStatsCache(): void {
  usageCache.clear();
}

export function realGetUsageStats(
  period: UsagePeriod = "today",
  binMinutes = 60,
): Promise<UsageStats> {
  // bin 只对 today 生效（week/month 是按天的 daily rollup）。
  const key = period === "today" ? `today:${binMinutes}` : period;
  const hit = usageCache.get(key);
  if (hit && Date.now() - hit.ts < USAGE_TTL_MS) return hit.p;
  const p = fetchUsageStats(period, binMinutes);
  usageCache.set(key, { ts: Date.now(), p });
  // 失败时清掉缓存，避免一次错误锁死 TTL。
  p.catch(() => usageCache.delete(key));
  return p;
}

// 清除用量数据（实时表 + 日聚合），范围由 opts 决定：可限时间、可限「模型名 + endpoint」，
// 都不给才是全清。清完顺手失效请求级缓存，确保下次取到的是删后的数。
export async function realClearUsageData(
  opts: {
    sinceMs?: number | null;
    model?: string;
    baseUrl?: string;
    /**
     * 界面**已经显示给用户**的那个「连带删除哪一天」（YYYY-MM-DD）。
     * 日表的日期按盒子的时区写入，而这句话是浏览器按自己的时区算的，两者能差一天，
     * 且差错的方向可能是「实际删的比说的更多」。带上它，后端就以界面说的那天为准。
     */
    fromDate?: string | null;
  } = {},
): Promise<void> {
  // 三者都不传 = 全清。始终带上 body，语义显式。
  // model / base_url 必须成对：只给一半时直接抛，不发请求——把半个目标丢掉
  // 会让「清这一项」静默变成「清所有模型」，是这里最坏的失败方向。
  // 判定一律用 !== undefined：base_url 空串是合法目标（v3 之前的老数据未记录来源）。
  const hasModel = opts.model !== undefined;
  const hasUrl = opts.baseUrl !== undefined;
  if (hasModel !== hasUrl) {
    throw new Error(
      `clearUsageData: model 与 base_url 必须同时给（model=${String(opts.model)} ` +
        `baseUrl=${String(opts.baseUrl)}）`,
    );
  }
  const hasTarget = hasModel && hasUrl;
  await apiFetch<Normal<unknown>>("/api/admin/token-usage/clear", {
    method: "POST",
    body: JSON.stringify({
      since_ms: opts.sinceMs ?? null,
      model: hasTarget ? opts.model : null,
      base_url: hasTarget ? opts.baseUrl : null,
      from_date: opts.sinceMs == null ? null : (opts.fromDate ?? null),
    }),
  });
  _resetUsageStatsCache();
}

// ── omni 模型配置（「模型」页内读/写，多档案切换） ──────────────────
// GET 拿 {active, profiles}（api_key 打码）；写操作回写 config.json，感知下个推理周期热生效。
export async function realGetOmniConfig(): Promise<OmniConfigState> {
  const r = await apiFetch<Normal<OmniConfigState>>("/api/admin/omni-config");
  return r.data;
}

// 保存一套配置(upsert 档案)。api_key 留空=沿用该档案原 key;activate=false 只入列表不激活。
export async function realUpdateOmniConfig(
  input: OmniConfigUpdate,
): Promise<OmniConfigState> {
  const body: Record<string, string | boolean> = {
    label: input.label,
    model: input.model,
    base_url: input.base_url,
  };
  if (input.api_key) body.api_key = input.api_key;
  if (input.original_label !== undefined)
    body.original_label = input.original_label;
  if (input.activate !== undefined) body.activate = input.activate;
  const r = await apiFetch<Normal<OmniConfigState>>("/api/admin/omni-config", {
    method: "PUT",
    body: JSON.stringify(body),
  });
  return r.data;
}

// 切换当前生效配置为某套已存档案。
export async function realActivateOmniConfig(
  ref: OmniProfileRef,
): Promise<OmniConfigState> {
  const r = await apiFetch<Normal<OmniConfigState>>(
    "/api/admin/omni-config/activate",
    { method: "POST", body: JSON.stringify(ref) },
  );
  return r.data;
}

// 删除一套已存档案（不影响当前生效配置）。
export async function realDeleteOmniConfig(
  ref: OmniProfileRef,
): Promise<OmniConfigState> {
  const r = await apiFetch<Normal<OmniConfigState>>(
    "/api/admin/omni-config/delete",
    { method: "POST", body: JSON.stringify(ref) },
  );
  return r.data;
}

// 停用当前生效模型:回未配态 + 软停感知,但保留档案(可再启用)。
export async function realDeactivateOmniConfig(
  ref: OmniProfileRef,
): Promise<OmniConfigState> {
  const r = await apiFetch<Normal<OmniConfigState>>(
    "/api/admin/omni-config/deactivate",
    { method: "POST", body: JSON.stringify(ref) },
  );
  return r.data;
}

// ── 升级检测 / 一键升级 ──────────────────────────────────────────────
// check：打开页面查一次（后端缓存数小时，GitHub 不可达时 reachable=false，不报错）。
export async function realUpgradeCheck(force = false): Promise<UpgradeCheck> {
  // force=true：用户手动「检查更新」，后端跳过服务端缓存现查一次。
  const r = await apiFetch<Normal<UpgradeCheck>>(
    `/api/admin/upgrade/check${force ? "?force=true" : ""}`,
  );
  return r.data;
}

// run：仅 release 部署可用；后端 detached 起官方 install.sh 覆盖安装并重启服务。
// 返回值前端不消费（进度靠轮询 /upgrade/status 判定），故 void。
export async function realTriggerUpgrade(): Promise<void> {
  await apiFetch<Normal<unknown>>("/api/admin/upgrade/run", {
    method: "POST",
  });
}

// 升级中轮询：解析 upgrade.log 得到当前阶段 / 终态（done/failed）。
export async function realUpgradeStatus(): Promise<UpgradeStatus> {
  const r = await apiFetch<Normal<UpgradeStatus>>("/api/admin/upgrade/status");
  return r.data;
}

// 关闭 banner = 把该版本记为「已确认」，持久化到后端（不放浏览器）。之后该版本 banner 不再出现。
export async function realDismissUpgrade(version: string): Promise<void> {
  await apiFetch<Normal<unknown>>(
    `/api/admin/upgrade/dismiss?version=${encodeURIComponent(version)}`,
    { method: "POST" },
  );
}

// 拉取某 Base URL 下可用模型列表（供模型下拉）。api_key 留空则用同 base_url 已存 key。
export async function realListOmniModels(input: {
  base_url: string;
  api_key?: string;
  label?: string;
}): Promise<OmniModelsResult> {
  const body: Record<string, string> = { base_url: input.base_url };
  if (input.api_key) body.api_key = input.api_key;
  if (input.label) body.label = input.label;
  const r = await apiFetch<Normal<OmniModelsResult>>(
    "/api/admin/omni-config/models",
    { method: "POST", body: JSON.stringify(body) },
  );
  return r.data;
}

// 测试连接：用表单值（api_key 留空则测已保存的 key）发一次 GET /models 探测。
export async function realTestOmniConfig(
  input: OmniConfigUpdate,
): Promise<OmniTestResult> {
  const body: Record<string, string> = {
    label: input.label,
    model: input.model,
    base_url: input.base_url,
  };
  if (input.api_key) body.api_key = input.api_key;
  const r = await apiFetch<Normal<OmniTestResult>>(
    "/api/admin/omni-config/test",
    { method: "POST", body: JSON.stringify(body) },
  );
  return r.data;
}

// 用户主动触发一次 omni probe(跳过熔断剩余 backoff),返回 OmniConfigState 含新 health。
export async function realRetryOmniProbe(): Promise<OmniConfigState> {
  const r = await apiFetch<Normal<OmniConfigState>>(
    "/api/admin/omni-config/retry",
    { method: "POST" },
  );
  return r.data;
}

// 订阅 /api/admin/omni-config/stream SSE:熔断器状态变化 → 推送 OmniHealth 快照。
// 首次连上即会推一次当前状态。返回 unsubscribe 函数。
//
// onOpen 可选:**仅在断线后重连成功时**触发(EventSource 'open' 事件首次也会 fire,
// firstOpenSeen 旗标跳过初次连接)。调用方典型用法是借此 refetch 一次 omni-config,
// 因为 backend 重启后 config 字段(label/model/base_url)可能变但 SSE 不推 config。
export function realSubscribeOmniHealth(
  onHealth: (h: OmniHealth) => void,
  onOpen?: () => void,
): () => void {
  const token = resolveToken();
  const url = token
    ? `/api/admin/omni-config/stream?token=${encodeURIComponent(token)}`
    : "/api/admin/omni-config/stream";
  const es = new EventSource(url);
  let firstOpenSeen = false;
  if (onOpen) {
    es.addEventListener("open", () => {
      if (!firstOpenSeen) {
        firstOpenSeen = true;
        return;
      }
      onOpen();
    });
  }
  es.addEventListener("omni_health", (ev) => {
    try {
      const payload = JSON.parse((ev as MessageEvent).data) as OmniHealth;
      onHealth(payload);
    } catch {
      // 忽略解析失败,后端保证 payload 结构。
    }
  });
  return () => es.close();
}

async function fetchUsageStats(
  period: UsagePeriod,
  binMinutes: number,
): Promise<UsageStats> {
  if (period === "today") {
    // 服务端按 bin 桶聚合（响应大小由桶数封顶，不随事件数增长，不会触顶截断）。
    // 显式传 client 本地的今日窗口，并把同一份对象交给骨架：起止都锚在同一绝对时刻，
    // 既避免浏览器/服务器时区不一致时今日早段被静默丢弃，也让两侧在夏令时切换那天一起
    // 用 23 或 25 小时。取一次传下去、不各取各的——理由见 bucketTimeline 的入参说明。
    const win = todayWindow();
    const { startMs, endMs } = win;
    const r = await apiFetch<
      Normal<{
        rows: BucketRow[];
        total: number;
        daily_earliest_date?: string | null;
        daily_latest_date?: string | null;
      }>
    >(
      `/api/admin/token-usage/buckets?bin=${binMinutes}` +
        `&since=${startMs}&until=${endMs}`,
    );
    const rows = r.data.rows ?? [];
    return unitsToStats(
      period,
      rows.map(bucketToUnit),
      bucketTimeline(rows, binMinutes, win),
      r.data.daily_earliest_date ?? null,
      r.data.daily_latest_date ?? null,
    );
  }

  // week / month：滚动近 N 天（含今天）的 daily 聚合
  const days = period === "week" ? 7 : 30;
  const until = new Date();
  until.setHours(0, 0, 0, 0);
  const since = new Date(until);
  since.setDate(since.getDate() - (days - 1)); // 走日历，见 dailyTimeline 的说明
  const qs = `since=${localDateStr(since)}&until=${localDateStr(until)}`;
  const r = await apiFetch<
    Normal<{
      rows: DailyRow[];
      total: number;
      daily_earliest_date?: string | null;
      daily_latest_date?: string | null;
    }>
  >(`/api/admin/token-usage/daily?${qs}`);
  const rows = r.data.rows ?? [];
  return unitsToStats(
    period,
    rows.map(rowToUnit),
    dailyTimeline(rows, days, until),
    r.data.daily_earliest_date ?? null,
    r.data.daily_latest_date ?? null,
  );
}

// ── 任务（task）─────────────────────────────────────────────
// summary 视图 = task 基础字段 + record 进度摘要（window=day：progress 走 snapshot，
// duration/event 走今日累计）。derived 形态按 kind 多态，原样透传给 UI 自行解读。
// TaskSummaryView 继承 TaskFullView，除基础字段 + record 外，本就带驱动规则
// （rule_briefs）/ paused_at；一并映射，详情抽屉直接复用列表数据，
// 不再单独拉 GET /api/tasks/{id}。
interface BackendAction {
  did: string;
  iid: string;
  value?: unknown;
  // 形态没有保证：task 边界槽在后端是 list[dict]，内层 params 可以是任意 JSON。
  // 与 TaskAction.params 保持同一口径，别在这里给调用方「一定是数组」的错觉。
  params?: unknown;
  idempotent?: boolean;
  cooldown_minutes?: number | null;
}

interface BackendTaskSummary {
  task_id: string;
  description: string;
  status: "active" | "paused";
  paused_at?: string | null;
  created_at: string;
  runtime_state?: "off" | "on";
  rule_briefs?: {
    rule_id: string;
    name?: string;
    enabled?: boolean;
    query: string;
    direction?: TaskRuleDirection;
    source_type?: TaskRuleSourceType;
    actions_desc?: string[];
  }[];
  actions?: {
    on_enter_execution_mode?: "sequential" | "parallel_by_device";
    on_exit_execution_mode?: "sequential" | "parallel_by_device";
    on_target_execution_mode?: "sequential" | "parallel_by_device";
    on_enter_actions?: BackendAction[];
    on_enter_desc?: string | null;
    on_exit_actions?: BackendAction[];
    on_exit_desc?: string | null;
    on_target_actions?: BackendAction[];
    on_target_desc?: string | null;
  } | null;
  record: {
    kind: "progress" | "duration" | "event";
    completed: boolean;
    active_session: { started_at: string; elapsed_minutes: number } | null;
    window_remaining: { seconds: number; display: string } | null;
    derived: Record<string, unknown>;
  } | null;
}

function mapTaskAction(a: BackendAction): TaskAction {
  return {
    did: a.did,
    iid: a.iid,
    value: a.value,
    params: a.params ?? null,
    idempotent: a.idempotent,
    cooldownMinutes: a.cooldown_minutes ?? null,
  };
}

export async function realListTasks(): Promise<Task[]> {
  const r = await apiFetch<Normal<BackendTaskSummary[]>>(
    "/api/tasks/summary?window=day",
  );
  return (r.data ?? []).map((t) => ({
    taskId: t.task_id,
    description: t.description,
    status: t.status,
    pausedAt: t.paused_at ?? null,
    createdAt: t.created_at,
    runtimeState: t.runtime_state ?? "off",
    ruleBriefs: (t.rule_briefs ?? []).map((b) => ({
      ruleId: b.rule_id,
      name: b.name ?? "",
      enabled: b.enabled ?? true,
      query: b.query,
      direction: b.direction ?? "enter",
      sourceType: b.source_type ?? "omni",
      actionsDesc: b.actions_desc ?? [],
    })),
    // 六个槽恒有。后端漏传时归一成"全空"而不是 null —— 调用方据此决定整个分区
    // 渲不渲染, 留一个可空类型只会换来一句永真的判断
    actions: {
      // 老后端不带这些字段：缺省即旧行为（全串行）。三个槽各自读自己的列。
      onEnterExecutionMode:
        t.actions?.on_enter_execution_mode === "parallel_by_device"
          ? "parallel_by_device"
          : "sequential",
      onExitExecutionMode:
        t.actions?.on_exit_execution_mode === "parallel_by_device"
          ? "parallel_by_device"
          : "sequential",
      onTargetExecutionMode:
        t.actions?.on_target_execution_mode === "parallel_by_device"
          ? "parallel_by_device"
          : "sequential",
      onEnterDesc: t.actions?.on_enter_desc ?? null,
      onExitDesc: t.actions?.on_exit_desc ?? null,
      onTargetDesc: t.actions?.on_target_desc ?? null,
      onEnterActions: (t.actions?.on_enter_actions ?? []).map(mapTaskAction),
      onExitActions: (t.actions?.on_exit_actions ?? []).map(mapTaskAction),
      onTargetActions: (t.actions?.on_target_actions ?? []).map(mapTaskAction),
    },
    record: t.record
      ? {
          kind: t.record.kind,
          completed: t.record.completed,
          activeSession: t.record.active_session
            ? {
                startedAt: t.record.active_session.started_at,
                elapsedMinutes: t.record.active_session.elapsed_minutes,
              }
            : null,
          windowRemaining: t.record.window_remaining
            ? {
                seconds: t.record.window_remaining.seconds,
                display: t.record.window_remaining.display,
              }
            : null,
          derived: t.record.derived ?? {},
        }
      : null,
  }));
}

export async function realSetTaskEnabled(
  taskId: string,
  enabled: boolean,
): Promise<void> {
  await apiFetch<Normal<unknown>>(
    `/api/tasks/${encodeURIComponent(taskId)}/${enabled ? "enable" : "disable"}`,
    { method: "POST" },
  );
}

// 住户手动删除按"主动放弃"记入终止审计（reason=abandoned）。
export async function realDeleteTask(taskId: string): Promise<void> {
  await apiFetch<Normal<unknown>>(
    `/api/tasks/${encodeURIComponent(taskId)}?reason=abandoned`,
    { method: "DELETE" },
  );
}

// 改任务描述（PATCH /api/tasks/{id}）。
export async function realUpdateTaskDescription(
  taskId: string,
  description: string,
): Promise<void> {
  await apiFetch<Normal<unknown>>(
    `/api/tasks/${encodeURIComponent(taskId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ description }),
    },
  );
}

// 改某个动作槽的执行方式（PATCH /api/tasks/{id}/actions）。
// 只带真正改过的槽：后端是 partial 语义，没传的槽保持原样。
export async function realUpdateTaskExecutionModes(
  taskId: string,
  modes: Partial<Record<"enter" | "exit" | "target", ActionExecutionMode>>,
): Promise<void> {
  const body: Record<string, string> = {};
  for (const slot of ["enter", "exit", "target"] as const) {
    const mode = modes[slot];
    if (mode) body[`on_${slot}_execution_mode`] = mode;
  }
  await apiFetch<Normal<unknown>>(
    `/api/tasks/${encodeURIComponent(taskId)}/actions`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

// 改规则触发条件文本（PATCH /api/rules/{id}）。
// condition 走部分更新：只带 query，perceive_device_ids（感知设备）由 backend
// 保留原值——住户在 Web 上只改"什么情况算命中"，不动看哪几个摄像头。
// backend patch_rule 落库成功后会重新 add_rule 进 RuleRunner，新条件即时生效。
export async function realUpdateRuleQuery(
  ruleId: string,
  query: string,
): Promise<void> {
  await apiFetch<Normal<unknown>>(
    `/api/rules/${encodeURIComponent(ruleId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ condition: { query } }),
    },
  );
}
