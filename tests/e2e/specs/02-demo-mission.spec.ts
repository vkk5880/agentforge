import { expect, test } from "@playwright/test";

import { GATEWAY_URL, seedIds } from "../support/env";
import { describeTest, openApp, pause, selectMission } from "../support/helpers";

const OBJECTIVE =
  "E2E intake: build a secure e-commerce checkout with refunds and fix the password-reset defect";

interface GatewayLog {
  spawns: { role: string; session_id: string; failed: boolean; flags?: Record<string, boolean> }[];
  terminated: string[];
}

test.describe("demo mission", () => {
  test("intake form rejects an empty objective with a visible message", async ({ page }) => {
    describeTest("Submitting the intake form without text shows a validation alert and creates nothing.");
    await openApp(page);
    await page.getByRole("button", { name: "Submit mission" }).click();
    await expect(page.getByRole("alert")).toHaveText("Describe the mission before submitting.");
    await expect(page.getByRole("heading", { name: "Start a mission" })).toBeVisible();
  });

  test("a user starts a mission, answers the Clarifier, and approves the charter", async ({
    page,
    request,
  }) => {
    describeTest(
      "Full intake flow through the real backend: clarifying questions, answers, charter draft v1, approval and the pipeline moving to CHARTER_APPROVED.",
    );
    await openApp(page);
    await page.getByLabel("Mission objective").fill(OBJECTIVE);
    await page.getByLabel(/Constraints/).fill("Use Python\nEU only");
    await page.getByRole("button", { name: "Submit mission" }).click();

    // The scripted Clarifier asks one question, so the mission waits in CLARIFYING.
    await expect(page.getByTestId("mission-stage")).toHaveText("CLARIFYING");
    await expect(page.getByRole("heading", { name: "Clarifier questions" })).toBeVisible();
    const question = page.getByLabel("Which payment provider and refund policy apply?");
    await expect(question).toBeVisible();
    await expect(page.getByTestId("stage-CLARIFYING")).toHaveAttribute("data-state", "current");
    await expect(page.getByTestId("stage-DRAFT")).toHaveAttribute("data-state", "done");
    await expect(page.getByTestId("stage-CHARTER_APPROVED")).toHaveAttribute(
      "data-state",
      "pending",
    );
    await pause(page, 800);

    // An unanswered submit is blocked in the browser before any request is sent.
    await page.getByRole("button", { name: "Submit answers" }).click();
    await expect(page.getByRole("alert")).toHaveText(
      "Answer every clarification question before submitting.",
    );

    await question.fill("A hosted provider with nightly reconciliation");
    await page.getByRole("button", { name: "Submit answers" }).click();

    // The Master drafts the charter from the answers; it is version 1 and awaits approval.
    await expect(page.getByTestId("mission-stage")).toHaveText("AWAITING_CHARTER_APPROVAL");
    const charter = page.getByRole("article", { name: "Mission Charter" });
    await expect(charter).toBeVisible();
    await expect(page.getByTestId("charter-version")).toHaveText("v1");
    await expect(charter).toContainText("Deliver a secure e-commerce checkout with refunds");
    await expect(charter.getByRole("listitem").filter({ hasText: "Refunds are reconciled" })).toBeVisible();
    await pause(page, 1000);

    await charter.getByRole("button", { name: "Approve charter" }).click();
    await expect(page.getByTestId("mission-stage")).toHaveText("CHARTER_APPROVED");
    await expect(charter).toContainText("Approved by mission-control-user");
    await expect(page.getByRole("button", { name: "Approve charter" })).toHaveCount(0);
    await expect(page.getByTestId("stage-CHARTER_APPROVED")).toHaveAttribute(
      "data-state",
      "current",
    );
    await expect(page.getByTestId("stage-AWAITING_CHARTER_APPROVAL")).toHaveAttribute(
      "data-state",
      "done",
    );
    await expect(page.getByTestId("stage-BROAD_RESEARCH")).toHaveAttribute("data-state", "pending");
    await pause(page, 800);

    // Every agent run was a fresh session with all inheritance flags false, then terminated.
    const log = (await (await request.get(`${GATEWAY_URL}/_e2e/spawns`)).json()) as GatewayLog;
    const roles = log.spawns.map((s) => s.role);
    expect(roles).toContain("clarifier");
    expect(roles).toContain("master");
    for (const spawn of log.spawns.filter((s) => !s.failed)) {
      expect(spawn.flags).toEqual({
        include_memory: false,
        include_lessons: false,
        include_project: false,
        keep: false,
      });
      expect(log.terminated).toContain(spawn.session_id);
    }
  });

  test("the seeded demo mission shows its approved charter and the full stage pipeline", async ({
    page,
  }) => {
    describeTest(
      "The governed demo mission is in EXECUTION: earlier pipeline stages are done, later ones pending, charter approved.",
    );
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await expect(page.getByTestId("mission-stage")).toHaveText("EXECUTION");
    await expect(page.getByTestId("stage-EXECUTION")).toHaveAttribute("data-state", "current");
    await expect(page.getByTestId("stage-EXECUTION")).toHaveAttribute("aria-current", "step");
    for (const done of ["DRAFT", "CLARIFYING", "CHARTER_APPROVED", "BROAD_RESEARCH", "PLANNING"]) {
      await expect(page.getByTestId(`stage-${done}`)).toHaveAttribute("data-state", "done");
    }
    for (const pending of ["VERIFICATION", "COMPLETED"]) {
      await expect(page.getByTestId(`stage-${pending}`)).toHaveAttribute("data-state", "pending");
    }
    const charter = page.getByRole("article", { name: "Mission Charter" });
    await expect(page.getByTestId("charter-version")).toHaveText("v1");
    await expect(charter).toContainText("Approved by e2e-reviewer");
    await expect(charter.getByRole("listitem").filter({ hasText: /^Catalog$/ })).toBeVisible();
    await pause(page, 800);
  });
});
