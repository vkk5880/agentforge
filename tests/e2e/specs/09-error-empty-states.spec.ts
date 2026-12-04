import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import { describeTest, gotoView, MASTER, openApp, pause, selectMission } from "../support/helpers";

test.describe("empty and error states", () => {
  test("a mission with no activity shows an empty state in every view", async ({ page }) => {
    describeTest("The empty mission has no sessions, tasks, issues, passports, alerts or logs; each view says so plainly.");
    await openApp(page);
    await selectMission(page, seedIds().empty);

    await gotoView(page, "Agent Workforce");
    await expect(page.getByText("No agent sessions have run for this mission yet.")).toBeVisible();

    await gotoView(page, "Task Explorer");
    await expect(page.getByText("No verified task DAG exists for this mission yet.")).toBeVisible();

    await gotoView(page, "Knowledge Hub");
    await expect(page.getByText("No entries in this zone.")).toBeVisible();

    await gotoView(page, "Issues & Permissions");
    await expect(page.getByTestId("gate-banner")).toContainText(
      "No mandatory issue is blocking the Master Stage Gate.",
    );
    await expect(page.getByText("No permission decisions yet.")).toBeVisible();

    await gotoView(page, "Verification & Replay");
    await expect(page.getByText("No passports recorded.")).toBeVisible();
    await expect(page.getByText("No Challenger runs recorded.")).toBeVisible();
    await expect(page.getByText("No QA report recorded yet.")).toBeVisible();
    for (const level of ["L1_POINT_AND_SECURITY", "L5_FINAL_VERIFIER"]) {
      await expect(page.getByTestId(`qa-${level}`)).toHaveAttribute("data-state", "NOT RUN");
    }

    await gotoView(page, "Guardian & Logs");
    await expect(page.getByText("No alerts. The mission is on track.")).toBeVisible();
    await expect(page.getByText("No completion logs yet.")).toBeVisible();
    await expect(page.getByTestId("cost-total")).toContainText("0.000000 USD of 25.000000 USD");
    await pause(page, 1000);
  });

  test("the intake form surfaces a backend failure when the agent gateway is down", async ({
    page,
    request,
  }) => {
    describeTest("A mission whose Clarifier run fails at the gateway shows the backend error in an alert and creates no mission.");
    await openApp(page);
    const options = page.locator("#mission-switcher option");
    const listed = (await (await request.get(`${API_URL}/api/v1/missions`)).json()) as unknown[];
    const before = listed.length + 1;
    await expect(options).toHaveCount(before);
    await page
      .getByLabel("Mission objective")
      .fill("Please plan the migration [e2e:gateway-fail]");
    await page.getByRole("button", { name: "Submit mission" }).click();
    const alert = page.getByRole("alert");
    await expect(alert).toBeVisible();
    await expect(alert).toContainText("ended with outcome 'failed'")
    await expect(alert).toContainText("scripted gateway outage");
    await expect(page.getByRole("heading", { name: "Start a mission" })).toBeVisible();
    await expect(options).toHaveCount(before);
    expect(((await (await request.get(`${API_URL}/api/v1/missions`)).json()) as unknown[]).length).toBe(
      listed.length,
    );
    await pause(page, 1000);
  });

  test("an unknown replay fixture is reported as an error and an empty one is rejected", async ({
    page,
  }) => {
    describeTest("Replay with a missing fixture id shows the backend 404 text; with a blank id the page asks for one.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Verification & Replay");
    await page.getByRole("button", { name: "Run Time-Machine Replay" }).click();
    await expect(page.getByRole("alert")).toHaveText("Enter a fixture id to replay.");
    await page.getByLabel("Fixture id").fill("no-such-fixture");
    await page.getByRole("button", { name: "Run Time-Machine Replay" }).click();
    await expect(page.getByRole("alert")).toContainText("fixture 'no-such-fixture' not found");
    await expect(page.getByTestId("replay-result")).toHaveCount(0);
    await pause(page, 1000);
  });

  test("unknown missions and missing resources return clean 404 responses", async ({ request }) => {
    describeTest("API: unknown mission, unknown replay fixture and a mission with no tasks all answer 404 with a detail.");
    const mission = await request.get(`${API_URL}/api/v1/missions/does-not-exist`);
    expect(mission.status()).toBe(404);
    expect(((await mission.json()) as { detail: string }).detail).toContain("does-not-exist");

    const replay = await request.post(`${API_URL}/api/v1/missions/${seedIds().demo}/replay`, {
      data: { fixture_id: "nope" },
    });
    expect(replay.status()).toBe(404);

    const tasks = await request.get(`${API_URL}/api/v1/missions/${seedIds().empty}/tasks`);
    expect(tasks.status()).toBe(404);
    expect(((await tasks.json()) as { detail: string }).detail).toBe("NO_TASKS");

    const hub = await request.get(`${API_URL}/api/v1/hub/does-not-exist/artifacts`, {
      params: { zone: "RESEARCH_LIBRARY", branch_prefix: "research" },
      headers: MASTER,
    });
    expect(hub.status()).toBe(404);
  });

  test("invalid input is rejected with validation errors instead of a server crash", async ({
    request,
  }) => {
    describeTest("API: a blank title, a missing identity header and an unknown role are refused with 422.");
    const blank = await request.post(`${API_URL}/api/v1/missions`, {
      data: { title: "", raw_request: "x", constraints: [] },
    });
    expect(blank.status()).toBe(422);
    const noHeaders = await request.get(`${API_URL}/api/v1/issues/${seedIds().demo}`);
    expect(noHeaders.status()).toBe(422);
    const badRole = await request.get(`${API_URL}/api/v1/issues/${seedIds().demo}`, {
      headers: { ...MASTER, "X-Agent-Role": "SUPERUSER" },
    });
    expect(badRole.status()).toBe(422);
  });

  test("the backend health endpoint reports ok", async ({ request }) => {
    describeTest("GET /api/v1/health answers status ok.");
    const response = await request.get(`${API_URL}/api/v1/health`);
    expect(response.status()).toBe(200);
    expect(((await response.json()) as { status: string }).status).toBe("ok");
  });
});
