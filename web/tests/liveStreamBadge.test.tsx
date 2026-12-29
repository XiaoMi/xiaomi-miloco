import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { LivePlayerPlaceholder } from "@/components/LivePlayerPlaceholder";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

it("keeps the player mounted without a loading or LIVE label when NAT blocks streaming", () => {
  const props = { cameraName: "test", cameraDid: "1", channel: 0, connected: false };
  const waiting = renderToStaticMarkup(<LivePlayerPlaceholder {...props} />);
  expect(waiting).toContain("devices.loadingStream");
  const blocked = renderToStaticMarkup(<LivePlayerPlaceholder {...props} natBlocked />);
  expect(blocked).toContain("<iframe");
  expect(blocked).not.toContain("devices.loadingStream");
  expect(blocked).not.toContain("LIVE");
});
