/**
 * 设备 tab：先用概览页已经拿到的轻量设备元数据立即渲染，再在后台取一次
 * 状态容器的批量快照补全属性。这样首屏不再被上百台设备的状态请求阻塞，
 * 设备页也不会逐台打 /status（避免 MiOT 云端限频）。
 */

import { useEffect, useState } from "react";
import { listDevicesFromState } from "@/api";
import type { Device, HomeId, Scene } from "@/lib/types";
import { DevicesByRoom } from "./DevicesByRoom";

interface Props {
  homeId: HomeId;
  devices: Device[];
  scenes: Scene[];
  onChanged: () => void;
}

export function DevicesTab({ homeId, devices, scenes, onChanged }: Props) {
  // 记着这份属性属于哪个家庭：元数据 reload 会用新数组引用重跑 effect，
  // 上一份结果要留到新结果到达为止，否则列表会先闪回「只有在线态」。
  const [detailed, setDetailed] = useState<{
    homeId: HomeId;
    rows: Device[];
  } | null>(null);

  useEffect(() => {
    let cancelled = false;
    listDevicesFromState(homeId)
      .then((rows) => {
        if (!cancelled) setDetailed({ homeId, rows });
      })
      .catch(() => {
        // 状态补拉失败不影响列表：继续用元数据（在线/离线）展示。
      });
    return () => {
      cancelled = true;
    };
  }, [homeId, devices]);

  return (
    <DevicesByRoom
      devices={detailed?.homeId === homeId ? detailed.rows : devices}
      scenes={scenes}
      onChanged={onChanged}
    />
  );
}
