import { expect, test } from "@playwright/test";

import { API_URL, FIXTURE_ID, seedIds } from "../support/env";
import { describeTest, gotoView, openApp, pause, selectMission } from "../support/helpers";

interface Passport {
  agent_role: string;
  session_id: string;
  token_usage: number;
  cost_usd: string;
  digest: string;
}

test.describe("verification, passports and time-machine replay", () => {
  test("the five-level QA pyramid reports every level passed", async ({ page }) => {
    describeTest("Point, Group Handler, Module, Protected Production Baseline and Final Mission Verifier all show PASSED.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Verification & Replay");
    for (const level of [
      "L1_POINT_AND_SECURITY",
      "L2_GROUP_HANDLER",
      "L3_MODULE_INTEGRATION",
      "L4_BASELINE_REGRESSION",
      "L5_FINAL_VERIFIER",
    ]) {
      await expect(page.getByTestId(`qa-${level}`)).toHaveAttribute("data-state", "PASSED");
    }
    await expect(page.getByTestId("qa-L1_POINT_AND_SECURITY")).toContainText("Point");
    await expect(page.getByTestId("qa-L4_BASELINE_REGRESSION")).toContainText(
      "Protected Production Baseline",
    );
    await expect(page.getByTestId("qa-L5_FINAL_VERIFIER")).toContainText("Final Mission Verifier");
    await pause(page, 1000);
  });

  test("the protected baseline panel is locked, intact and shows no new failures", async ({
    page,
  }) => {
    describeTest("The /tests/baseline/ panel is marked LOCKED with integrity intact and zero newly introduced failures.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Verification & Replay");
    const panel = page.getByTestId("baseline-panel");
    await expect(panel).toContainText("LOCKED");
    await expect(panel).toContainText("Baseline regression: 1/1 passing, 0 newly introduced failures");
    await expect(panel).toContainText("Integrity: intact");
    await expect(panel).toContainText("Task-level point tests: 2/2 passed");
    await pause(page, 1000);
  });

  test("passports open a detail dialog with the packet hash and token cost, and close again", async ({
    page,
  }) => {
    describeTest("Click an Agent Passport to inspect packet_sha256, grants, tools, evidence and cost, then close the dialog.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Verification & Replay");
    const passports = page.getByRole("region", { name: "Agent Passports" });
    const buttons = passports.getByRole("button");
    await expect(buttons.first()).toBeVisible();
    await expect.poll(() => buttons.count()).toBeGreaterThanOrEqual(17);
    await buttons.first().click();
    const dialog = page.getByRole("dialog", { name: "Agent Passport details" });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText("packet_sha256:");
    await expect(dialog).toContainText(/[0-9a-f]{64}/);
    await expect(dialog).toContainText("grant_ids:");
    await expect(dialog).toContainText("tools_invoked:");
    await expect(dialog).toContainText(/tokens \d+ · cost [0-9.]+ USD/);
    await pause(page, 1200);
    await dialog.getByRole("button", { name: "Close" }).click();
    await expect(dialog).toHaveCount(0);
  });

  test("passport integrity: every session is fresh, every digest is unique and costs add up", async ({
    request,
  }) => {
    describeTest("The passports API returns unique session ids and digests, and the token-priced costs sum to the guardian total.");
    const { demo } = seedIds();
    const response = await request.get(`${API_URL}/api/v1/missions/${demo}/passports`);
    expect(response.status()).toBe(200);
    const passports = (await response.json()) as Passport[];
    expect(passports.length).toBeGreaterThanOrEqual(17);
    expect(new Set(passports.map((p) => p.session_id)).size).toBe(passports.length);
    expect(new Set(passports.map((p) => p.digest)).size).toBe(passports.length);
    const roles = new Set(passports.map((p) => p.agent_role));
    for (const role of ["clarifier", "master", "permission-agent", "mission-guardian", "architect"]) {
      expect(roles.has(role), `passport for ${role}`).toBe(true);
    }
    const total = passports.reduce((sum, p) => sum + Number(p.cost_usd), 0);
    const guardian = (await (
      await request.get(`${API_URL}/api/v1/missions/${demo}/guardian`)
    ).json()) as { cost: { total_cost_usd: string; entries: number } };
    expect(Math.abs(total - Number(guardian.cost.total_cost_usd))).toBeLessThan(0.0001);
    expect(guardian.cost.entries).toBe(passports.length);
  });

  test("the replayed fixture mission lists Challenger verdicts from its recorded runs", async ({
    page,
  }) => {
    describeTest("The mission created by replaying the recorded fixture shows Challenger verdict cards and many passports.");
    await openApp(page);
    await selectMission(page, seedIds().replay);
    await gotoView(page, "Verification & Replay");
    const verdicts = page.getByRole("region", { name: "Challenger verdicts" });
    await expect(verdicts.locator("article").first()).toBeVisible();
    await expect(verdicts).not.toContainText("No Challenger runs recorded.");
    await expect(page.getByRole("region", { name: "Agent Passports" }).getByRole("button")).toHaveCount(17);
    await pause(page, 1000);
  });

  test("Time-Machine Replay reproduces the recorded trace with zero external calls", async ({
    page,
  }) => {
    describeTest(
      "Replay fixture demo-ecommerce-patchpilot offline: 17 steps, trace digest matches the recording and external_calls_made is 0.",
    );
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Verification & Replay");
    await page.getByLabel("Fixture id").fill(FIXTURE_ID);
    await page.getByRole("button", { name: "Run Time-Machine Replay" }).click();
    const result = page.getByTestId("replay-result");
    await expect(result).toBeVisible();
    await expect(result.locator("dt", { hasText: "external_calls_made" }).locator("xpath=following-sibling::dd[1]")).toHaveText("0");
    await expect(result.locator("dt", { hasText: "trace_digest_match" }).locator("xpath=following-sibling::dd[1]")).toHaveText(
      "true",
    );
    await expect(result.locator("dt", { hasText: "steps" }).locator("xpath=following-sibling::dd[1]")).toHaveText("17");
    await expect(result.locator("dt", { hasText: "total cost" }).locator("xpath=following-sibling::dd[1]")).toHaveText(/^[0-9]+\.[0-9]+$/);
    await expect(result.locator("dt", { hasText: "replayed mission" }).locator("xpath=following-sibling::dd[1]")).toContainText(
      `replay-${FIXTURE_ID}`,
    );
    await pause(page, 1500);
  });

  test("a replay is deterministic: two API replays agree on digest, steps and cost", async ({
    request,
  }) => {
    describeTest("Two POST /replay calls return identical step counts, costs and matching digests, each in its own mission.");
    const url = `${API_URL}/api/v1/missions/${seedIds().demo}/replay`;
    const first = (await (await request.post(url, { data: { fixture_id: FIXTURE_ID } })).json()) as Record<
      string,
      unknown
    >;
    const second = (await (await request.post(url, { data: { fixture_id: FIXTURE_ID } })).json()) as Record<
      string,
      unknown
    >;
    for (const run of [first, second]) {
      expect(run.trace_digest_match).toBe(true);
      expect(run.external_calls_made).toBe(0);
      expect(run.step_count).toBe(17);
    }
    expect(first.total_cost_usd).toBe(second.total_cost_usd);
    expect(first.replayed_mission_id).not.toBe(second.replayed_mission_id);
  });
});
