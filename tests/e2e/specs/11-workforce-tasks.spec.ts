import { expect, test } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import { describeTest, gotoView, openApp, pause, selectMission } from "../support/helpers";

interface Node {
  agent_role: string;
  session_terminated: boolean;
  spawn_flags: Record<string, boolean>;
}

test.describe("agent workforce and task explorer", () => {
  test("the workforce tree lists every agent session as fresh, isolated and terminated", async ({
    page,
  }) => {
    describeTest("Every session card is a FRESH SESSION with include_memory=false, Context Isolated, and shows TERMINATED.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Agent Workforce");
    const sessions = page.locator('[data-testid^="session-"]');
    await expect(sessions.first()).toBeVisible();
    await expect.poll(() => sessions.count()).toBeGreaterThanOrEqual(17);
    await expect(sessions.first()).toContainText("FRESH SESSION (include_memory=false)");
    await expect(sessions.first()).toContainText("Context Isolated · keep=false");
    await expect(sessions.first()).toContainText(/TERMINATED at/);
    await expect(page.getByText("ISOLATION UNPROVEN")).toHaveCount(0);
    await expect(page.getByRole("heading", { name: /^Task clarifier-round-1$/ })).toBeVisible();
    await pause(page, 1000);
  });

  test("the session filter separates running from terminated sessions", async ({ page }) => {
    describeTest("With all sessions terminated the running filter is empty and the terminated filter lists them.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Agent Workforce");
    const sessions = page.locator('[data-testid^="session-"]');
    await expect(sessions.first()).toBeVisible();
    const filter = page.getByRole("group", { name: "Session filter" });
    await filter.getByRole("button", { name: "running" }).click();
    await expect(filter.getByRole("button", { name: "running" })).toHaveAttribute("aria-pressed", "true");
    await expect(sessions).toHaveCount(0);
    await filter.getByRole("button", { name: "terminated" }).click();
    await expect(sessions.first()).toBeVisible();
    await filter.getByRole("button", { name: "all" }).click();
    await expect(sessions.first()).toBeVisible();
    await pause(page, 800);
  });

  test("workforce API data matches the isolation guarantees", async ({ request }) => {
    describeTest("GET /workforce returns only sessions with all four inheritance flags false and terminated true.");
    const response = await request.get(`${API_URL}/api/v1/missions/${seedIds().demo}/workforce`);
    expect(response.status()).toBe(200);
    const nodes = (await response.json()) as Node[];
    expect(nodes.length).toBeGreaterThanOrEqual(17);
    for (const node of nodes) {
      expect(node.session_terminated).toBe(true);
      expect(node.spawn_flags).toEqual({
        include_memory: false,
        include_lessons: false,
        include_project: false,
        keep: false,
      });
    }
    expect(new Set(nodes.map((n) => n.agent_role)).size).toBeGreaterThan(5);
  });

  test("the task explorer shows the verified DAG, the C_max meter and the worktree lease", async ({
    page,
  }) => {
    describeTest("Architecture v1, Split Verifier verdict, C_max 1 / 4 from min(C_API, C_budget, C_runtime, C_project), task card and worktree.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await gotoView(page, "Task Explorer");
    await expect(page.getByTestId("split-verifier")).toHaveText("Split Verifier: DAG verified");
    await expect(page.getByText("Architecture v1")).toBeVisible();
    await expect(page.getByTestId("cmax-meter")).toHaveText("1 / 4");
    const group = page.getByRole("region", { name: "Group g1" });
    await expect(group).toBeVisible();
    const task = page.getByTestId("task-t-catalog");
    await expect(task).toContainText("Implement t-catalog");
    await expect(task).toContainText("No prerequisites");
    await expect(task).toContainText("critical path");
    await expect(task).toContainText(/Worktree .*t-catalog · branch wt\/.*\/t-catalog · ACTIVE/);
    await pause(page, 1200);
  });

  test("the tasks API validates the DAG metrics and the execution view reports the schedule", async ({
    request,
  }) => {
    describeTest("GET /tasks returns the critical path; GET /execution returns c_max 4 and one wave with the catalog task.");
    const { demo } = seedIds();
    const tasks = (await (await request.get(`${API_URL}/api/v1/missions/${demo}/tasks`)).json()) as {
      arch_version: number;
      dag_metrics: { critical_path_task_ids: string[] };
      tasks: { task_id: string }[];
    };
    expect(tasks.arch_version).toBe(1);
    expect(tasks.dag_metrics.critical_path_task_ids).toEqual(["t-catalog"]);
    expect(tasks.tasks.map((t) => t.task_id)).toEqual(["t-catalog"]);
    const execution = (await (
      await request.get(`${API_URL}/api/v1/missions/${demo}/execution`)
    ).json()) as { c_max: number; waves: { task_ids: string[] }[] };
    expect(execution.c_max).toBe(4);
    expect(execution.waves.map((w) => w.task_ids)).toEqual([["t-catalog"]]);
  });
});
