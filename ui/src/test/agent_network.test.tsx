import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type GraphEdge, type GraphNode, type MissionGraph, type RoleSettings } from "../api/client";
import { TaskGraphView, taskFlow } from "../components/TaskGraphView";
import { AgentNetwork, FIT_VIEW_OPTIONS, MIN_ZOOM, toFlow } from "../pages/AgentNetwork";
import { event, mockClient } from "./helpers";

function node(overrides: Partial<GraphNode> & Pick<GraphNode, "id" | "kind">): GraphNode {
  return {
    label: overrides.id,
    role: null,
    status: null,
    cost_usd: null,
    task_id: null,
    summary: null,
    updated_at: null,
    ...overrides,
  };
}

const pendingEdge: GraphEdge = {
  id: "perm:d1",
  kind: "permission_request",
  source: "run:r1",
  target: "knowledge_hub",
  request_id: "req1",
  decision_id: "d1",
  zone: "RESEARCH_LIBRARY",
  path: "research/a",
  action: "READ",
  decision: "DENY",
  rationale: "outside scope",
  requires_human_approval: true,
  pending_review: true,
  resolved_decision: null,
  resolved_by: null,
  created_at: "2026-01-01T00:00:00Z",
};

function graph(): MissionGraph {
  return {
    mission_id: "m1",
    version: 1,
    generated_at: "2026-01-01T00:00:00Z",
    nodes: [
      node({ id: "mission:m1", kind: "mission", label: "Shop" }),
      node({ id: "knowledge_hub", kind: "knowledge_hub", label: "Knowledge Hub" }),
      node({ id: "issue_hub", kind: "issue_hub", label: "Issue Hub" }),
      node({ id: "run:r1", kind: "run", label: "implementation-worker", role: "implementation-worker", status: "running" }),
      node({ id: "run:g1", kind: "run", label: "MISSION_GUARDIAN", role: "MISSION_GUARDIAN", status: "done" }),
    ],
    edges: [
      { id: "sp:r1", kind: "spawned_by", source: "run:r1", target: "mission:m1", inferred: true },
      {
        id: "hub:r1",
        kind: "hub_read",
        source: "run:r1",
        target: "knowledge_hub",
        zone: "RESEARCH_LIBRARY",
        path: "research/a",
        allowed: true,
        count: 2,
        last_at: null,
      },
      pendingEdge,
    ],
  };
}

function settings(overrides: Partial<RoleSettings> = {}): RoleSettings {
  return {
    role: "implementation-worker",
    budget_ceiling_usd: "5.000000",
    timeout_seconds: 600,
    max_retries: 3,
    max_challenge_rounds: 2,
    max_retries_editable: true,
    max_challenge_rounds_editable: true,
    model: null,
    version: 4,
    source: "override",
    updated_by: "human-owner",
    updated_at: null,
    reason: "init",
    ...overrides,
  };
}

function setup(overrides: Record<string, unknown> = {}, events = [] as ReturnType<typeof event>[]) {
  const client = mockClient({
    getMissionGraph: vi.fn().mockResolvedValue(graph()),
    getRoleSettings: vi.fn().mockResolvedValue(settings()),
    getRoleHistory: vi.fn().mockResolvedValue([]),
    listModels: vi.fn().mockResolvedValue([{ name: "auto", description: "" }, { name: "m-2", description: "" }]),
    listAclGrants: vi.fn().mockResolvedValue([]),
    ...overrides,
  } as never);
  const view = render(<AgentNetwork missionId="m1" client={client} latestEvents={events} />);
  return { client, view };
}

describe("AgentNetwork", () => {
  it("renders nodes and edges from the backend payload", async () => {
    const { view } = setup();
    expect(await screen.findByTestId("agent-network")).toBeInTheDocument();
    expect(await screen.findByTestId("node-implementation-worker")).toHaveAttribute("data-status", "running");
    expect(screen.getByTestId("node-knowledge_hub")).toBeInTheDocument();
    expect(screen.getByTestId("node-issue_hub")).toBeInTheDocument();
    expect(screen.getByTestId("node-MISSION_GUARDIAN")).toBeInTheDocument();
    expect(view.container.querySelectorAll(".react-flow__node").length).toBe(5);
    const flow = toFlow(graph(), new Set());
    expect(flow.edges.map((e) => e.label)).toEqual([undefined, "read RESEARCH_LIBRARY x2", "permission: pending (DENY)"]);
    expect(flow.edges[2]?.animated).toBe(true);
    expect(screen.getByRole("list", { name: "Legend" })).toBeInTheDocument();
    expect(screen.getByTestId("pending-d1")).toBeInTheDocument();
  });

  it("keeps the legend outside the canvas and fits every node inside it", async () => {
    setup();
    const canvas = await screen.findByTestId("network-canvas");
    expect(canvas).not.toContainElement(screen.getByRole("list", { name: "Legend" }));
    expect(canvas).toHaveClass("overflow-hidden");
    expect(FIT_VIEW_OPTIONS.padding).toBeGreaterThanOrEqual(0.1);
    expect(FIT_VIEW_OPTIONS.minZoom).toBe(MIN_ZOOM);
    expect(MIN_ZOOM).toBeLessThan(0.5);
  });

  it("draws inferred spawn edges dashed and lists them in the legend", async () => {
    setup();
    const flow = toFlow(graph(), new Set());
    expect(flow.edges[0]?.style?.strokeDasharray).toBe("5 4");
    const recorded = graph();
    recorded.edges = [{ id: "sp:r1", kind: "spawned_by", source: "run:r1", target: "mission:m1", inferred: false }];
    expect(toFlow(recorded, new Set()).edges[0]?.style?.strokeDasharray).toBeUndefined();
    expect(await screen.findByText("spawned by (inferred, dashed)")).toBeInTheDocument();
  });

  it("shows limits no loop reads as read-only with an explanation", async () => {
    setup({
      getRoleSettings: vi
        .fn()
        .mockResolvedValue(settings({ max_retries_editable: false, max_challenge_rounds_editable: false })),
    });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    const panel = await screen.findByTestId("settings-panel");
    await waitFor(() => expect(within(panel).getByLabelText("Max retries")).toHaveValue(3));
    expect(within(panel).getByLabelText("Max retries")).toHaveAttribute("readonly");
    expect(within(panel).getByLabelText("Max challenge rounds")).toHaveAttribute("readonly");
    expect(within(panel).getByTestId("limits-read-only")).toHaveTextContent(
      "Max retries and Max challenge rounds are read-only",
    );
    expect(within(panel).getByTestId("limits-read-only")).toHaveTextContent("only when a loop is built with a settings reader");
  });

  it("shows an error state and an empty state", async () => {
    const failing = mockClient({ getMissionGraph: vi.fn().mockRejectedValue(new Error("boom")) });
    render(<AgentNetwork missionId="m1" client={failing} latestEvents={[]} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    const empty = mockClient({
      getMissionGraph: vi.fn().mockResolvedValue({ ...graph(), nodes: [graph().nodes[0]], edges: [] }),
    });
    render(<AgentNetwork missionId="m1" client={empty} latestEvents={[]} />);
    expect(await screen.findByTestId("network-empty")).toBeInTheDocument();
  });

  it("opens the settings panel on node click and saves with expected_version", async () => {
    const updateRoleSettings = vi.fn().mockResolvedValue(settings({ version: 5 }));
    setup({ updateRoleSettings });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    const panel = await screen.findByTestId("settings-panel");
    await waitFor(() => expect(within(panel).getByLabelText("Timeout (seconds)")).toHaveValue(600));
    fireEvent.change(within(panel).getByLabelText("Timeout (seconds)"), { target: { value: "900" } });
    fireEvent.change(within(panel).getByLabelText("Reason for change"), { target: { value: "slow tasks" } });
    fireEvent.click(within(panel).getByTestId("save-settings"));
    await waitFor(() =>
      expect(updateRoleSettings).toHaveBeenCalledWith("implementation-worker", {
        expected_version: 4,
        budget_ceiling_usd: "5.000000",
        timeout_seconds: 900,
        max_retries: 3,
        max_challenge_rounds: 2,
        model: null,
        reason: "slow tasks",
      }),
    );
    expect(await within(panel).findByText("Saved version 5.")).toBeInTheDocument();
  });

  it("shows a version conflict and backend errors verbatim", async () => {
    const updateRoleSettings = vi
      .fn()
      .mockRejectedValue(new ApiError(409, "version mismatch", "SETTINGS_VERSION_CONFLICT"));
    setup({ updateRoleSettings });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    const panel = await screen.findByTestId("settings-panel");
    await waitFor(() => expect(within(panel).getByLabelText("Reason for change")).toBeInTheDocument());
    fireEvent.change(within(panel).getByLabelText("Reason for change"), { target: { value: "x" } });
    fireEvent.click(within(panel).getByTestId("save-settings"));
    expect(await within(panel).findByTestId("settings-conflict")).toBeInTheDocument();
    expect(within(panel).getByTestId("panel-error")).toHaveTextContent(
      "409 SETTINGS_VERSION_CONFLICT: version mismatch",
    );
  });

  it("reports an unavailable model list", async () => {
    setup({ listModels: vi.fn().mockRejectedValue(new ApiError(503, "gateway down", "GATEWAY_UNAVAILABLE")) });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    expect(await screen.findByTestId("models-unavailable")).toHaveTextContent("gateway down");
  });

  it("disables grant changes for the Guardian", async () => {
    setup({
      getRoleSettings: vi.fn().mockResolvedValue(settings({ role: "MISSION_GUARDIAN" })),
      listAclGrants: vi.fn().mockResolvedValue([]),
    });
    fireEvent.click(await screen.findByTestId("node-MISSION_GUARDIAN"));
    expect(await screen.findByTestId("guardian-readonly")).toBeInTheDocument();
    expect(await screen.findByTestId("add-grant")).toBeDisabled();
    expect(screen.getByLabelText("Path")).toBeDisabled();
  });

  it("creates and revokes grants for a base role", async () => {
    const grant = {
      id: "g1", role: "IMPLEMENTATION_WORKER", zone: "SUMMARY_NOTES", path: "summaries/x", mode: "read" as const,
      reason: "r", granted_by: "human-owner", created_at: "", revoked: false, revoked_by: null, revoked_at: null,
    };
    const createAclGrant = vi.fn().mockResolvedValue(grant);
    const revokeAclGrant = vi.fn().mockResolvedValue({ ...grant, revoked: true });
    setup({ listAclGrants: vi.fn().mockResolvedValue([grant]), createAclGrant, revokeAclGrant });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    fireEvent.click(await screen.findByTestId("revoke-grant-g1"));
    await waitFor(() => expect(revokeAclGrant).toHaveBeenCalledWith("g1"));
    fireEvent.change(screen.getByLabelText("Path"), { target: { value: "research/new" } });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "need it" } });
    fireEvent.click(screen.getByTestId("add-grant"));
    await waitFor(() =>
      expect(createAclGrant).toHaveBeenCalledWith({
        role: "IMPLEMENTATION_WORKER", zone: "RESEARCH_LIBRARY", path: "research/new", mode: "read", reason: "need it",
      }),
    );
  });

  it("removes a revoked grant from the list once the grants are reloaded", async () => {
    const grant = {
      id: "g1", role: "IMPLEMENTATION_WORKER", zone: "RESEARCH_LIBRARY", path: "Research/E2E/Panel", mode: "read" as const,
      reason: "r", granted_by: "human-owner", created_at: "", revoked: false, revoked_by: null, revoked_at: null,
    };
    const other = { ...grant, id: "g2", path: "Research/E2E/PanelRevoke" };
    const listAclGrants = vi.fn().mockResolvedValueOnce([grant, other]).mockResolvedValue([other]);
    const revokeAclGrant = vi.fn().mockResolvedValue({ ...grant, revoked: true });
    setup({ listAclGrants, revokeAclGrant });
    fireEvent.click(await screen.findByTestId("node-implementation-worker"));
    const list = await screen.findByTestId("grant-list");
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    fireEvent.click(screen.getByTestId("revoke-grant-g1"));
    await waitFor(() => expect(within(screen.getByTestId("grant-list")).getAllByRole("listitem")).toHaveLength(1));
    expect(screen.queryByTestId("revoke-grant-g1")).not.toBeInTheDocument();
    expect(screen.getByTestId("revoke-grant-g2")).toBeInTheDocument();
  });

  it("merges graph events from the stream and animates the touched node", async () => {
    const { client, view } = setup();
    await screen.findByTestId("node-implementation-worker");
    const events = [
      event("e1", "graph.node_updated", { id: "run:r1", kind: "run", role: "implementation-worker", status: "done" }),
      event("e2", "graph.node_updated", { id: "run:r2", kind: "run", role: "verifier", status: "running" }),
    ];
    view.rerender(<AgentNetwork missionId="m1" client={client} latestEvents={events} />);
    await waitFor(() =>
      expect(screen.getByTestId("node-implementation-worker")).toHaveAttribute("data-status", "done"),
    );
    expect(screen.getByTestId("node-verifier")).toHaveAttribute("data-pulse", "true");
  });

  it("approves a pending permission request through the resolve endpoint", async () => {
    const resolvePermission = vi.fn().mockResolvedValue({ outcome: "APPROVE", resolved_by: "human-owner" });
    setup({ resolvePermission });
    fireEvent.click(await screen.findByTestId("pending-d1"));
    const panel = await screen.findByTestId("settings-panel");
    expect(within(panel).getByTestId("approve-permission")).toBeDisabled();
    fireEvent.change(within(panel).getByLabelText("Rationale"), { target: { value: "needed" } });
    fireEvent.click(within(panel).getByTestId("approve-permission"));
    await waitFor(() =>
      expect(resolvePermission).toHaveBeenCalledWith("m1", "d1", { outcome: "APPROVE", rationale: "needed" }),
    );
  });

  it("denies and shows a backend refusal verbatim", async () => {
    const resolvePermission = vi
      .fn()
      .mockRejectedValue(new ApiError(403, "policy ceiling", "SENSITIVE_POLICY_VIOLATION"));
    setup({ resolvePermission });
    fireEvent.click(await screen.findByTestId("pending-d1"));
    const panel = await screen.findByTestId("settings-panel");
    fireEvent.change(within(panel).getByLabelText("Rationale"), { target: { value: "no" } });
    fireEvent.click(within(panel).getByTestId("deny-permission"));
    expect(await within(panel).findByTestId("panel-error")).toHaveTextContent(
      "403 SENSITIVE_POLICY_VIOLATION: policy ceiling",
    );
    expect(resolvePermission).toHaveBeenCalledWith("m1", "d1", { outcome: "DENY", rationale: "no" });
  });
});

describe("TaskGraphView", () => {
  it("renders the dependency graph with wave labels", async () => {
    const getTaskGraph = vi.fn().mockResolvedValue({
      mission_id: "m1",
      arch_version: 1,
      nodes: [
        { task_id: "T1", title: "Models", group_id: "g", module: "m", status: "done", wave: 0 },
        { task_id: "T2", title: "API", group_id: "g", module: "m", status: "running", wave: 1 },
      ],
      edges: [{ source: "T1", target: "T2" }],
      waves: [["T1"], ["T2"]],
    });
    const { container } = render(
      <TaskGraphView missionId="m1" client={mockClient({ getTaskGraph })} latestEvents={[]} />,
    );
    expect(await screen.findByTestId("task-graph")).toBeInTheDocument();
    expect(screen.getByTestId("wave-2")).toHaveTextContent("Wave 2: T2");
    expect(container.querySelectorAll(".react-flow__node").length).toBe(2);
    const flow = taskFlow({
      mission_id: "m1", arch_version: 1, waves: [["T1"], ["T2"]],
      nodes: [
        { task_id: "T1", title: "Models", group_id: "g", module: "m", status: "done", wave: 0 },
        { task_id: "T2", title: "API", group_id: "g", module: "m", status: "running", wave: 1 },
      ],
      edges: [{ source: "T1", target: "T2" }],
    });
    expect(flow.edges).toHaveLength(1);
    expect(flow.nodes[1]?.data.label).toBe("W2 · T2: API");
  });

  it("renders nothing when no task graph exists", async () => {
    const getTaskGraph = vi.fn().mockRejectedValue(new ApiError(404, "NO_TASKS"));
    render(<TaskGraphView missionId="m1" client={mockClient({ getTaskGraph })} latestEvents={[]} />);
    await waitFor(() => expect(getTaskGraph).toHaveBeenCalled());
    expect(screen.queryByTestId("task-graph")).toBeNull();
  });
});
