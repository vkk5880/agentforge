import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  expectOk,
  FIXER,
  gotoView,
  listIssues,
  MASTER,
  openApp,
  pause,
  refreshView,
  selectMission,
} from "../support/helpers";

// The lifecycle test creates an issue on a shared mission, so a retry must not replay it.
test.describe.configure({ retries: 0 });

test.describe("central issue hub and the Master stage gate", () => {
  test("the Guardian-opened drift issue blocks the stage gate on the demo mission", async ({
    page,
    request,
  }) => {
    describeTest(
      "The mandatory MISSION_DRIFT issue opened by the Guardian sits in the OPEN column and the gate banner reports the block.",
    );
    const { demo } = seedIds();
    const drift = (await listIssues(request, demo)).find((i) => i.issue_type === "MISSION_DRIFT");
    expect(drift).toBeDefined();
    const issueId = drift?.issue_id ?? "";

    await openApp(page);
    await selectMission(page, demo);
    await gotoView(page, "Issues & Permissions");
    const banner = page.getByTestId("gate-banner");
    await expect(banner).toContainText("Master Stage Gate blocked by 1 unresolved mandatory issue");
    await expect(banner).toContainText(issueId);
    const row = page.getByTestId(`column-OPEN`).getByTestId(`issue-${issueId}`);
    await expect(row).toBeVisible();
    await expect(row).toHaveAttribute("data-blocking", "true");
    await expect(row).toContainText("MISSION_DRIFT · MANDATORY");
    await expect(row).toContainText("Auth research that drifted into payments");

    const gate = await request.post(`${API_URL}/api/v1/issues/${demo}/gates/RESEARCH_APPROVAL`, {
      headers: MASTER,
    });
    expect(gate.status()).toBe(409);
    const body = (await gate.json()) as { code: string; blocking_issue_ids: string[] };
    expect(body.code).toBe("STAGE_GATE_BLOCKED");
    expect(body.blocking_issue_ids).toEqual([issueId]);
    await pause(page, 1000);
  });

  test("an issue moves through triage, fix and independent verification until the gate clears", async ({
    page,
    request,
  }) => {
    describeTest(
      "Open a mandatory issue, route it to the Architect, fix it, verify it with a fresh verifier and watch the banner and columns change.",
    );
    const { gate } = seedIds();
    const issues = `${API_URL}/api/v1/issues/${gate}`;

    await openApp(page);
    await selectMission(page, gate);
    await gotoView(page, "Issues & Permissions");
    await expect(page.getByTestId("gate-banner")).toContainText(
      "No mandatory issue is blocking the Master Stage Gate.",
    );
    await expect(page.getByText("No permission decisions yet.")).toBeVisible();
    await pause(page, 800);

    // Open: the gate is blocked.
    const opened = (await expectOk(
      await request.post(issues, {
        headers: MASTER,
        data: {
          issue_type: "MISSION_DRIFT",
          severity: "MANDATORY",
          title: "Research drifted away from the charter",
          description: "The payments research ignores the agreed refund scope.",
          evidence_refs: ["branch:research/gate"],
          recommended_action: "Route to the Architect for scope repair",
        },
      }),
      201,
    )) as { issue_id: string; status: string };
    const id = opened.issue_id;
    expect(opened.status).toBe("OPEN");
    await refreshView(page, "Issues & Permissions");
    await expect(page.getByTestId("column-OPEN").getByTestId(`issue-${id}`)).toBeVisible();
    await expect(page.getByTestId("gate-banner")).toContainText(
      "blocked by 1 unresolved mandatory issue",
    );
    const blocked = await request.post(`${issues}/gates/RESEARCH_APPROVAL`, { headers: MASTER });
    expect(blocked.status()).toBe(409);
    await pause(page, 1000);

    // Triage: routed to a specialist role, no longer OPEN, still blocking.
    const routed = (await expectOk(
      await request.post(`${issues}/${id}/triage`, {
        headers: MASTER,
        data: { severity: "MANDATORY" },
      }),
    )) as { target_specialist_role: string };
    expect(routed.target_specialist_role).toBe("architect");
    await refreshView(page, "Issues & Permissions");
    await expect(page.getByTestId("column-OPEN").getByTestId(`issue-${id}`)).toHaveCount(0);
    await expect(page.getByTestId(`issue-${id}`)).toContainText("routed to architect");
    await expect(page.getByTestId(`issue-${id}`)).toHaveAttribute("data-blocking", "true");
    await pause(page, 1000);

    // Fix: the specialist reports FIXED, which still blocks until a verifier confirms it.
    for (const to of ["IN_PROGRESS", "FIXED"]) {
      await expectOk(
        await request.post(`${issues}/${id}/transition`, {
          headers: FIXER,
          data: { to_status: to, fix_artifact_refs: ["research/gate/fixed"] },
        }),
      );
    }
    await refreshView(page, "Issues & Permissions");
    await expect(page.getByTestId("column-FIXED").getByTestId(`issue-${id}`)).toBeVisible();
    await expect(page.getByTestId("gate-banner")).toContainText(
      "blocked by 1 unresolved mandatory issue",
    );
    const unverified = await request.post(`${issues}/gates/RESEARCH_APPROVAL`, { headers: MASTER });
    expect(unverified.status()).toBe(409);
    expect(((await unverified.json()) as { unverified_fixed_ids: string[] }).unverified_fixed_ids).toEqual([
      id,
    ]);
    await pause(page, 1000);

    // Verify: a fresh Verifier session passes, the issue is RESOLVED and the gate opens.
    const verified = (await expectOk(
      await request.post(`${issues}/${id}/verify`, { headers: MASTER }),
    )) as { passed: boolean; new_status: string };
    expect(verified.passed).toBe(true);
    expect(verified.new_status).toBe("RESOLVED");
    await refreshView(page, "Issues & Permissions");
    await expect(page.getByTestId("column-RESOLVED").getByTestId(`issue-${id}`)).toBeVisible();
    await expect(page.getByTestId("gate-banner")).toContainText(
      "No mandatory issue is blocking the Master Stage Gate.",
    );
    await expect(page.getByTestId(`issue-${id}`)).toHaveAttribute("data-blocking", "false");
    expect((await request.post(`${issues}/gates/RESEARCH_APPROVAL`, { headers: MASTER })).status()).toBe(
      200,
    );
    await pause(page, 1200);
  });

  test("the status filter and the mandatory-only toggle narrow the issue board", async ({
    page,
    request,
  }) => {
    describeTest("Filtering the demo board by status RESOLVED hides the open drift issue; the toggle keeps mandatory ones.");
    const { demo } = seedIds();
    const drift = (await listIssues(request, demo)).find((i) => i.issue_type === "MISSION_DRIFT");
    const id = drift?.issue_id ?? "";
    await openApp(page);
    await selectMission(page, demo);
    await gotoView(page, "Issues & Permissions");
    await expect(page.getByTestId(`issue-${id}`)).toBeVisible();

    await page.getByLabel("Mandatory only").check();
    await expect(page.getByTestId(`issue-${id}`)).toBeVisible();
    await page.getByLabel("Mandatory only").uncheck();

    await page.getByLabel("Status", { exact: true }).selectOption("RESOLVED");
    await expect(page.getByTestId(`issue-${id}`)).toHaveCount(0);
    await expect(page.getByTestId("column-RESOLVED")).toContainText("RESOLVED (0)");
    await page.getByLabel("Status", { exact: true }).selectOption("OPEN");
    await expect(page.getByTestId(`issue-${id}`)).toBeVisible();
    await pause(page, 800);
  });

  test("the stage gate endpoint is restricted to the Master and unknown issues return 404", async ({
    request,
  }) => {
    describeTest("A fixer calling the gate is refused with 403; verifying an unknown issue id is a clean 404.");
    const { demo } = seedIds();
    const gate = await request.post(`${API_URL}/api/v1/issues/${demo}/gates/RESEARCH_APPROVAL`, {
      headers: FIXER,
    });
    expect(gate.status()).toBe(403);
    const missing = await request.post(`${API_URL}/api/v1/issues/${demo}/no-such-issue/verify`, {
      headers: MASTER,
    });
    expect(missing.status()).toBe(404);
    expect(((await missing.json()) as { code: string }).code).toBe("ISSUE_NOT_FOUND");
  });
});
