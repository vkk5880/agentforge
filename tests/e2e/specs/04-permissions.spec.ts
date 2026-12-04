import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  gotoView,
  MASTER,
  openApp,
  pause,
  selectMission,
  WORKER,
} from "../support/helpers";

async function openGovernance(page: import("@playwright/test").Page): Promise<void> {
  await openApp(page);
  await selectMission(page, seedIds().demo);
  await gotoView(page, "Issues & Permissions");
  await expect(page.getByRole("heading", { name: "Permission Agent decisions" })).toBeVisible();
}

test.describe("permission decisions", () => {
  test("an APPROVE decision shows the minimal scoped grant", async ({ page }) => {
    describeTest("The Permission Agent approved a read of research/auth/overview and the backend minted a grant.");
    await openGovernance(page);
    const approve = page.locator('[data-outcome="APPROVE"]');
    await expect(approve).toHaveCount(1);
    await expect(approve).toContainText("Request PR-APPROVE-1");
    await expect(approve).toContainText("Rationale:");
    await expect(approve).toContainText("research/auth/overview");
    await expect(approve).toContainText(/Grant [0-9a-f]{32}/);
    await expect(approve).not.toContainText("human approval required");
    await pause(page, 1000);
  });

  test("an ALTERNATIVE decision points to the safe verified summary instead of raw data", async ({
    page,
  }) => {
    describeTest("A raw payments read is redirected to the verified payments summary note.");
    await openGovernance(page);
    const alternative = page.locator('[data-outcome="ALTERNATIVE"]');
    await expect(alternative).toHaveCount(1);
    await expect(alternative).toContainText("Request PR-ALT-1");
    await expect(alternative).toContainText("Safe Verified Alternative Summary:");
    await expect(alternative).toContainText("research/payments");
    await expect(alternative).not.toContainText("Grant ");
    await pause(page, 1000);
  });

  test("DENY decisions explain the reason and the backend policy escalates secrets to a human", async ({
    page,
  }) => {
    describeTest(
      "Two denials: one by the Permission Agent, one forced by the backend policy for a credentials path with human approval required.",
    );
    await openGovernance(page);
    const denied = page.locator('[data-outcome="DENY"]');
    await expect(denied).toHaveCount(2);
    const agentDenial = page.locator('[data-outcome="DENY"]', { hasText: "Request PR-DENY-1" });
    await expect(agentDenial).toContainText("Denial Reason:");
    await expect(agentDenial).toContainText("not needed for the stated task");
    await expect(agentDenial).not.toContainText("human approval required");
    const policyDenial = page.locator('[data-outcome="DENY"]', { hasText: "Request PR-DENY-2" });
    await expect(policyDenial).toContainText("Blocked by backend policy");
    await expect(policyDenial).toContainText("secrets and credentials cannot be granted");
    await expect(policyDenial).toContainText("human approval required");
    await pause(page, 1000);
  });

  test("the backend ACL enforces what the decisions say: denied, alternative-only and granted reads", async ({
    request,
  }) => {
    describeTest(
      "Replay the worker's reads against the API: out-of-branch raw read is 403, the approved path is readable, secrets stay blocked.",
    );
    const { demo } = seedIds();
    const hub = `${API_URL}/api/v1/hub/${demo}/artifacts`;

    const raw = await request.get(hub, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/payments/schema.md" },
      headers: WORKER,
    });
    expect(raw.status()).toBe(403);
    expect(((await raw.json()) as { code: string }).code).toBe("PERMISSION_DENIED");

    const granted = await request.get(hub, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/auth/overview" },
      headers: WORKER,
    });
    expect(granted.status()).toBe(200);
    expect(((await granted.json()) as { content: string }).content).toContain("Argon2id");

    const pricing = await request.get(hub, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/payments/pricing.md" },
      headers: WORKER,
    });
    expect(pricing.status()).toBe(403);
  });

  test("a mismatched identity cannot file a permission request for another agent", async ({
    request,
  }) => {
    describeTest("Filing a request whose body names a different agent than the X-Agent headers is rejected with 403.");
    const response = await request.post(`${API_URL}/api/v1/permissions/${seedIds().demo}/requests`, {
      headers: WORKER,
      data: {
        request_id: "PR-SPOOF-1",
        requesting_agent_id: "someone-else",
        requesting_run_id: "RUN-W",
        requesting_role: "RESEARCH_WORKER",
        task_id: "TASK-AUTH",
        zone: "RESEARCH_LIBRARY",
        requested_path: "research/auth/overview",
        action: "READ",
        reason: "spoofed",
      },
    });
    expect(response.status()).toBe(403);
    expect(((await response.json()) as { code: string }).code).toBe("PERMISSION_DENIED");
  });

  test("only the Master or Guardian may list permission decisions through the API", async ({
    request,
  }) => {
    describeTest("A research worker is refused the decision list while the Master receives all four decisions.");
    const url = `${API_URL}/api/v1/permissions/${seedIds().demo}/decisions`;
    expect((await request.get(url, { headers: WORKER })).status()).toBe(403);
    const ok = await request.get(url, { headers: MASTER });
    expect(ok.status()).toBe(200);
    const decisions = (await ok.json()) as { outcome: string }[];
    expect(decisions.map((d) => d.outcome).sort()).toEqual([
      "ALTERNATIVE",
      "APPROVE",
      "DENY",
      "DENY",
    ]);
  });
});
