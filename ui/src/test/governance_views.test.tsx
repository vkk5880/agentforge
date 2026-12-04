import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { HubEntry, IssueRecord, PermissionDecision } from "../api/client";
import { microUnits, percentOf, safeHref } from "../components/safe";
import { GuardianAndLogs } from "../pages/GuardianAndLogs";
import { IssueAndPermissionCenter } from "../pages/IssueAndPermissionCenter";
import { KnowledgeHub } from "../pages/KnowledgeHub";
import { QA_LEVELS, VerificationAndReplay } from "../pages/VerificationAndReplay";
import { event, mockClient } from "./helpers";

function entry(overrides: Partial<HubEntry>): HubEntry {
  return {
    id: "e1",
    path: "research/auth",
    title: "Auth research",
    body: "body",
    status: null,
    author: "agent-1",
    evidence_refs: [],
    ...overrides,
  };
}

describe("safe helpers", () => {
  it("keeps only http(s) links", () => {
    expect(safeHref("https://example.com/a")).toBe("https://example.com/a");
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("data:text/html,<b>x</b>")).toBeNull();
    expect(safeHref("not a url")).toBeNull();
  });

  it("computes budget ratios in integer micro-units", () => {
    expect(microUnits("0.021000")).toBe(21000n);
    expect(microUnits("5")).toBe(5000000n);
    expect(percentOf("2.5", "5.000000")).toBe(50);
    expect(percentOf("9", "5")).toBe(100);
    expect(percentOf("1", null)).toBe(0);
    expect(percentOf("1", "0")).toBe(0);
  });
});

describe("KnowledgeHub", () => {
  it("switches across all 7 zones and shows grants, request states and safe links", async () => {
    const getHubZones = vi.fn((_id: string, zone: string) => {
      if (zone === "ACCESS_CONTROL_DECISIONS") {
        return Promise.resolve([
          entry({ id: "d1", title: "ALTERNATIVE r1", grant_id: "GRANT-7", status: "ALTERNATIVE" }),
        ]);
      }
      if (zone === "CROSS_AGENT_REQUESTS") {
        return Promise.resolve([
          entry({ id: "r1", status: "OPEN", title: "open one" }),
          entry({ id: "r2", status: "CLAIMED", title: "claimed one" }),
        ]);
      }
      if (zone === "SUMMARY_NOTES") {
        return Promise.resolve([
          entry({
            id: "n1",
            body: "<script>alert(1)</script>",
            evidence_refs: ["javascript:alert(1)", "https://example.com/src"],
          }),
        ]);
      }
      return Promise.resolve([]);
    });
    render(<KnowledgeHub missionId="m1" client={mockClient({ getHubZones })} latestEvents={[]} />);
    expect(screen.getAllByRole("tab")).toHaveLength(7);
    await screen.findByText("No entries in this zone.");
    expect(getHubZones).toHaveBeenLastCalledWith("m1", "MISSION_CHARTER", undefined, expect.anything());

    fireEvent.click(screen.getByRole("tab", { name: /Summary Notes/ }));
    const note = await screen.findByTestId("entry-n1");
    expect(note).toHaveTextContent("<script>alert(1)</script>");
    expect(note.querySelector("script")).toBeNull();
    const links = note.querySelectorAll("a");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "https://example.com/src");
    expect(note).toHaveTextContent("javascript:alert(1)");

    fireEvent.click(screen.getByRole("tab", { name: /Cross-Agent/ }));
    await screen.findByTestId("entry-r1");
    expect(screen.getByTestId("status-r1")).toHaveTextContent("OPEN");
    expect(screen.getByTestId("status-r2")).toHaveTextContent("CLAIMED");

    fireEvent.click(screen.getByRole("tab", { name: /Access Control/ }));
    expect(await screen.findByText("GRANT GRANT-7")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Branch path filter"), { target: { value: "research/auth" } });
    await waitFor(() =>
      expect(getHubZones).toHaveBeenLastCalledWith(
        "m1",
        "ACCESS_CONTROL_DECISIONS",
        "research/auth",
        expect.anything(),
      ),
    );
  });

  it("reports an ACL denial from the backend", async () => {
    const getHubZones = vi.fn().mockRejectedValue(new Error("role X may not READ RESEARCH_LIBRARY"));
    render(<KnowledgeHub missionId="m1" client={mockClient({ getHubZones })} latestEvents={[]} />);
    expect(await screen.findByTestId("acl-badge")).toHaveTextContent("ACL: read denied");
  });
});

function issue(id: string, status: IssueRecord["status"], severity: IssueRecord["severity"]): IssueRecord {
  return {
    issue_id: id,
    mission_id: "m1",
    status,
    severity,
    issue_type: "MISSION_DRIFT",
    title: `Issue ${id}`,
    description: "d",
    evidence_refs: [],
    affected_task_id: null,
    recommended_action: "",
    stage_gate: null,
    opened_by_role: "MISSION_GUARDIAN",
    assigned_role: status === "ASSIGNED" ? "research-fixer" : null,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function decision(over: Partial<PermissionDecision>): PermissionDecision {
  return {
    decision_id: "d1",
    request_id: "req-1",
    outcome: "DENY",
    rationale: "Payments research is outside the Auth branch",
    alternative_summary_path: null,
    issued_grant_id: null,
    requires_human_approval: false,
    session_run_id: "run-1",
    approved_read_prefixes: [],
    approved_write_prefixes: [],
    created_at: null,
    ...over,
  };
}

describe("IssueAndPermissionCenter", () => {
  it("renders 10 lifecycle columns, gate blockers and permission cards", async () => {
    const listIssues = vi.fn().mockResolvedValue([
      issue("i1", "OPEN", "MANDATORY"),
      issue("i2", "ASSIGNED", "MANDATORY"),
      issue("i3", "RESOLVED", "MANDATORY"),
      issue("i4", "OPEN", "OPTIONAL"),
    ]);
    const listPermissionDecisions = vi.fn().mockResolvedValue([
      decision({}),
      decision({
        decision_id: "d2",
        request_id: "req-2",
        outcome: "ALTERNATIVE",
        rationale: "Use the verified summary",
        alternative_summary_path: "research/payments/summary",
      }),
      decision({ decision_id: "d3", request_id: "req-3", outcome: "APPROVE", rationale: "needed" }),
    ]);
    render(
      <IssueAndPermissionCenter
        missionId="m1"
        client={mockClient({ listIssues, listPermissionDecisions })}
        latestEvents={[]}
      />,
    );
    const banner = await screen.findByTestId("gate-banner");
    expect(banner).toHaveTextContent("blocked by 2 unresolved mandatory issues");
    expect(banner).toHaveTextContent("i1, i2");
    expect(screen.getAllByTestId(/^column-/)).toHaveLength(10);
    expect(within(screen.getByTestId("column-OPEN")).getByTestId("issue-i1")).toHaveAttribute(
      "data-blocking",
      "true",
    );
    expect(screen.getByTestId("issue-i3")).toHaveAttribute("data-blocking", "false");
    expect(screen.getByTestId("issue-i2")).toHaveTextContent("routed to research-fixer");

    const denied = screen.getByTestId("decision-d1");
    expect(denied).toHaveAttribute("data-outcome", "DENY");
    expect(denied).toHaveTextContent("Denial Reason: Payments research is outside the Auth branch");
    expect(screen.getByTestId("decision-d2")).toHaveTextContent(
      "Safe Verified Alternative Summary: research/payments/summary",
    );
    expect(screen.getByTestId("decision-d3")).toHaveAttribute("data-outcome", "APPROVE");

    fireEvent.click(screen.getByLabelText("Mandatory only"));
    expect(screen.queryByTestId("issue-i4")).toBeNull();
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "ASSIGNED" } });
    expect(screen.queryByTestId("issue-i1")).toBeNull();
    expect(screen.getByTestId("issue-i2")).toBeInTheDocument();
  });

  it("refetches live on issue_updated and permission_decided events", async () => {
    const listIssues = vi.fn().mockResolvedValue([]);
    const listPermissionDecisions = vi.fn().mockResolvedValue([]);
    const client = mockClient({ listIssues, listPermissionDecisions });
    const { rerender } = render(<IssueAndPermissionCenter missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByTestId("gate-banner")).toHaveTextContent("No mandatory issue");
    listIssues.mockResolvedValue([issue("i9", "OPEN", "MANDATORY")]);
    await act(async () => {
      rerender(
        <IssueAndPermissionCenter
          missionId="m1"
          client={client}
          latestEvents={[event("e1", "issue_updated"), event("e2", "permission_decided")]}
        />,
      );
    });
    expect(await screen.findByTestId("issue-i9")).toBeInTheDocument();
    expect(listPermissionDecisions.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});

const passport = {
  passport_id: "p1",
  mission_id: "m1",
  session_id: "sess-1",
  agent_role: "researcher",
  task_id: "t1",
  packet_sha256: "a".repeat(64),
  grant_ids: ["GRANT-1"],
  tools_invoked: ["hub.read"],
  evidence_refs: ["doc:1"],
  started_at: "2026-01-01T00:00:00Z",
  completed_at: "2026-01-01T00:01:00Z",
  status: "COMPLETED",
  policy_decisions: ["ALLOW research/auth"],
  token_usage: 1500,
  cost_usd: "0.010500",
  digest: "d".repeat(64),
};

const qa = {
  mission_id: "m1",
  arch_version: 1,
  level_reports: Object.fromEntries(
    QA_LEVELS.map((l) => [
      l.key,
      [{ level: l.key, subject_id: "s", reviewer_role: "qa", passed: true, findings: [], opened_issue_ids: [] }],
    ]),
  ),
  baseline_comparison: {
    integrity: { intact: true },
    candidate_total: 40,
    candidate_failures: [],
    reference_failures: [],
    pre_existing_failures: [],
    newly_introduced_failures: [],
    execution_error: "",
  },
  charter_accepted: true,
  opened_issue_ids: [],
};

describe("VerificationAndReplay", () => {
  it("shows the 5-level ladder, baseline lock, challenger, passport drawer and replay", async () => {
    const triggerReplay = vi.fn().mockResolvedValue({
      fixture_id: "demo",
      replayed_mission_id: "replay-demo",
      step_count: 4,
      trace_digest_match: true,
      external_calls_made: 0,
      total_cost_usd: "0.013500",
    });
    const client = mockClient({
      getQaSummary: vi.fn().mockResolvedValue(qa),
      listPassports: vi
        .fn()
        .mockResolvedValue([passport, { ...passport, passport_id: "p2", agent_role: "challenger", session_id: "sess-2" }]),
      triggerReplay,
    });
    render(<VerificationAndReplay missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByLabelText("Five-level QA hierarchy")).toBeInTheDocument();
    for (const level of QA_LEVELS) {
      expect(screen.getByTestId(`qa-${level.key}`)).toHaveAttribute("data-state", "PASSED");
      expect(screen.getByTestId(`qa-${level.key}`)).toHaveTextContent(level.label);
    }
    const baseline = screen.getByTestId("baseline-panel");
    expect(baseline).toHaveTextContent("Protected Production Baseline (/tests/baseline/)");
    expect(baseline).toHaveTextContent("LOCKED");
    expect(baseline).toHaveTextContent("40/40 passing");
    expect(baseline).toHaveTextContent("Task-level point tests: 1/1 passed");
    expect(screen.getByRole("region", { name: "Challenger verdicts" })).toHaveTextContent("COMPLETED");

    fireEvent.click(screen.getByRole("button", { name: /researcher · sess-1/ }));
    const drawer = screen.getByRole("dialog", { name: "Agent Passport details" });
    expect(drawer).toHaveTextContent("a".repeat(64));
    expect(drawer).toHaveTextContent("grant_ids: GRANT-1");
    expect(drawer).toHaveTextContent("policy_decisions: ALLOW research/auth");
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Run Time-Machine Replay" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a fixture id");
    fireEvent.change(screen.getByLabelText("Fixture id"), { target: { value: "demo" } });
    fireEvent.click(screen.getByRole("button", { name: "Run Time-Machine Replay" }));
    const result = await screen.findByTestId("replay-result");
    expect(triggerReplay).toHaveBeenCalledWith("m1", "demo");
    expect(result).toHaveTextContent("external_calls_made0");
    expect(result).toHaveTextContent("trace_digest_matchtrue");
  });

  it("handles a mission without QA reports", async () => {
    const { ApiError } = await import("../api/client");
    const client = mockClient({
      getQaSummary: vi.fn().mockRejectedValue(new ApiError(404, "NO_QA_REPORT")),
      listPassports: vi.fn().mockResolvedValue([]),
    });
    render(<VerificationAndReplay missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByText("No QA report recorded yet.")).toBeInTheDocument();
    expect(screen.getByTestId("qa-L1_POINT_AND_SECURITY")).toHaveAttribute("data-state", "NOT RUN");
  });

  it("surfaces replay failures", async () => {
    const client = mockClient({
      getQaSummary: vi.fn().mockResolvedValue(qa),
      listPassports: vi.fn().mockResolvedValue([]),
      triggerReplay: vi.fn().mockRejectedValue(new Error("fixture 'x' not found")),
    });
    render(<VerificationAndReplay missionId="m1" client={client} latestEvents={[]} />);
    await screen.findByLabelText("Five-level QA hierarchy");
    fireEvent.change(screen.getByLabelText("Fixture id"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Run Time-Machine Replay" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("fixture 'x' not found");
  });
});

const guardianStatus = {
  mission_id: "m1",
  authority: "MONITOR-ONLY (NO WRITE ACCESS)",
  alerts: [
    {
      alert_id: "alert-1",
      mission_id: "m1",
      finding_type: "MISSION_DRIFT",
      summary: "Artifact research/auth/p1 discusses payment instead of auth",
      evidence_refs: [],
      affected_task_id: null,
      detected_at: "2026-01-01T00:00:00Z",
    },
  ],
  guardian_issues: [{ ...issue("issue-77", "OPEN", "MANDATORY"), evidence_refs: ["guardian-alert:alert-1"] }],
  cost: {
    mission_id: "m1",
    entries: 2,
    total_prompt_tokens: 3000,
    total_completion_tokens: 300,
    total_cost_usd: "0.013500",
    budget_ceiling_usd: "5.000000",
    remaining_usd: "4.986500",
    over_budget: false,
  },
};

describe("GuardianAndLogs", () => {
  it("shows the monitor-only banner, linked issues, exact USD and live logs", async () => {
    const client = mockClient({
      getGuardianStatus: vi.fn().mockResolvedValue(guardianStatus),
      listAgentLogs: vi.fn().mockResolvedValue([
        {
          agent_id: "a1",
          task_id: "t1",
          role: "implementer",
          status: "DONE",
          completed_summary: "Built the catalog",
          output_paths: [],
          outstanding_items: [],
          next_step: "",
          created_at: null,
        },
      ]),
    });
    const { rerender } = render(<GuardianAndLogs missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByTestId("authority-banner")).toHaveTextContent("MONITOR-ONLY (NO WRITE ACCESS)");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    const alert = screen.getByTestId("alert-alert-1");
    expect(alert).toHaveTextContent("MISSION_DRIFT");
    expect(alert).toHaveTextContent("Opened issue issue-77");
    expect(screen.getByTestId("cost-total")).toHaveTextContent("0.013500 USD of 5.000000 USD");
    expect(screen.getByTestId("cost-total")).toHaveTextContent("4.986500 USD remaining");
    expect(screen.getByRole("progressbar", { name: "Budget used" })).toHaveAttribute("aria-valuenow", "0");
    expect(screen.getByText("[implementer] Built the catalog")).toBeInTheDocument();

    await act(async () => {
      rerender(
        <GuardianAndLogs
          missionId="m1"
          client={client}
          latestEvents={[
            event("e1", "agent_completed", { agent_role: "verifier", summary: "Verified <b>fix</b>" }),
            event("e1", "agent_completed", { agent_role: "verifier", summary: "Verified <b>fix</b>" }),
            event("e2", "guardian_alert", {
              alert_id: "alert-2",
              finding_type: "DUPLICATE_WORK",
              summary: "Two tasks own backend/pay",
              issue_id: "issue-78",
            }),
          ]}
        />,
      );
    });
    expect(await screen.findByText("[verifier] Verified <b>fix</b>")).toBeInTheDocument();
    expect(screen.getAllByText("[verifier] Verified <b>fix</b>")).toHaveLength(1);
    expect(await screen.findByTestId("alert-alert-2")).toHaveTextContent("Opened issue issue-78");
  });

  it("flags an exceeded budget without float math", async () => {
    const over = {
      ...guardianStatus,
      alerts: [],
      guardian_issues: [],
      cost: { ...guardianStatus.cost, total_cost_usd: "6.000000", over_budget: true, remaining_usd: "0.000000" },
    };
    render(
      <GuardianAndLogs
        missionId="m1"
        client={mockClient({
          getGuardianStatus: vi.fn().mockResolvedValue(over),
          listAgentLogs: vi.fn().mockResolvedValue([]),
        })}
        latestEvents={[]}
      />,
    );
    expect(await screen.findByText("Budget ceiling exceeded")).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "100");
    expect(screen.getByText(/No alerts/)).toBeInTheDocument();
  });
});
