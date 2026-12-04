import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  expectOk,
  gotoView,
  openApp,
  pause,
  selectMission,
} from "../support/helpers";

// These tests change shared mission state, so a retry must not replay them.
test.describe.configure({ retries: 0 });

test.describe("live telemetry (server-sent events)", () => {
  test("the connection badge goes offline, reconnecting, then connected as a mission is selected", async ({
    page,
  }) => {
    describeTest(
      "The live badge starts offline with no mission and becomes connected once the SSE stream opens.",
    );
    await openApp(page);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "offline");
    await selectMission(page, seedIds().live);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
    await selectMission(page, "");
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "offline");
  });

  test("a stream heartbeat keeps the badge connected while the page is idle", async ({ page }) => {
    describeTest("With a one second server heartbeat the badge stays connected over several seconds of idling.");
    await openApp(page);
    await selectMission(page, seedIds().live);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
    await pause(page, 3500);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
  });

  test("a guardian audit triggered by the API appears in the open page without a reload", async ({
    page,
    request,
  }) => {
    describeTest(
      "While the Guardian page is open, a backend audit opens a mandatory issue and the alert row updates live over SSE.",
    );
    const { live } = seedIds();
    await openApp(page);
    await selectMission(page, live);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
    await gotoView(page, "Guardian & Logs");

    const alertRow = page.locator('[data-testid^="alert-"]');
    await expect(alertRow).toHaveCount(1);
    await expect(alertRow).toContainText("MISSION_DRIFT");
    await expect(alertRow).toContainText("No issue opened yet");

    // A marker on window proves the page is never reloaded while the update arrives.
    await page.evaluate(() => {
      (window as unknown as { __noReload: boolean }).__noReload = true;
    });
    const audit = await request.post(`${API_URL}/api/v1/missions/${live}/guardian/audit`);
    const result = (await expectOk(audit)) as { opened_issue_ids: string[] };
    expect(result.opened_issue_ids).toHaveLength(1);

    await expect(alertRow).toContainText(`Opened issue ${result.opened_issue_ids[0]}`);
    await expect(alertRow).toHaveCount(1);
    expect(
      await page.evaluate(() => (window as unknown as { __noReload?: boolean }).__noReload),
    ).toBe(true);
    await pause(page, 1000);
  });

  test("the stream endpoint serves text/event-stream with heartbeats and answers 404 for unknown missions", async ({
    request,
  }) => {
    describeTest(
      "GET /stream answers 404 for an unknown mission; for a known one it opens an event stream that emits a heartbeat frame.",
    );
    const missing = await request.get(`${API_URL}/api/v1/missions/does-not-exist/stream`);
    expect(missing.status()).toBe(404);

    const controller = new AbortController();
    const response = await fetch(`${API_URL}/api/v1/missions/${seedIds().empty}/stream`, {
      headers: { Accept: "text/event-stream" },
      signal: controller.signal,
    });
    try {
      expect(response.status).toBe(200);
      expect(response.headers.get("content-type")).toContain("text/event-stream");
      const reader = response.body?.getReader();
      expect(reader).toBeDefined();
      const chunk = await reader?.read();
      const frame = new TextDecoder().decode(chunk?.value);
      expect(frame).toContain("event: heartbeat");
    } finally {
      controller.abort();
    }
  });
});
