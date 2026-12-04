import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  expectOk,
  fetchGraph,
  gotoView,
  openApp,
  pause,
  selectMission,
} from "../support/helpers";

// These tests change shared mission state, so a retry must not replay them.
test.describe.configure({ retries: 0 });

async function openNetwork(page: import("@playwright/test").Page, missionId: string): Promise<void> {
  await openApp(page);
  await selectMission(page, missionId);
  await gotoView(page, "Agent Network");
  await expect(page.getByTestId("agent-network")).toBeVisible();
}

test.describe("agent network", () => {
  test("Agent Network is the eighth sidebar section", async ({ page }) => {
    describeTest("The sidebar lists eight sections and Agent Network is the last one.");
    await openApp(page);
    const buttons = page
      .getByRole("navigation", { name: "Mission Control sections" })
      .getByRole("button");
    await expect(buttons).toHaveCount(8);
    await expect(buttons.last()).toHaveText("Agent Network");
  });

  test("a mission without runs says so", async ({ page }) => {
    describeTest("The empty mission has no agent runs, so the network shows its empty message.");
    await openNetwork(page, seedIds().empty);
    await expect(page.getByTestId("network-empty")).toBeVisible();
    await expect(page.getByTestId("node-mission")).toBeVisible();
  });

  test("the seeded mission renders one node per backend graph node and its edges", async ({
    page,
    request,
  }) => {
    describeTest(
      "The graph of the governed mission is built from real audit, hub and permission rows: every backend node is drawn, with edges between them.",
    );
    const { demo } = seedIds();
    const graph = await fetchGraph(request, demo);
    await openNetwork(page, demo);
    await expect(page.getByTestId("node-mission")).toBeVisible();
    await expect(page.getByTestId("node-knowledge_hub")).toBeVisible();
    await expect(page.getByTestId("node-issue_hub")).toBeVisible();
    await expect(page.getByTestId("node-master")).toBeVisible();
    await expect(page.getByTestId("node-mission-guardian")).toBeVisible();
    await expect(page.locator('[data-testid^="node-"]')).toHaveCount(graph.nodes.length);
    await expect.poll(() => page.locator(".react-flow__edge").count()).toBeGreaterThan(5);
    await pause(page, 1500);
  });

  test("a new agent run appears in the open page over the live stream without a reload", async ({
    page,
    request,
  }) => {
    describeTest(
      "While the network is open, a mission answer makes the Master run; its node shows up and pulses without a page reload.",
    );
    const created = (await expectOk(
      await request.post(`${API_URL}/api/v1/missions`, {
        data: {
          title: "Live network mission",
          raw_request: "E2E live network: build a checkout with refunds",
        },
      }),
      201,
    )) as { mission_id: string; pending_questions: { question_id: string }[] };
    await openNetwork(page, created.mission_id);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
    await expect(page.getByTestId("node-clarifier")).toBeVisible();
    await expect(page.getByTestId("node-master")).toHaveCount(0);
    await page.evaluate(() => {
      (window as unknown as { __noReload: boolean }).__noReload = true;
    });

    await expectOk(
      await request.post(`${API_URL}/api/v1/missions/${created.mission_id}/clarify`, {
        data: {
          answers: created.pending_questions.map((q) => ({
            question_id: q.question_id,
            answer: "A hosted provider with nightly reconciliation",
          })),
        },
      }),
    );
    await expect(page.getByTestId("node-master")).toBeVisible();
    await expect(page.getByTestId("node-master")).toHaveAttribute("data-pulse", "true");
    expect(
      await page.evaluate(() => (window as unknown as { __noReload?: boolean }).__noReload),
    ).toBe(true);
    await pause(page, 1500);
  });

  test("pending permission requests are listed and open the permission panel", async ({
    page,
    request,
  }) => {
    describeTest(
      "Permission requests the policy refused or redirected wait for a human: they are listed and open on their edge.",
    );
    const { demo } = seedIds();
    const graph = await fetchGraph(request, demo);
    const pending = graph.edges.filter((e) => e.kind === "permission_request" && e.pending_review);
    expect(pending.length).toBeGreaterThanOrEqual(3);
    await openNetwork(page, demo);
    for (const edge of pending) {
      await expect(page.getByTestId(`pending-${edge.decision_id}`)).toBeVisible();
    }
    await page.getByTestId(`pending-${pending[0]?.decision_id}`).click();
    await expect(page.getByTestId("settings-panel")).toBeVisible();
    await expect(page.getByTestId("permission-state")).toHaveText("Pending human review");
    await pause(page, 1200);
  });
});
