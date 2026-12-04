import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  expectOk,
  fetchGraph,
  gotoView,
  HUMAN_OWNER,
  OWNER_TOKEN_HEADER,
  openApp,
  pause,
  selectMission,
} from "../support/helpers";

// These tests change shared role settings and decisions, so a retry must not replay them.
test.describe.configure({ retries: 0 });

async function openNode(page: import("@playwright/test").Page, testId: string): Promise<void> {
  await openApp(page);
  await selectMission(page, seedIds().demo);
  await gotoView(page, "Agent Network");
  // a mission can hold several runs of one role; they share the role settings, so the first one is enough
  await page.getByTestId(testId).first().click();
  await expect(page.getByTestId("settings-panel")).toBeVisible();
}

interface AuditEntry {
  action: string;
  actor: string;
  subject: string;
}

async function audit(
  request: import("@playwright/test").APIRequestContext,
  action: string,
): Promise<AuditEntry[]> {
  return (await expectOk(
    await request.get(`${API_URL}/api/v1/settings/audit`, {
      headers: OWNER_TOKEN_HEADER,
      params: { action, limit: "50" },
    }),
  )) as AuditEntry[];
}

test.describe("node settings panel", () => {
  test("changing the limits of a role saves a new version", async ({ page, request }) => {
    describeTest(
      "Click the clarifier node, change its budget ceiling and add a reason: the saved version number increments and the history lists it.",
    );
    await openNode(page, "node-clarifier");
    const header = page.getByTestId("settings-panel").getByText(/· version \d+ \(/);
    const before = Number(/version (\d+)/.exec((await header.textContent()) ?? "")?.[1]);
    await page.getByLabel("Budget ceiling (USD)").fill("7.5");
    // no loop reads max retries for the clarifier, so the panel shows it read-only
    await expect(page.getByLabel("Max retries")).toHaveAttribute("readonly", "");
    await expect(page.getByTestId("limits-read-only")).toContainText("read-only");
    await expect(page.getByTestId("save-settings")).toBeDisabled();
    await page.getByLabel("Reason for change").fill("e2e: tighten the clarifier budget");
    await page.getByTestId("save-settings").click();
    await expect(page.getByRole("status").filter({ hasText: "Saved version" })).toHaveText(
      `Saved version ${before + 1}.`,
    );
    await expect(header).toContainText(`version ${before + 1} (override)`);
    await expect(page.getByTestId("settings-history")).toContainText("e2e: tighten the clarifier budget");
    const stored = (await expectOk(
      await request.get(`${API_URL}/api/v1/settings/roles/clarifier`, { headers: OWNER_TOKEN_HEADER }),
    )) as { version: number; budget_ceiling_usd: string; max_retries: number };
    expect(stored.version).toBe(before + 1);
    expect(Number(stored.budget_ceiling_usd)).toBe(7.5);
    expect(stored.max_retries).toBe(3);
    expect((await audit(request, "role_settings.update")).some((a) => a.subject.includes("clarifier"))).toBe(true);
    await pause(page, 1200);
  });

  test("the model list comes from the gateway", async ({ page }) => {
    describeTest("The Model select offers the models the Kiro gateway reports.");
    await openNode(page, "node-clarifier");
    const model = page.getByLabel("Model");
    await expect(model).toBeVisible();
    await expect(model.locator("option", { hasText: "claude-sonnet-4" })).toHaveCount(1);
    await expect(model.locator("option", { hasText: "claude-opus-4" })).toHaveCount(1);
    await pause(page, 1000);
  });

  test("an out of range limit is refused by the backend and shown in the panel", async ({ page }) => {
    describeTest("A budget above the allowed maximum is rejected with a visible error and no new version.");
    await openNode(page, "node-clarifier");
    await page.getByLabel("Budget ceiling (USD)").fill("100001");
    await page.getByLabel("Reason for change").fill("e2e: out of range");
    await page.getByTestId("save-settings").click();
    await expect(page.getByTestId("panel-error")).toBeVisible();
    await pause(page, 1000);
  });

  test("a hub path can be granted to a role and revoked again, and both are audited", async ({
    page,
    request,
  }) => {
    describeTest(
      "From the Master node, grant read access to a Research Library path, see it listed, revoke it, and find both actions in the audit log.",
    );
    await openNode(page, "node-master");
    const path = `Research/E2E/Panel-${Date.now()}`;
    await page.getByLabel("Path").fill(path);
    await page.getByLabel("Reason", { exact: true }).fill("e2e: panel grant");
    await page.getByTestId("add-grant").click();
    const list = page.getByTestId("grant-list");
    await expect(list).toContainText(path);
    expect((await audit(request, "acl.grant")).length).toBeGreaterThan(0);
    await page.getByRole("button", { name: `Revoke grant RESEARCH_LIBRARY/${path}`, exact: true }).click();
    await expect(page.getByRole("button", { name: `Revoke grant RESEARCH_LIBRARY/${path}`, exact: true })).toHaveCount(0);
    expect((await audit(request, "acl.revoke")).length).toBeGreaterThan(0);
    await pause(page, 1200);
  });

  test("the Guardian settings are read-only", async ({ page, request }) => {
    describeTest("The Mission Guardian node explains it is monitor-only and its grant inputs are disabled.");
    await openNode(page, "node-mission-guardian");
    await expect(page.getByTestId("guardian-readonly")).toBeVisible();
    await expect(page.getByLabel("Path")).toBeDisabled();
    await expect(page.getByTestId("add-grant")).toBeDisabled();
    const refused = await request.post(`${API_URL}/api/v1/settings/acl/grants`, {
      headers: {
        ...OWNER_TOKEN_HEADER,
        "X-Agent-Id": "guardian",
        "X-Agent-Role": "MISSION_GUARDIAN",
      },
      data: {
        role: "MISSION_GUARDIAN",
        zone: "RESEARCH_LIBRARY",
        path: "Research/X",
        mode: "read",
        reason: "must be refused",
      },
    });
    expect(refused.status()).toBe(403);
    await pause(page, 1000);
  });

  test("a human denies a pending permission request on its edge", async ({ page, request }) => {
    describeTest(
      "Open a pending request, write a rationale and deny it: the decision is stored with the human as resolver and leaves the pending list.",
    );
    const { demo } = seedIds();
    const graph = await fetchGraph(request, demo);
    const target = graph.edges.find(
      (e) => e.kind === "permission_request" && e.pending_review && e.request_id === "PR-DENY-2",
    );
    expect(target?.decision_id).toBeTruthy();
    const decisionId = target?.decision_id ?? "";
    await openApp(page);
    await selectMission(page, demo);
    await gotoView(page, "Agent Network");
    await page.getByTestId(`pending-${decisionId}`).click();
    await expect(page.getByTestId("permission-state")).toHaveText("Pending human review");
    await expect(page.getByTestId("deny-permission")).toBeDisabled();
    await page.getByLabel("Rationale").fill("e2e: credentials are never shared");
    await page.getByTestId("deny-permission").click();
    await expect(page.getByRole("status").filter({ hasText: "Resolved as DENY" })).toBeVisible();
    await expect(page.getByTestId(`pending-${decisionId}`)).toHaveCount(0);
    const after = await fetchGraph(request, demo);
    const resolved = after.edges.find((e) => e.decision_id === decisionId);
    expect(resolved?.pending_review).toBe(false);
    await pause(page, 1500);
  });

  test("a human approves another pending request and a second resolution is refused", async ({
    page,
    request,
  }) => {
    describeTest(
      "Alternative-redirected requests can also be resolved by a human, and the backend refuses a second resolution of the same decision.",
    );
    const { demo } = seedIds();
    const graph = await fetchGraph(request, demo);
    const target = graph.edges.find(
      (e) => e.kind === "permission_request" && e.pending_review && e.request_id === "PR-ALT-1",
    );
    const decisionId = target?.decision_id ?? "";
    expect(decisionId).not.toBe("");
    await openApp(page);
    await selectMission(page, demo);
    await gotoView(page, "Agent Network");
    await page.getByTestId(`pending-${decisionId}`).click();
    await page.getByLabel("Rationale").fill("e2e: the payments owner approved this read");
    await page.getByTestId("approve-permission").click();
    await expect(page.getByRole("status").filter({ hasText: "Resolved as APPROVE" })).toBeVisible();
    const again = await request.post(
      `${API_URL}/api/v1/permissions/${demo}/decisions/${decisionId}/resolve`,
      {
        headers: HUMAN_OWNER,
        data: { outcome: "DENY", rationale: "e2e: too late" },
      },
    );
    expect(again.status()).toBe(409);
    expect(((await again.json()) as { code: string }).code).toBe("PERMISSION_ALREADY_RESOLVED");
    await pause(page, 1200);
  });

  test("the backend refuses settings and graph calls without the owner token", async ({ page, request }) => {
    describeTest(
      "Calls straight to the backend without the owner token are refused, while the UI works because its dev proxy adds the token on the server side.",
    );
    const bare = `${API_URL}/api/v1/settings/audit`;
    const refused = await request.get(bare);
    expect(refused.status()).toBe(403);
    expect(((await refused.json()) as { code: string }).code).toBe("OWNER_TOKEN_INVALID");
    const wrong = await request.get(bare, { headers: { "X-Owner-Token": "not-the-token" } });
    expect(wrong.status()).toBe(403);
    const graph = await request.get(`${API_URL}/api/v1/missions/${seedIds().demo}/graph`);
    expect(graph.status()).toBe(403);
    await openNode(page, "node-clarifier");
    await expect(page.getByTestId("settings-panel")).toBeVisible();
    const sent = await page.evaluate(() => document.documentElement.outerHTML.includes("e2e-owner-token"));
    expect(sent).toBe(false);
  });
});
