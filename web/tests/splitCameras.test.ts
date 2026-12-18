import { expect, it } from "vitest";
import { splitCameras } from "@/lib/splitCameras";

it("keeps reconnecting channels mounted and orders siblings by channel", () => {
  const waiting = { did: "a", channel: 0, inUse: true, connected: false };
  const live = { ...waiting, channel: 1, connected: true };
  const idle = { ...waiting, did: "b", inUse: false };
  const input = [idle, live, waiting];
  expect(splitCameras(input)).toEqual({
    streamingCams: [waiting, live],
    benchCams: [idle],
  });
  expect(input).toEqual([idle, live, waiting]);
});
