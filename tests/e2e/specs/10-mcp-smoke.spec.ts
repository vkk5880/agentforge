import { expect, test } from "@playwright/test";

import { seedIds } from "../support/env";
import { describeTest } from "../support/helpers";
import { McpClient, toolJson } from "../support/mcp_client";

interface MissionSummary {
  mission_id: string;
  title: string;
  stage: string;
  charter_status: string;
}

interface IssueSummary {
  issue_id: string;
  status: string;
  severity: string;
  issue_type: string;
}

interface Trace {
  mission_id: string;
  stage: string;
  passports: { passport_id: string; agent_role: string }[];
  issues_summary: { total: number; open: number; by_status: Record<string, number> };
  cost_summary: { entries: number; total_cost_usd: string };
}

test.describe("mcp server over stdio", () => {
  let client: McpClient;

  test.beforeEach(() => {
    client = new McpClient();
  });

  test.afterEach(() => {
    client.close();
  });

  test("initialize handshake and the four advertised tools", async () => {
    describeTest("Spawn python -m mcp_server.server, run the MCP initialize handshake and list its four tools.");
    const init = await client.initialize();
    expect(init.serverInfo.name).toBe("agentforge-mission-intelligence");
    const tools = await client.listTools();
    expect(tools.map((t) => t.name).sort()).toEqual([
      "get_mission_trace",
      "list_missions",
      "list_open_issues",
      "start_mission",
    ]);
    for (const tool of tools) {
      expect(tool.description, `${tool.name} has a description`).toBeTruthy();
    }
  });

  test("list_missions returns the seeded missions and honours the stage filter and limit", async () => {
    describeTest("list_missions lists the governed demo mission, filters by stage EXECUTION and rejects an out-of-range limit.");
    await client.initialize();
    const ids = seedIds();
    const all = toolJson(await client.callTool("list_missions", { limit: 100 })) as MissionSummary[];
    const demo = all.find((m) => m.mission_id === ids.demo);
    expect(demo?.stage).toBe("EXECUTION");
    expect(demo?.charter_status).toBe("APPROVED");
    expect(all.map((m) => m.mission_id)).toEqual(expect.arrayContaining([ids.gate, ids.live, ids.empty]));

    const executing = toolJson(
      await client.callTool("list_missions", { status_filter: "EXECUTION" }),
    ) as MissionSummary[];
    expect(executing.every((m) => m.stage === "EXECUTION")).toBe(true);
    expect(executing.map((m) => m.mission_id)).toContain(ids.demo);

    const limited = toolJson(await client.callTool("list_missions", { limit: 1 })) as MissionSummary[];
    expect(limited).toHaveLength(1);

    const bad = await client.callTool("list_missions", { limit: 0 }).catch((error: unknown) => error);
    const rejected = bad instanceof Error || (bad as { isError?: boolean }).isError === true;
    expect(rejected).toBe(true);
  });

  test("get_mission_trace returns passports, issue counts and cost for the demo mission", async () => {
    describeTest("The read-only trace includes 17 passports, the open drift issue and the priced cost summary.");
    await client.initialize();
    const trace = toolJson(
      await client.callTool("get_mission_trace", { mission_id: seedIds().demo }),
    ) as Trace;
    expect(trace.stage).toBe("EXECUTION");
    expect(trace.passports.length).toBeGreaterThanOrEqual(17);
    expect(trace.issues_summary.open).toBeGreaterThanOrEqual(1);
    expect(trace.issues_summary.by_status.OPEN).toBeGreaterThanOrEqual(1);
    expect(trace.cost_summary.entries).toBe(trace.passports.length);
    expect(Number(trace.cost_summary.total_cost_usd)).toBeGreaterThan(0);
  });

  test("get_mission_trace reports an unknown mission as a tool error", async () => {
    describeTest("Asking for a mission that does not exist yields an MCP tool error naming the mission.");
    await client.initialize();
    const result = await client.callTool("get_mission_trace", { mission_id: "does-not-exist" });
    expect(result.isError).toBe(true);
    expect(result.content.map((c) => c.text ?? "").join(" ")).toContain("does-not-exist");
  });

  test("list_open_issues exposes the mandatory drift issue and nothing for an empty mission", async () => {
    describeTest("list_open_issues returns the Guardian's MISSION_DRIFT issue for the demo mission and an empty list for the empty one.");
    await client.initialize();
    const ids = seedIds();
    const open = toolJson(
      await client.callTool("list_open_issues", { mission_id: ids.demo, mandatory_only: true }),
    ) as IssueSummary[];
    expect(open.length).toBeGreaterThanOrEqual(1);
    expect(open.some((i) => i.issue_type === "MISSION_DRIFT" && i.severity === "MANDATORY")).toBe(true);
    const none = toolJson(
      await client.callTool("list_open_issues", { mission_id: ids.empty }),
    ) as IssueSummary[];
    expect(none).toEqual([]);
  });

  test("start_mission runs a fresh Clarifier through the scripted gateway and returns a clarifying mission", async () => {
    describeTest("start_mission creates a mission through the real controller; the Clarifier asks a question so the stage is CLARIFYING.");
    await client.initialize();
    const started = toolJson(
      await client.callTool("start_mission", {
        objective: "MCP smoke: plan a checkout with refunds",
        constraints: ["Use Python"],
      }),
    ) as { mission_id: string; stage: string; charter_status: string };
    expect(started.stage).toBe("CLARIFYING");
    expect(started.charter_status).toBe("NONE");
    const listed = toolJson(await client.callTool("list_missions", { limit: 100 })) as MissionSummary[];
    expect(listed.map((m) => m.mission_id)).toContain(started.mission_id);

    const empty = await client.callTool("start_mission", { objective: "   " }).catch((error: unknown) => error);
    const rejected = empty instanceof Error || (empty as { isError?: boolean }).isError === true;
    expect(rejected).toBe(true);
  });
});
