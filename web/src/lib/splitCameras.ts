export function splitCameras<T extends { did: string; channel: number; inUse: boolean }>(
  cameras: readonly T[],
) {
  const ordered = [...cameras].sort((a, b) =>
    a.did === b.did ? a.channel - b.channel : a.did < b.did ? -1 : 1,
  );
  return {
    streamingCams: ordered.filter((cam) => cam.inUse),
    benchCams: ordered.filter((cam) => !cam.inUse),
  };
}
