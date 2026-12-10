/**
 * 契约测试 — backend → 前端类型层的解析。
 *
 * 覆盖:
 * - realListActivity:GET /api/events(meaningful_events)字段映射 + 分页 query
 * - realGetUsageStats:GET /api/admin/token-usage/{buckets,daily} 折算
 * - realEventRefUrl / realEventCropMeta:Smart Crop 参考帧 URL + crop 坐标契约
 * - 任务详情写接口:PATCH /api/tasks/{id}(描述)、PATCH /api/rules/{id}(触发条件)
 *
 * 不连真 backend:vi 拦截 fetch,伪造 NormalResponse 形状;afterEach 还原原 fetch.
 */

import { describe, it, expect, vi, afterEach } from "vitest";
import i18n from "@/i18n";
import { ApiError } from "@/api/client";
import {
  realListActivity,
  realListDevices,
  realListDevicesMeta,
  realListDevicesFromState,
  realListDeviceMeta,
  _resetMiotHomeCache,
  realGetUsageStats,
  realGetOmniConfig,
  realUpdateOmniConfig,
  realActivateOmniConfig,
  realDeleteOmniConfig,
  realListOmniModels,
  realTestOmniConfig,
  realEventRefUrl,
  realEventCropMeta,
  realUpdateRuleQuery,
  realUpdateTaskDescription,
  realUpdateTaskExecutionModes,
  realListTasks,
  _resetUsageStatsCache,
} from "@/api/real";

// 这些用例直接覆写 globalThis.fetch(非 vi.spyOn),vi.restoreAllMocks() 只还原
// spy 不还原直接赋值——不显式存/还原会让最后一个 mock 泄漏到后续测试文件(同进程
// 跑时拿到脏 fetch)。存原引用,afterEach 里还原。
const originalFetch = globalThis.fetch;

afterEach(() => {
  vi.restoreAllMocks();
  globalThis.fetch = originalFetch;
  i18n.changeLanguage("zh");
  _resetUsageStatsCache(); // 清掉用量请求级缓存，保证用例间隔离
  _resetMiotHomeCache(); // 同一个 5s TTL 缓存：不清的话改 mock 也不生效
});

/**
 * 通用 fetch mock：根据 url 返一份预设响应。
 * matches 可以包含部分 url 字符串（substring 匹配）。
 */
function mockFetchByUrl(matches: Record<string, unknown>) {
  // 直接覆写 globalThis.fetch（避免 spy 在 ESM + node 内置 fetch 下捕获不到的边界）
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    for (const [key, body] of Object.entries(matches)) {
      if (url.includes(key)) {
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
    }
    return new Response("{}", { status: 404 });
  }) as unknown as typeof fetch;
}

/** 单接口 events list 形状的 fetch mock(realListActivity 用). */
function mockFetch(events: unknown[]) {
  globalThis.fetch = vi.fn(async () =>
    new Response(
      JSON.stringify({
        code: 0,
        message: "ok",
        data: { events },
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    ),
  ) as unknown as typeof fetch;
}

describe("realListDevices — device status contract", () => {
  it("maps lock warning state to statusKind independently from localized statusText", async () => {
    mockFetchByUrl({
      "/api/miot/home": {
        code: 0,
        message: "ok",
        data: {
          devices: [
            {
              did: "lock-1",
              name: "Front Door",
              online: true,
              model: "lock.model",
              room: "Entry",
              category: "lock",
              spec: {
                "prop.2.1": {
                  format: "uint8",
                  type_name: "door-state",
                  value_list: [
                    { name: "Locked", value: 1 },
                    { name: "Unlocked", value: 2 },
                  ],
                },
              },
            },
          ],
          areas: [],
          scenes: [],
          persons: [],
        },
      },
      "/api/miot/devices/lock-1/status": {
        code: 0,
        message: "ok",
        data: { properties: [{ iid: "prop.2.1", value: 2, code: 0 }] },
      },
    });

    await i18n.changeLanguage("en");
    const devices = await realListDevices();
    expect(devices[0]).toMatchObject({
      statusText: "Unlocked",
      statusKind: "unlocked",
    });
  });
});

describe("realListActivity — /api/events 契约", () => {
  it("BackendMeaningfulEvent → ActivityEvent 字段映射", async () => {
    mockFetch([
      {
        event_id: "e1",
        timestamp: 1780374052720,
        text: "[感知引擎]规则提醒：\n1. 来自：客厅。触发条件：用户是否久坐超过1小时。触发原因：x。",
        has_rule_hit: true,
        has_suggestion: false,
        has_asr: false,
        snapshot_count: 3,
        device_ids: ["cam_living_01"],
        rule_names: { r1: "[sitting_reminder] 坐姿监测" },
        has_trace: true,
        has_ref: true,
      },
    ]);

    const events = await realListActivity();
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      id: "e1",
      timestamp: 1780374052720,
      snapshot_count: 3,
      device_ids: ["cam_living_01"],
      has_rule_hit: true,
      rule_names: { r1: "[sitting_reminder] 坐姿监测" },
      has_trace: true,
      has_ref: true,
    });
  });

  it("老 backend 不返 has_ref → undefined(前端据此不渲染参考卡,不是 false 也不报错)", async () => {
    mockFetch([
      {
        event_id: "e-old",
        timestamp: 1780374052720,
        text: "x",
        snapshot_count: 1,
        device_ids: ["cam_1"],
      },
    ]);
    const events = await realListActivity();
    expect(events[0].has_ref).toBeUndefined();
  });

  it("空 events 数组返空列表", async () => {
    mockFetch([]);
    const events = await realListActivity();
    expect(events).toEqual([]);
  });

  it("query 参数透传(since/before/limit/offset)", async () => {
    const calls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      calls.push(typeof input === "string" ? input : input.toString());
      return new Response(
        JSON.stringify({ code: 0, message: "ok", data: { events: [] } }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }) as unknown as typeof fetch;

    await realListActivity({
      since: 1780000000000,
      before: 1780999999999,
      limit: 100,
      offset: 50,
    });
    expect(calls[0]).toContain("since=1780000000000");
    expect(calls[0]).toContain("before=1780999999999");
    expect(calls[0]).toContain("limit=100");
    expect(calls[0]).toContain("offset=50");
  });
});

describe("Smart Crop 参考帧契约 — realEventRefUrl / realEventCropMeta", () => {
  // resolveToken 读 window.__MILOCO_TOKEN__(backend SPA handler 注入),用例间要还原,
  // 否则带 token 的用例会污染后面断言"裸路径"的用例。
  const originalToken = window.__MILOCO_TOKEN__;
  afterEach(() => {
    window.__MILOCO_TOKEN__ = originalToken;
  });

  it("无 token 时是裸路径(<img> 不能设 header,所以只能走 query)", () => {
    window.__MILOCO_TOKEN__ = undefined;
    expect(realEventRefUrl("e1", "cam_1")).toBe("/api/events/e1/ref/cam_1");
  });

  it("有 token 时拼 ?token=,且 event/device/token 都过 encodeURIComponent", () => {
    window.__MILOCO_TOKEN__ = "tok/en+1";
    expect(realEventRefUrl("e 1", "cam#1")).toBe(
      "/api/events/e%201/ref/cam%231?token=tok%2Fen%2B1",
    );
  });

  it("占位 token 未被注入时不当真 token 用(不拼 query)", () => {
    window.__MILOCO_TOKEN__ = "__MILOCO_INJECT_TOKEN_HERE__";
    expect(realEventRefUrl("e1", "cam_1")).toBe("/api/events/e1/ref/cam_1");
  });

  it("realEventCropMeta：解出 region / frame_size / crop 短边", async () => {
    mockFetchByUrl({
      "/api/events/e1/crop/cam_1": {
        code: 0,
        message: "ok",
        data: {
          region_xyxy: [430, 122, 590, 318],
          frame_size_wh: [640, 360],
          crop_short_edge: 360,
        },
      },
    });
    const crop = await realEventCropMeta("e1", "cam_1");
    expect(crop).not.toBeNull();
    expect(crop!.region_xyxy).toEqual([430, 122, 590, 318]);
    expect(crop!.frame_size_wh).toEqual([640, 360]);
    expect(crop!.crop_short_edge).toBe(360);
  });

  it("410(这台 device 本次没裁切 / trace 已清)→ resolve null,不当异常抛", async () => {
    // 410 是**预期结果**:调用方拿 null 就能判定「无 crop」并整卡不渲染,
    // 不必 import ApiError 去认状态码(组件只依赖 @/api 门面).
    globalThis.fetch = vi.fn(async () =>
      new Response(
        JSON.stringify({ code: 1, message: "crop meta not available" }),
        { status: 410, headers: { "Content-Type": "application/json" } },
      ),
    ) as unknown as typeof fetch;

    await expect(realEventCropMeta("e1", "cam_1")).resolves.toBeNull();
  });

  it("非 410 错误照旧 reject——「没问出来」不能和「确定没有」混成同一个 null", async () => {
    globalThis.fetch = vi.fn(async () =>
      new Response(JSON.stringify({ code: 1, message: "boom" }), {
        status: 500,
        headers: { "Content-Type": "application/json" },
      }),
    ) as unknown as typeof fetch;

    await expect(realEventCropMeta("e1", "cam_1")).rejects.toBeInstanceOf(ApiError);
  });

  it("500 crop meta unreadable(裁过但 trace 读坏)→ reject,不折成 null", async () => {
    // 后端刻意用 500 而非 410 表达这一档:ref.jpg 还在盘上,折成 null 会让
    // RefFrameCard 把整张参考卡藏掉,丢的信息远多于少画一个框。
    // 与上一条的区别只在 message —— 单独立一条是为了钉住这个后端契约:
    // 哪天有人把它改回 410 图省事,这里会红。
    globalThis.fetch = vi.fn(async () =>
      new Response(JSON.stringify({ code: 1, message: "crop meta unreadable" }), {
        status: 500,
        headers: { "Content-Type": "application/json" },
      }),
    ) as unknown as typeof fetch;

    await expect(realEventCropMeta("e1", "cam_1")).rejects.toBeInstanceOf(ApiError);
  });

  it("404(event/device 不存在)也 reject,不折成 null", async () => {
    globalThis.fetch = vi.fn(async () =>
      new Response(JSON.stringify({ code: 1, message: "not found" }), {
        status: 404,
        headers: { "Content-Type": "application/json" },
      }),
    ) as unknown as typeof fetch;

    await expect(realEventCropMeta("e1", "cam_1")).rejects.toBeInstanceOf(ApiError);
  });
});

describe("realGetUsageStats — 一次取数里的时间窗只算一遍", () => {
  // 用量卡按周期自动重取，把页面开着过夜是常态。窗口若在 await 前后各算一次，跨过本地
  // 午夜的那一次刷新就会「查昨天、铺今天」：服务端返回昨天的桶行，而骨架起点已是今天
  // 00:00，每行下标为负被整体丢弃 → 图表切空态说「还没有用量」，而同一次返回的行没过
  // 骨架、直接进了合计，左栏与明细仍显示昨天一整天的数。同一张卡自相矛盾，且不报错。
  const realTZ = process.env.TZ;
  afterEach(() => {
    vi.useRealTimers();
    if (realTZ === undefined) delete process.env.TZ;
    else process.env.TZ = realTZ;
  });

  it("往返跨过本地午夜时，昨天的桶行仍落在骨架里", async () => {
    process.env.TZ = "Asia/Shanghai";
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-08-24T15:59:59.900Z")); // 本地 8-24 23:59:59.9
    const noon = new Date("2026-08-24T04:00:00Z").getTime(); // 本地 8-24 12:00
    globalThis.fetch = vi.fn(async () => {
      // 请求发出后、响应回来前跨过本地午夜
      vi.setSystemTime(new Date("2026-08-24T16:00:00.100Z")); // 本地 8-25 00:00:00.1
      return new Response(
        JSON.stringify({
          code: 0,
          message: "ok",
          data: {
            rows: [
              {
                bucket_ms: noon,
                model: "m",
                base_url: "https://api.example/v1",
                type: "realtime",
                calls: 1,
                input_tokens: 1000,
                output_tokens: 100,
                cache_tokens: 0,
                video_tokens: 0,
                audio_tokens: 0,
              },
            ],
            total: 1,
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }) as unknown as typeof fetch;

    const s = await realGetUsageStats("today", 60);
    // 画进骨架的量必须等于同一次返回算出的合计——不等就说明行掉在骨架之外了
    const drawn = s.timeline.reduce((a, p) => a + p.tokens, 0);
    expect(drawn).toBeGreaterThan(0);
    expect(drawn).toBe(s.totals.input + s.totals.output);
  });
});

describe("realGetUsageStats — 今日窗口在夏令时切换当天走日历", () => {
  // 起点是浏览器本地 00:00，终点必须走日历取次日 00:00：带夏令时的时区里本地一天是 23
  // 或 25 小时，加固定 24 小时会让回拨那天漏掉最后一小时、前拨那天把次日头一小时算进
  // 今日，而查询窗与桶骨架用的是同一个数，所以两边自洽、只是整体偏了，不会报错。
  // 盒子本身在无夏令时的时区，踩不到；踩到的是浏览器所在时区有夏令时的看板使用者。
  const realTZ = process.env.TZ;
  afterEach(() => {
    vi.useRealTimers();
    // 原本没设过就删掉：赋回 undefined 会写成字符串 "undefined"，那是个非法时区，
    // Node 会回落到 UTC，后面用例在模块加载时按本地时区算的锚点就全对不上了
    if (realTZ === undefined) delete process.env.TZ;
    else process.env.TZ = realTZ;
  });

  async function probe(nowUtcISO: string, binMinutes: number) {
    process.env.TZ = "America/New_York";
    // 只伪造 Date：连 setTimeout 一起伪造会让下面的 await 永远不结算
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(nowUtcISO));
    let url = "";
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      url = typeof input === "string" ? input : input.toString();
      return new Response(
        JSON.stringify({ code: 0, message: "ok", data: { rows: [], total: 0 } }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }) as unknown as typeof fetch;
    const s = await realGetUsageStats("today", binMinutes);
    const since = Number(/since=(\d+)/.exec(url)?.[1]);
    const until = Number(/until=(\d+)/.exec(url)?.[1]);
    return { hours: (until - since) / 3_600_000, buckets: s.timeline.length };
  }

  it("回拨那天本地一天 25 小时：查询窗与桶骨架一起变长", async () => {
    const { hours, buckets } = await probe("2026-11-01T16:00:00Z", 15);
    expect(hours).toBe(25);
    expect(buckets).toBe(100);
  });

  it("前拨那天本地一天 23 小时：不把次日头一小时算进今日", async () => {
    const { hours, buckets } = await probe("2026-03-08T16:00:00Z", 15);
    expect(hours).toBe(23);
    expect(buckets).toBe(92);
  });

  it("无夏令时的时区不受影响，仍是 24 小时", async () => {
    process.env.TZ = "Asia/Shanghai";
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-01T04:00:00Z"));
    let url = "";
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      url = typeof input === "string" ? input : input.toString();
      return new Response(
        JSON.stringify({ code: 0, message: "ok", data: { rows: [], total: 0 } }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }) as unknown as typeof fetch;
    const s = await realGetUsageStats("today", 15);
    const since = Number(/since=(\d+)/.exec(url)?.[1]);
    const until = Number(/until=(\d+)/.exec(url)?.[1]);
    expect((until - since) / 3_600_000).toBe(24);
    expect(s.timeline).toHaveLength(96);
  });
});

describe("realGetUsageStats — today buckets 折算契约", () => {
  // 今天 00:00 的 ms 时间戳（桶 0，不依赖运行时刻，必在窗口内）
  const t0 = (() => {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    return d.getTime();
  })();

  // 服务端桶行（都落在桶 0 = t0），结构对齐 /token-usage/buckets 返回
  function bkt(
    type: string, calls: number, inp: number, out: number,
    cache: number, video: number, audio: number,
    base_url = "https://api.example/v1",
  ) {
    return {
      bucket_ms: t0,
      model: "mimo-v2.6-flash",
      base_url,
      type,
      calls,
      input_tokens: inp,
      output_tokens: out,
      cache_tokens: cache,
      video_tokens: video,
      audio_tokens: audio,
    };
  }

  it("**同模型名、不同 Base URL 必须是两行**，不能被合成一行", async () => {
    // 模型身份是 (model, base_url)。合成一行 = 哪个 endpoint 用了多少再也分不出来，
    // 而这正是给用量表加 base_url 的全部目的。
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            bkt("realtime", 2, 1000, 100, 0, 0, 0, "https://api.example/v1"),
            bkt("realtime", 3, 2000, 200, 0, 0, 0, "https://api.example/v1-test"),
          ],
          total: 2,
        },
      },
    });

    const s = await realGetUsageStats("today");
    const rt = s.rows.filter((r) => r.type === "realtime");
    expect(rt).toHaveLength(2);
    expect(rt.map((r) => r.base_url).sort()).toEqual([
      "https://api.example/v1",
      "https://api.example/v1-test",
    ]);
    // 各自的数不许串
    const byUrl = new Map(rt.map((r) => [r.base_url, r]));
    expect(byUrl.get("https://api.example/v1")!.calls).toBe(2);
    expect(byUrl.get("https://api.example/v1-test")!.calls).toBe(3);
    expect(byUrl.get("https://api.example/v1")!.breakdown.input).toBe(1000);
    expect(byUrl.get("https://api.example/v1-test")!.breakdown.input).toBe(2000);
    // 总量仍是两边之和 —— 拆行不该影响合计
    expect(s.total_tokens).toBe(1000 + 100 + 2000 + 200);
    expect(s.calls).toBe(5);
  });

  it("补齐 realtime/on_demand 是按 (模型, endpoint) **对**补，不是只按模型名", async () => {
    // 只按模型名补的话，两个 endpoint 会共用一次补齐，
    // 其中一个缺失的调用类型永远不出现。
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            bkt("realtime", 1, 100, 10, 0, 0, 0, "https://a/v1"),
            bkt("on_demand", 1, 200, 20, 0, 0, 0, "https://b/v1"),
          ],
          total: 2,
        },
      },
    });

    const s = await realGetUsageStats("today");
    // 两个 endpoint 各自都该有 realtime + on_demand 两行 = 共 4 行
    expect(s.rows).toHaveLength(4);
    for (const u of ["https://a/v1", "https://b/v1"]) {
      const types = s.rows.filter((r) => r.base_url === u).map((r) => r.type).sort();
      expect(types, u).toEqual(["on_demand", "realtime"]);
    }
  });

  it("老数据 base_url 缺失时折成空串，不是 undefined", async () => {
    // schema v3 之前的行没有这一列；空串是「未记录」的约定值，
    // undefined 会让下游的 filter(Boolean) / Map key 行为漂移。
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [{ ...bkt("realtime", 1, 100, 10, 0, 0, 0), base_url: undefined }],
          total: 1,
        },
      },
    });

    const s = await realGetUsageStats("today");
    expect(s.rows.every((r) => r.base_url === "")).toBe(true);
  });

  it("today：聚合 totals / by_type / rows / timeline 求和", async () => {
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            bkt("realtime", 2, 3000, 300, 800, 2200, 200),
            bkt("on_demand", 1, 3000, 500, 1000, 0, 1500),
          ],
          total: 2,
        },
      },
    });

    const s = await realGetUsageStats("today");

    expect(s.period).toBe("today");
    expect(s.calls).toBe(3);
    // 总量 = Σ(input + output)
    expect(s.total_tokens).toBe(6000 + 800);
    expect(s.totals).toEqual({ input: 6000, output: 800, cache: 1800, video: 2200, audio: 1700 });

    // by_type 按 tokens 降序：on_demand(3500) > realtime(3300)
    expect(s.by_type.map((g) => g.key)).toEqual(["on_demand", "realtime"]);
    expect(s.by_type[0].tokens).toBe(3500);
    expect(s.by_type[1].tokens).toBe(3300);
    expect(s.by_type[1].calls).toBe(2);

    // rows：model × type
    const rt = s.rows.find((r) => r.type === "realtime")!;
    expect(rt.model).toBe("mimo-v2.6-flash");
    expect(rt.breakdown.video).toBe(2200);
    expect(rt.calls).toBe(2);

    // timeline：桶都落在 t0（桶 0）；至少 1 桶，桶求和 = 总量
    expect(s.timeline.length).toBeGreaterThanOrEqual(1);
    expect(s.timeline[0].tokens).toBe(6800);
    expect(s.timeline.reduce((a, b) => a + b.tokens, 0)).toBe(6800);
  });

  it("today：timeline 每桶带分模态拆分，text 是 input−video−audio 的残差", async () => {
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            bkt("realtime", 2, 3000, 300, 800, 2200, 200),
            bkt("on_demand", 1, 3000, 500, 1000, 0, 1500),
          ],
          total: 2,
        },
      },
    });

    const s = await realGetUsageStats("today");
    const b0 = s.timeline[0];

    // 残差逐行算再相加：(3000−2200−200) + (3000−0−1500) = 600 + 1500
    expect(b0.text).toBe(2100);
    expect(b0.video).toBe(2200);
    expect(b0.audio).toBe(1700);
    expect(b0.output).toBe(800);
    expect(b0.cache).toBe(1800);
    // 关键不变式：四个模态之和必须等于该桶总量，否则堆叠柱高会与总量对不上
    expect(b0.text + b0.video + b0.audio + b0.output).toBe(b0.tokens);
    // 空桶也要带齐字段（堆叠渲染直接读，不能是 undefined）
    const empty = s.timeline.find((p) => p.tokens === 0)!;
    expect(empty).toMatchObject({ text: 0, video: 0, audio: 0, output: 0, cache: 0 });
    expect(empty.targets).toEqual([]);
  });

  it("周/月的日期格子走日历，不按 24 小时毫秒步长推", async () => {
    // 带夏令时的时区下，跨过 spring-forward 那天减 24 小时会落到前一天 23:00，
    // 归日就错一天：那天的数据查不到、被静默丢弃，整周的格子从此集体偏移。
    // 这里只验「相邻格子恰好差一个日历日」这条不变量，不依赖运行测试的机器时区。
    mockFetchByUrl({
      "/api/admin/token-usage/daily": { code: 0, message: "ok", data: { rows: [], total: 0 } },
    });
    const s = await realGetUsageStats("week");
    const days = s.timeline.map((p) => new Date(p.ts));
    expect(days).toHaveLength(7);
    for (let i = 1; i < days.length; i++) {
      const prev = days[i - 1];
      const cur = days[i];
      const expected = new Date(prev);
      expected.setDate(expected.getDate() + 1);
      expect(cur.getFullYear()).toBe(expected.getFullYear());
      expect(cur.getMonth()).toBe(expected.getMonth());
      expect(cur.getDate()).toBe(expected.getDate());
    }
  });

  it("today：每桶保留按「模型名 + endpoint」的拆分，且与桶字段恒等", async () => {
    // 桶是跨模型合并的，只有桶级字段就回答不了「这一段是哪个 endpoint 在用」。
    // 拆分按二元组折叠——若只按模型名合并，同名挂两个地址的用量又会粘回一起。
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            bkt("realtime", 1, 3000, 300, 800, 2200, 200, "https://a/v1"),
            bkt("on_demand", 1, 1000, 100, 0, 0, 0, "https://a/v1"),
            bkt("realtime", 1, 5000, 500, 0, 1000, 0, "https://b/v1"),
          ],
          total: 3,
        },
      },
    });

    const b0 = (await realGetUsageStats("today")).timeline[0];
    // 两个 endpoint 各成一个目标，同 endpoint 的两种调用类型合并
    expect(b0.targets.map((t) => t.base_url).sort()).toEqual(["https://a/v1", "https://b/v1"]);
    const a = b0.targets.find((t) => t.base_url === "https://a/v1")!;
    expect(a.text).toBe(3000 - 2200 - 200 + 1000); // 残差逐行算再相加
    expect(a.video).toBe(2200);
    expect(a.output).toBe(400);

    // 恒等式一：目标之和 == 桶的对应字段。少加一处，浮层里各来源的数就与柱高对不上
    const sum = (k: "text" | "video" | "audio" | "output" | "cache") =>
      b0.targets.reduce((acc, t) => acc + t[k], 0);
    expect(sum("text")).toBe(b0.text);
    expect(sum("video")).toBe(b0.video);
    expect(sum("audio")).toBe(b0.audio);
    expect(sum("output")).toBe(b0.output);
    expect(sum("cache")).toBe(b0.cache);

    // 恒等式二：各来源的**总量**之和 == 桶总量。浮层按来源列的就是这个数，口径
    // 必须与柱高同一份（三个输入模态 + 输出；缓存是输入的子集，不计入总量）。
    const targetTotal = (t: (typeof b0.targets)[number]) =>
      t.text + t.video + t.audio + t.output;
    expect(b0.targets.reduce((acc, t) => acc + targetTotal(t), 0)).toBe(b0.tokens);

    // 反向：按模型名折叠会把两个 endpoint 合成一行，正是这套拆分要防的
    const byModelOnly = new Set(b0.targets.map((t) => t.model));
    expect(byModelOnly.size).toBe(1);
    expect(b0.targets.length).toBe(2);
  });

  it("today：切换 bin 不改 totals，只影响 timeline 桶数", async () => {
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: {
          rows: [bkt("realtime", 2, 3000, 300, 0, 1500, 0)],
          total: 1,
        },
      },
    });
    const hourly = await realGetUsageStats("today", 60);
    const fine = await realGetUsageStats("today", 10); // 不同 bin → 不同缓存 key
    expect(hourly.total_tokens).toBe(3300);
    expect(fine.total_tokens).toBe(hourly.total_tokens);
    // 更细的 bin → 桶数不少于整点桶
    expect(fine.timeline.length).toBeGreaterThanOrEqual(hourly.timeline.length);

    // 明细行：只有 realtime 数据，也要给该模型补一行 on_demand 0
    const od = hourly.rows.find((r) => r.model === "mimo-v2.6-flash" && r.type === "on_demand");
    expect(od).toBeDefined();
    expect(od!.calls).toBe(0);
    expect(od!.tokens).toBe(0);
    const rt = hourly.rows.find((r) => r.model === "mimo-v2.6-flash" && r.type === "realtime");
    expect(rt!.calls).toBe(2);
    // 不得重复：单模型只 2 行（realtime + on_demand），realtime 恰 1 行
    expect(hourly.rows).toHaveLength(2);
    expect(hourly.rows.filter((r) => r.type === "realtime")).toHaveLength(1);
    const keys = hourly.rows.map((r) => `${r.model}|${r.type}`);
    expect(new Set(keys).size).toBe(keys.length);
  });

  it("today：无桶时全 0、by_type 恒两项、rows 空、timeline 至少 1 桶", async () => {
    mockFetchByUrl({
      "/api/admin/token-usage/buckets": {
        code: 0,
        message: "ok",
        data: { rows: [], total: 0 },
      },
    });
    const s = await realGetUsageStats("today");
    expect(s.total_tokens).toBe(0);
    expect(s.calls).toBe(0);
    // by_type 恒含 realtime + on_demand 两项（无数据则 0）
    expect(s.by_type).toHaveLength(2);
    expect(s.by_type.every((g) => g.tokens === 0 && g.calls === 0)).toBe(true);
    expect([...s.by_type.map((g) => g.key)].sort()).toEqual(["on_demand", "realtime"]);
    expect(s.rows).toEqual([]);
    expect(s.timeline.length).toBeGreaterThanOrEqual(1);
  });
});

describe("realGetUsageStats — week daily 折算契约", () => {
  const todayStr = () => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
      d.getDate(),
    ).padStart(2, "0")}`;
  };

  it("week：按天聚合，timeline 7 点，今天点映射到当日合计", async () => {
    const date = todayStr();
    mockFetchByUrl({
      "/api/admin/token-usage/daily": {
        code: 0,
        message: "ok",
        data: {
          rows: [
            { date, model: "mimo-v2.6-flash", type: "realtime", calls: 100, input_tokens: 5000, output_tokens: 500, cache_tokens: 1500, video_tokens: 4000, audio_tokens: 200 },
            { date, model: "mimo-v2.6-flash", type: "on_demand", calls: 10, input_tokens: 2000, output_tokens: 800, cache_tokens: 800, video_tokens: 0, audio_tokens: 1200 },
          ],
          total: 2,
        },
      },
    });

    const s = await realGetUsageStats("week");
    expect(s.period).toBe("week");
    expect(s.calls).toBe(110);
    expect(s.total_tokens).toBe(5500 + 2800);
    expect(s.timeline).toHaveLength(7);
    // 最后一个点 = 今天 = 当日两行合计 tokens
    expect(s.timeline[6].tokens).toBe(8300);
    // 早于窗口的天补 0
    expect(s.timeline[0].tokens).toBe(0);

    // 同一天的多行（model × type）要聚进同一个点，并保留分模态拆分
    const today = s.timeline[6];
    expect(today.text).toBe(1600); // (5000−4000−200) + (2000−0−1200) = 800 + 800
    expect(today.video).toBe(4000);
    expect(today.audio).toBe(1400);
    expect(today.output).toBe(1300);
    expect(today.cache).toBe(2300);
    expect(today.text + today.video + today.audio + today.output).toBe(today.tokens);
    // ts 统一成 ISO（daily 的 key 是 YYYY-MM-DD，不能直接透出去）
    expect(today.ts).toMatch(/^\d{4}-\d{2}-\d{2}T/);
    // 近 7 天这条路也要带来源拆分：否则切到近 7 天，浮层就不知道是谁在用
    expect(today.targets.length).toBeGreaterThan(0);
    const sumText = today.targets.reduce((a, t) => a + t.text, 0);
    expect(sumText).toBe(today.text);
  });
});

describe("omni 配置契约 — 多档案", () => {
  const STATE = {
    code: 0,
    message: "ok",
    data: {
      active: {
        label: "配置1",
        model: "m1",
        base_url: "https://p/v1",
        api_key_masked: "sk-…cdef",
        has_key: true,
      },
      profiles: [
        { label: "配置1", model: "m1", base_url: "https://p/v1", api_key_masked: "sk-…cdef", has_key: true, active: true },
        { label: "配置2", model: "m2", base_url: "https://p/v1", api_key_masked: "sk-…cdef", has_key: true, active: false },
      ],
    },
  };

  // 捕获请求(method+body)并返回 STATE
  function captureFetch() {
    const cap: { method?: string; body: unknown } = { body: null };
    globalThis.fetch = vi.fn(async (_i: RequestInfo | URL, init?: RequestInit) => {
      cap.method = init?.method;
      cap.body = init?.body ? JSON.parse(init.body as string) : null;
      return new Response(JSON.stringify(STATE), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as unknown as typeof fetch;
    return cap;
  }

  it("GET：解出 active + profiles", async () => {
    mockFetchByUrl({ "/api/admin/omni-config": STATE });
    const s = await realGetOmniConfig();
    expect(s.active.model).toBe("m1");
    expect(s.active.has_key).toBe(true);
    expect(s.profiles).toHaveLength(2);
    expect(s.profiles[0].active).toBe(true);
    expect(s.profiles[1].model).toBe("m2");
  });

  it("PUT 保存：含 label、带 api_key、method=PUT、返回 state", async () => {
    const cap = captureFetch();
    const s = await realUpdateOmniConfig({
      label: "配置1",
      model: "m1",
      base_url: "https://p/v1",
      api_key: "sk-abcdef",
    });
    expect(cap.method).toBe("PUT");
    expect(cap.body).toEqual({
      label: "配置1",
      model: "m1",
      base_url: "https://p/v1",
      api_key: "sk-abcdef",
    });
    expect(s.active.model).toBe("m1");
  });

  it("PUT 保存：未填 api_key → 不含该字段;带 original_label 表示改名", async () => {
    const cap = captureFetch();
    await realUpdateOmniConfig({
      label: "新名",
      model: "m2",
      base_url: "https://p/v1",
      original_label: "配置2",
    });
    expect("api_key" in (cap.body as object)).toBe(false);
    expect(cap.body).toEqual({
      label: "新名",
      model: "m2",
      base_url: "https://p/v1",
      original_label: "配置2",
    });
  });

  it("activate：POST {label}", async () => {
    const cap = captureFetch();
    const s = await realActivateOmniConfig({ label: "配置1" });
    expect(cap.method).toBe("POST");
    expect(cap.body).toEqual({ label: "配置1" });
    expect(s.active.model).toBe("m1");
  });

  it("delete：POST {label}", async () => {
    const cap = captureFetch();
    await realDeleteOmniConfig({ label: "配置2" });
    expect(cap.method).toBe("POST");
    expect(cap.body).toEqual({ label: "配置2" });
  });

  it("listModels：返回 {ok, models}", async () => {
    mockFetchByUrl({
      "/api/admin/omni-config/models": {
        code: 0,
        message: "ok",
        data: { ok: true, models: ["a", "b"] },
      },
    });
    const res = await realListOmniModels({ base_url: "https://p/v1", api_key: "sk-x" });
    expect(res.ok).toBe(true);
    expect(res.models).toEqual(["a", "b"]);
  });

  it("测试连接：解析 {ok,status,latency_ms,message}", async () => {
    mockFetchByUrl({
      "/api/admin/omni-config/test": {
        code: 0,
        message: "ok",
        data: { ok: true, status: 200, latency_ms: 188, message: "连接正常" },
      },
    });
    const res = await realTestOmniConfig({
      label: "配置1",
      model: "m1",
      base_url: "https://p/v1",
      api_key: "sk-x",
    });
    expect(res.ok).toBe(true);
    expect(res.status).toBe(200);
    expect(res.message).toBe("连接正常");
  });
});

describe("任务详情就地编辑 — 写接口契约", () => {
  /** 捕获 url / method / body，回一个空 NormalResponse。 */
  function captureFetch() {
    const cap: { url?: string; method?: string; body: unknown } = { body: null };
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      cap.url = typeof input === "string" ? input : input.toString();
      cap.method = init?.method;
      cap.body = init?.body ? JSON.parse(init.body as string) : null;
      return new Response(JSON.stringify({ code: 0, message: "ok", data: null }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as unknown as typeof fetch;
    return cap;
  }

  it("改任务描述：PATCH /api/tasks/{id} {description}", async () => {
    const cap = captureFetch();
    await realUpdateTaskDescription("piano_practice", "每天练琴 30 分钟");
    expect(cap.method).toBe("PATCH");
    expect(cap.url).toBe("/api/tasks/piano_practice");
    expect(cap.body).toEqual({ description: "每天练琴 30 分钟" });
  });

  it("改执行方式：PATCH /api/tasks/{id}/actions 只带改过的槽", async () => {
    const cap = captureFetch();
    await realUpdateTaskExecutionModes("piano_practice", {
      enter: "parallel_by_device",
      target: "sequential",
    });
    expect(cap.method).toBe("PATCH");
    expect(cap.url).toBe("/api/tasks/piano_practice/actions");
    expect(cap.body).toEqual({
      on_enter_execution_mode: "parallel_by_device",
      on_target_execution_mode: "sequential",
    });
  });

  it("改触发条件：PATCH /api/rules/{id} 只带 condition.query（不动感知设备）", async () => {
    const cap = captureFetch();
    await realUpdateRuleQuery("rule-1", "孩子在书桌前学习");
    expect(cap.method).toBe("PATCH");
    expect(cap.url).toBe("/api/rules/rule-1");
    // 只提交 condition.query：backend patch_rule 按 model_fields_set 合并，
    // 缺失的 perceive_device_ids 保留原值。多带字段会误改感知设备。
    expect(cap.body).toEqual({ condition: { query: "孩子在书桌前学习" } });
  });

  it("id 走 encodeURIComponent，特殊字符不越界成新路径", async () => {
    const cap = captureFetch();
    await realUpdateRuleQuery("a/b?c", "x");
    expect(cap.url).toBe("/api/rules/a%2Fb%3Fc");
  });

  it("backend 4xx → ApiError 带 message，调用方能 toast", async () => {
    globalThis.fetch = vi.fn(
      async () =>
        new Response(JSON.stringify({ message: "Rule 'nope' not found" }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        }),
    ) as unknown as typeof fetch;
    await expect(realUpdateRuleQuery("nope", "x")).rejects.toThrow(
      "Rule 'nope' not found",
    );
  });
});

describe("realListTasks — summary 契约", () => {
  const summary = (over: Record<string, unknown> = {}) => ({
    code: 0,
    data: [
      {
        task_id: "focus",
        description: "专注模式",
        status: "active",
        created_at: "2026-09-01T10:00:00+08:00",
        runtime_state: "on",
        rule_briefs: [
          {
            rule_id: "r-in",
            query: "比出 V 手势",
            direction: "enter",
            enabled: false,
          },
          { rule_id: "r-out", query: "挥手", direction: "exit" },
        ],
        actions: {
          on_enter_execution_mode: "parallel_by_device",
          on_exit_execution_mode: "parallel_by_device",
          on_target_execution_mode: "sequential",
          on_enter_desc: "推一条消息",
          on_exit_desc: "推一条下线",
          on_target_actions: [{ did: "d1", iid: "prop.2.1", value: true }],
        },
        record: null,
        ...over,
      },
    ],
  });

  it("带上 direction / runtime_state / task 级动作", async () => {
    mockFetchByUrl({ "/api/tasks/summary": summary() });

    const [task] = await realListTasks();

    expect(task.runtimeState).toBe("on");
    expect(task.ruleBriefs.map((r) => r.direction)).toEqual(["enter", "exit"]);
    // 停用标记要跨层带出来：界面据此不画不再生效的规则（缺省视为启用）
    expect(task.ruleBriefs.map((r) => r.enabled)).toEqual([false, true]);
    // 三个槽的执行方式各自独立，不能互相串味
    expect(task.actions?.onEnterExecutionMode).toBe("parallel_by_device");
    expect(task.actions?.onExitExecutionMode).toBe("parallel_by_device");
    expect(task.actions?.onTargetExecutionMode).toBe("sequential");
    expect(task.actions?.onEnterDesc).toBe("推一条消息");
    expect(task.actions?.onExitDesc).toBe("推一条下线");
    // *_actions 原样带出：抽屉要把 did/iid 翻成「哪个设备的哪个动作」
    expect(task.actions?.onTargetActions).toHaveLength(1);
    expect(task.actions?.onTargetActions[0]?.did).toBe("d1");
    expect(task.actions?.onEnterActions).toHaveLength(0);
  });

  it("旧 backend 不返这三样时给缺省值，不崩", async () => {
    mockFetchByUrl({
      "/api/tasks/summary": {
        code: 0,
        data: [
          {
            task_id: "old",
            description: "旧任务",
            status: "active",
            created_at: "2026-09-01T10:00:00+08:00",
            rule_briefs: [{ rule_id: "r1", query: "有人" }],
            record: null,
          },
        ],
      },
    });

    const [task] = await realListTasks();

    expect(task.runtimeState).toBe("off");
    expect(task.ruleBriefs[0].direction).toBe("enter");
    // 旧 backend 不带 enabled：按启用处理，否则老任务会被整片隐藏
    expect(task.ruleBriefs[0].enabled).toBe(true);
    // 归一成"六个槽全空"而不是 null —— 调用方据此隐藏整个动作分区
    expect(task.actions).toEqual({
      onEnterExecutionMode: "sequential",
      onExitExecutionMode: "sequential",
      onTargetExecutionMode: "sequential",
      onEnterDesc: null,
      onExitDesc: null,
      onTargetDesc: null,
      onEnterActions: [],
      onExitActions: [],
      onTargetActions: [],
    });
  });
});

describe("realListDeviceMeta — 任务详情的设备元数据", () => {
  const home = (devices: unknown[]) => ({
    code: 0,
    message: "ok",
    data: { devices, areas: [], scenes: [], persons: [] },
  });

  it("未分配 / 脏房间名不带给任务详情，避免渲染「（未分配）」", async () => {
    mockFetchByUrl({
      "/api/miot/home": home([
        { did: "d1", name: "台灯", online: true, model: "m", room: "", spec: {} },
        { did: "d2", name: "音箱", online: true, model: "m", room: "123456", spec: {} },
        { did: "d3", name: "空调", online: true, model: "m", room: "客厅", spec: {} },
      ]),
    });

    const meta = await realListDeviceMeta();
    const roomOf = (did: string) =>
      meta.devices.find((d) => d.did === did)?.room;

    // 空房间与纯数字 home_id 都是「没有房间」，交给调用方决定不渲染括号
    expect(roomOf("d1")).toBeUndefined();
    expect(roomOf("d2")).toBeUndefined();
    expect(roomOf("d3")).toBe("客厅");
  });

  it("设备页仍把未分配归到「未分配」分组（口径不受任务详情影响）", async () => {
    mockFetchByUrl({
      "/api/miot/home": home([
        { did: "d1", name: "台灯", online: true, model: "m", room: "", spec: {} },
      ]),
    });

    const devices = await realListDevices();
    expect(devices[0]?.room).toBe(i18n.t("miot.unassigned"));
  });
});

describe("realListDevicesMeta / realListDevicesFromState — 概览轻量列表与状态容器批量接口", () => {
  // 两台设备：lamp 的完整状态在状态容器里；lock 不在容器里（刚重启还没对齐）。
  // /home 元数据里 lamp 离线、lock 在线 —— 用来验证容器在线态覆盖 + 缺失设备退回元数据。
  const homeDevices = [
    {
      did: "lamp-1",
      name: "Desk Lamp",
      online: false,
      model: "lamp.model",
      room: "Living Room",
      category: "light",
      spec: {
        "prop.2.1": { format: "bool", type_name: "on" },
        "prop.3.2": { format: "uint8", type_name: "brightness" },
      },
    },
    {
      did: "lock-1",
      name: "Front Door",
      online: true,
      model: "lock.model",
      room: "Entry",
      category: "lock",
      spec: {
        "prop.2.1": {
          format: "uint8",
          type_name: "door-state",
          value_list: [
            { name: "Locked", value: 1 },
            { name: "Unlocked", value: 2 },
          ],
        },
      },
    },
  ];

  const ok = (data: unknown) => ({ code: 0, message: "ok", data });
  const home = ok({ devices: homeDevices, areas: [], scenes: [], persons: [] });

  /** 记录请求 URL，按子串返回预设响应（其余 404）。 */
  function mockRequests(table: Record<string, unknown>): string[] {
    const urls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      urls.push(url);
      for (const [key, body] of Object.entries(table)) {
        if (url.includes(key)) {
          return new Response(JSON.stringify(body), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
      }
      return new Response("{}", { status: 404 });
    }) as unknown as typeof fetch;
    return urls;
  }

  it("轻量列表只拉 /home 元数据，缺状态不等于关机", async () => {
    _resetMiotHomeCache();
    const urls = mockRequests({ "/api/miot/home": home });

    const devices = await realListDevicesMeta();
    const lamp = devices.find((d) => d.did === "lamp-1");
    expect(lamp).toBeDefined();
    // 概览模式不逐台拉状态
    expect(urls.some((u) => /\/devices\/[^/]+\/status/.test(u))).toBe(false);
    expect(lamp!.online).toBe(false);
    expect(lamp!.statusKind).toBe("offline");
    // 没有属性 ≠ 开关是关的：mainSwitch 必须是 undefined 而不是 {current:false}
    expect(lamp!.props).toEqual([]);
    expect(lamp!.mainSwitch).toBeUndefined();
  });

  it("状态容器批量接口：一次取全，容器在线态优先，容器里没有的设备退回元数据", async () => {
    _resetMiotHomeCache();
    const urls = mockRequests({
      "/api/miot/home": home,
      "/api/miot/state/devices": ok({
        devices: {
          "lamp-1": { online: true, props: { "2.1": true, "3.2": 60 } },
        },
      }),
    });

    const devices = await realListDevicesFromState();
    expect(urls.filter((u) => u.includes("/api/miot/state/devices"))).toHaveLength(1);
    // 仍不逐台 /status
    expect(urls.some((u) => /\/devices\/[^/]+\/status/.test(u))).toBe(false);

    const lamp = devices.find((d) => d.did === "lamp-1");
    expect(lamp).toBeDefined();
    // 容器里的在线态比 /home 新（/home 说离线）
    expect(lamp!.online).toBe(true);
    expect(lamp!.mainSwitch).toEqual({ iid: "prop.2.1", current: true });
    expect(lamp!.props.find((p) => p.iid === "prop.3.2")?.value).toBe(60);

    const lock = devices.find((d) => d.did === "lock-1");
    expect(lock).toBeDefined();
    expect(lock!.online).toBe(true); // 容器里没有 → 退回 /home 元数据
    expect(lock!.props).toEqual([]);
    expect(lock!.mainSwitch).toBeUndefined();
  });

  it("state/devices 少了 devices 字段时不抛错，全部退回元数据", async () => {
    _resetMiotHomeCache();
    mockRequests({ "/api/miot/home": home, "/api/miot/state/devices": ok({}) });

    const devices = await realListDevicesFromState();
    expect(devices.map((d) => d.did).sort()).toEqual(["lamp-1", "lock-1"]);
    expect(devices.every((d) => d.props.length === 0)).toBe(true);
  });

  it("容器有属性但缺 prop.2.1 叶子时，不把它当成开关是关的", async () => {
    _resetMiotHomeCache();
    mockRequests({
      "/api/miot/home": home,
      "/api/miot/state/devices": ok({
        // 对齐时 2.1 那条读失败被单条丢弃，只剩亮度
        devices: { "lamp-1": { online: true, props: { "3.2": 60 } } },
      }),
    });

    const devices = await realListDevicesFromState();
    const lamp = devices.find((d) => d.did === "lamp-1");
    expect(lamp!.online).toBe(true);
    // 缺叶子 ≠ 已关：不给 mainSwitch，按在线态展示
    expect(lamp!.mainSwitch).toBeUndefined();
    expect(lamp!.statusKind).toBe("connected");
  });
});
