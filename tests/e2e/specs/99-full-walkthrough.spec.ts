import { expect, test } from "@playwright/test";

import { FIXTURE_ID, seedIds } from "../support/env";
import { describeTest, gotoView, openApp, pause, selectMission } from "../support/helpers";

/**
 * One continuous run through every view, paced for a single narrated video.
 * The whole tour stays under about three minutes.
 */
test.describe("full walkthrough", () => {
  test("full demo: intake and charter approval, then every view of the governed mission in order", async ({
    page,
  }) => {
    test.setTimeout(240_000);
    describeTest(
      "Single continuous demo video: start a mission and approve its charter, then tour Mission Control, Workforce, Task Explorer, Knowledge Hub, Issues & Permissions, Verification & Replay, Guardian & Logs and Agent Network.",
    );
    const { demo } = seedIds();

    // 1. Mission intake, clarification and charter approval through the real backend.
    await openApp(page);
    await pause(page, 1200);
    await page
      .getByLabel("Mission objective")
      .pressSequentially("Walkthrough: build a secure e-commerce checkout with refunds", {
        delay: 25,
      });
    await page.getByLabel(/Constraints/).pressSequentially("Use Python\nEU only", { delay: 25 });
    await pause(page, 600);
    await page.getByRole("button", { name: "Submit mission" }).click();
    await expect(page.getByTestId("mission-stage")).toHaveText("CLARIFYING");
    await pause(page, 1200);
    await page
      .getByLabel("Which payment provider and refund policy apply?")
      .pressSequentially("A hosted provider with nightly reconciliation", { delay: 20 });
    await pause(page, 600);
    await page.getByRole("button", { name: "Submit answers" }).click();
    await expect(page.getByTestId("mission-stage")).toHaveText("AWAITING_CHARTER_APPROVAL");
    await expect(page.getByTestId("charter-version")).toHaveText("v1");
    await pause(page, 1500);
    await page.getByRole("button", { name: "Approve charter" }).click();
    await expect(page.getByTestId("mission-stage")).toHaveText("CHARTER_APPROVED");
    await pause(page, 1500);

    // 2. Switch to the governed demo mission and tour every view in order.
    await selectMission(page, demo);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");

    await gotoView(page, "Mission Control");
    await expect(page.getByTestId("mission-stage")).toHaveText("EXECUTION");
    await expect(page.getByTestId("stage-EXECUTION")).toHaveAttribute("data-state", "current");
    await pause(page, 1500);

    await gotoView(page, "Agent Workforce");
    await expect(page.locator('[data-testid^="session-"]').first()).toBeVisible();
    await pause(page, 1500);
    await page.getByRole("button", { name: "terminated" }).click();
    await pause(page, 1000);

    await gotoView(page, "Task Explorer");
    await expect(page.getByTestId("task-t-catalog")).toBeVisible();
    await expect(page.getByTestId("cmax-meter")).toHaveText("1 / 4");
    await pause(page, 1500);

    await gotoView(page, "Knowledge Hub");
    for (const zone of [
      /1\. Mission Charter/,
      /2\. Research Library/,
      /3\. Summary Notes/,
      /4\. Shared Watchlist/,
      /5\. Cross-Agent Research Requests/,
      /6\. Mission & Agent Logs/,
      /7\. Access Control & Decisions/,
    ]) {
      await page.getByRole("tab", { name: zone }).click();
      await expect(page.getByRole("tab", { name: zone })).toHaveAttribute("aria-selected", "true");
      await expect(page.getByTestId("acl-badge")).toHaveText("ACL: read allowed");
      await pause(page, 900);
    }

    await gotoView(page, "Issues & Permissions");
    await expect(page.getByTestId("gate-banner")).toContainText("blocked by 1 unresolved mandatory issue");
    await pause(page, 1500);
    await expect(page.locator('[data-outcome="APPROVE"]')).toHaveCount(1);
    await expect(page.locator('[data-outcome="ALTERNATIVE"]')).toHaveCount(1);
    await expect(page.locator('[data-outcome="DENY"]')).toHaveCount(2);
    await page.locator('[data-outcome="ALTERNATIVE"]').scrollIntoViewIfNeeded();
    await pause(page, 1500);

    await gotoView(page, "Verification & Replay");
    await expect(page.getByTestId("qa-L5_FINAL_VERIFIER")).toHaveAttribute("data-state", "PASSED");
    await expect(page.getByTestId("baseline-panel")).toContainText("LOCKED");
    await pause(page, 1500);
    await page.getByRole("region", { name: "Agent Passports" }).getByRole("button").first().click();
    await expect(page.getByRole("dialog", { name: "Agent Passport details" })).toBeVisible();
    await pause(page, 1500);
    await page.getByRole("dialog", { name: "Agent Passport details" }).getByRole("button", { name: "Close" }).click();
    await page.getByLabel("Fixture id").fill(FIXTURE_ID);
    await page.getByRole("button", { name: "Run Time-Machine Replay" }).click();
    await expect(page.getByTestId("replay-result")).toContainText("trace_digest_match");
    await expect(
      page.getByTestId("replay-result").locator("dt", { hasText: "trace_digest_match" }).locator("xpath=following-sibling::dd[1]"),
    ).toHaveText("true");
    await page.getByTestId("replay-result").scrollIntoViewIfNeeded();
    await pause(page, 2000);

    await gotoView(page, "Guardian & Logs");
    await expect(page.getByTestId("authority-banner")).toContainText("MONITOR-ONLY (NO WRITE ACCESS)");
    await expect(page.locator('[data-testid^="alert-"]')).toHaveCount(1);
    await pause(page, 1800);
    await page.getByTestId("cost-total").scrollIntoViewIfNeeded();
    await expect(page.getByTestId("cost-total")).toContainText("USD of 25.000000 USD");
    await pause(page, 1800);

    // 3. The live agent network of the same mission.
    await gotoView(page, "Agent Network");
    await expect(page.getByTestId("agent-network")).toBeVisible();
    await expect(page.getByTestId("node-mission")).toBeVisible();
    await pause(page, 2500);

    // 4. Close on Mission Control.
    await gotoView(page, "Mission Control");
    await pause(page, 1500);
  });
});
