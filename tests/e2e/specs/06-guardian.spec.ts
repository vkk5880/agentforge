import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import { describeTest, GUARDIAN, gotoView, openApp, pause, selectMission } from "../support/helpers";

test.describe("mission guardian, budget and logs", () => {
  test("the Guardian page declares monitor-only authority", async ({ page }) => {
    describeTest("The authority banner states MONITOR-ONLY (NO WRITE ACCESS) and that the Guardian never edits state.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Guardian & Logs");
    const banner = page.getByTestId("authority-banner");
    await expect(banner).toBeVisible();
    await expect(banner).toHaveAttribute("data-authority", "MONITOR-ONLY (NO WRITE ACCESS)");
    await expect(banner).toContainText("MONITOR-ONLY (NO WRITE ACCESS)");
    await expect(banner).toContainText("It never edits charters, notes, tasks, permissions or code.");
    await pause(page, 1000);
  });

  test("a drift alert is listed with the issue the Guardian opened for it", async ({ page }) => {
    describeTest("The deterministic drift check and the fresh AI audit produced one MISSION_DRIFT alert linked to an issue.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Guardian & Logs");
    const alerts = page.getByRole("region", { name: "Guardian alerts" });
    const row = alerts.locator('[data-testid^="alert-"]');
    await expect(row).toHaveCount(1);
    await expect(row).toContainText("MISSION_DRIFT");
    await expect(row).toContainText("Artifact research/auth/p1 discusses payments instead of auth");
    await expect(row).toContainText(/Opened issue [0-9a-f]{32}/);
    await pause(page, 1000);
  });

  test("the budget panel shows the cost total against the ceiling and the run count", async ({
    page,
  }) => {
    describeTest("CostTracker totals from 17 priced agent runs are shown against the 25 USD ceiling with a progress bar.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Guardian & Logs");
    const budget = page.getByRole("region", { name: "Budget" });
    const total = page.getByTestId("cost-total");
    await expect(total).toHaveText(/^[0-9]+\.[0-9]+ USD of 25\.0+ USD \([0-9.]+ USD remaining\)$/);
    await expect(budget).toContainText(/[1-9][0-9]* runs/);
    await expect(budget).toContainText("prompt tokens");
    await expect(page.getByRole("progressbar", { name: "Budget used" })).toBeVisible();
    await expect(page.getByText("Budget ceiling exceeded")).toHaveCount(0);
    await pause(page, 1000);
  });

  test("agent completion logs from the hub are listed", async ({ page }) => {
    describeTest("A completion log written to the hub by the Master appears under Agent completion logs.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Guardian & Logs");
    await expect(page.getByRole("region", { name: "Completion logs" })).toContainText(
      "[MASTER] Charter approved and research package finalized.",
    );
  });

  test("the Guardian role cannot write to the hub even though it can read", async ({ request }) => {
    describeTest("A write attempt with the MISSION_GUARDIAN identity is denied with 403 PERMISSION_DENIED.");
    const { demo } = seedIds();
    const write = await request.post(`${API_URL}/api/v1/hub/${demo}/artifacts`, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/auth/guardian-edit" },
      headers: GUARDIAN,
      data: { content: "the guardian must not be able to write this" },
    });
    expect(write.status()).toBe(403);
    const body = (await write.json()) as { code: string; detail: string };
    expect(body.code).toBe("PERMISSION_DENIED");
    expect(body.detail).toContain("MISSION_GUARDIAN may not WRITE");
  });

  test("the guardian status endpoint reports the same authority and alert as the page", async ({
    request,
  }) => {
    describeTest("GET /guardian returns the monitor-only authority string, the drift alert and the linked issue.");
    const response = await request.get(`${API_URL}/api/v1/missions/${seedIds().demo}/guardian`);
    expect(response.status()).toBe(200);
    const status = (await response.json()) as {
      authority: string;
      alerts: { finding_type: string }[];
      guardian_issues: { severity: string; status: string }[];
    };
    expect(status.authority).toBe("MONITOR-ONLY (NO WRITE ACCESS)");
    expect(status.alerts.map((a) => a.finding_type)).toEqual(["MISSION_DRIFT"]);
    expect(status.guardian_issues).toHaveLength(1);
    expect(status.guardian_issues[0]?.severity).toBe("MANDATORY");
  });
});
