import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import { MissionControl } from "../pages/MissionControl";
import { TaskExplorer } from "../pages/TaskExplorer";
import { WorkforceTree } from "../pages/WorkforceTree";
import { event, mission, mockClient } from "./helpers";

describe("MissionControl", () => {
  it("validates intake, creates a mission and reports it", async () => {
    const createMission = vi.fn().mockResolvedValue(mission({ mission_id: "m9" }));
    const onCreated = vi.fn();
    render(
      <MissionControl
        missionId={null}
        client={mockClient({ createMission })}
        latestEvents={[]}
        onMissionCreated={onCreated}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Submit mission" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Describe the mission");
    expect(createMission).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Mission objective"), {
      target: { value: "  Build a shop  \nwith carts" },
    });
    fireEvent.change(screen.getByLabelText("Constraints (one per line)"), {
      target: { value: "Use Python\n\n EU only " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Submit mission" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("m9"));
    expect(createMission).toHaveBeenCalledWith({
      title: "Build a shop",
      raw_request: "Build a shop  \nwith carts",
      constraints: ["Use Python", "EU only"],
    });
  });

  it("shows clarifier questions, submits answers and renders the charter", async () => {
    const getMission = vi
      .fn()
      .mockResolvedValueOnce(
        mission({
          pending_questions: [{ question_id: "q1", question: "Which stack?", rationale: "needed" }],
        }),
      )
      .mockResolvedValue(
        mission({
          stage: "AWAITING_CHARTER_APPROVAL",
          charter: {
            mission_id: "m1",
            version: 2,
            title: "Shop",
            raw_request: "Build",
            objective: "Deliver <b>a shop</b>",
            requirements: ["Catalog"],
            constraints: [],
            acceptance_criteria: ["Checkout works"],
            stage: "AWAITING_CHARTER_APPROVAL",
            approved_at: null,
            approved_by: null,
          },
        }),
      );
    const submitClarification = vi.fn().mockResolvedValue(mission());
    const approveCharter = vi.fn().mockResolvedValue(mission());
    render(
      <MissionControl
        missionId="m1"
        client={mockClient({ getMission, submitClarification, approveCharter })}
        latestEvents={[]}
      />,
    );
    expect(await screen.findByText("Which stack?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Submit answers" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Answer every clarification question");
    fireEvent.change(screen.getByLabelText("Which stack?"), { target: { value: "Python" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit answers" }));
    await waitFor(() =>
      expect(submitClarification).toHaveBeenCalledWith("m1", [
        { question_id: "q1", answer: "Python" },
      ]),
    );
    const charter = await screen.findByRole("article", { name: "Mission Charter" });
    expect(within(charter).getByTestId("charter-version")).toHaveTextContent("v2");
    expect(charter).toHaveTextContent("Deliver <b>a shop</b>");
    expect(charter.querySelector("b")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Approve charter" }));
    await waitFor(() =>
      expect(approveCharter).toHaveBeenCalledWith("m1", "mission-control-user", 2),
    );
  });

  it("moves the pipeline when a stage_changed event arrives", async () => {
    const client = mockClient({ getMission: vi.fn().mockResolvedValue(mission({ stage: "CLARIFYING" })) });
    const { rerender } = render(<MissionControl missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByTestId("mission-stage")).toHaveTextContent("CLARIFYING");
    expect(screen.getByTestId("stage-CLARIFYING")).toHaveAttribute("data-state", "current");
    await act(async () => {
      rerender(
        <MissionControl
          missionId="m1"
          client={client}
          latestEvents={[
            event("e1", "stage_changed", { stage: "EXECUTION" }),
            event("e2", "stage_changed", { stage: "BROAD_RESEARCH" }, "other"),
          ]}
        />,
      );
    });
    expect(screen.getByTestId("mission-stage")).toHaveTextContent("EXECUTION");
    expect(screen.getByTestId("stage-EXECUTION")).toHaveAttribute("data-state", "current");
    expect(screen.getByTestId("stage-PLANNING")).toHaveAttribute("data-state", "done");
    expect(screen.getByTestId("stage-COMPLETED")).toHaveAttribute("data-state", "pending");
  });

  it("surfaces load errors", async () => {
    const client = mockClient({ getMission: vi.fn().mockRejectedValue(new ApiError(404, "not found")) });
    render(<MissionControl missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("not found");
  });
});

const stored = [
  {
    run_id: "r1",
    session_id: "sess-1",
    agent_role: "researcher",
    task_id: "t1",
    status: "COMPLETED",
    summary: "done",
    spawn_flags: { include_memory: false, include_lessons: false, include_project: false, keep: false },
    session_terminated: true,
    created_at: "2026-01-01T00:00:00Z",
  },
];

describe("WorkforceTree", () => {
  it("renders isolated, terminated sessions grouped by task", async () => {
    const client = mockClient({ getWorkforceTree: vi.fn().mockResolvedValue(stored) });
    render(<WorkforceTree missionId="m1" client={client} latestEvents={[]} />);
    const node = await screen.findByTestId("session-sess-1");
    expect(node).toHaveAttribute("data-state", "TERMINATED");
    expect(node).toHaveTextContent("FRESH SESSION (include_memory=false)");
    expect(node).toHaveTextContent("Context Isolated · keep=false");
    expect(node).toHaveTextContent("TERMINATED at 2026-01-01T00:00:00Z");
    expect(screen.getByText("Task t1")).toBeInTheDocument();
  });

  it("moves RUNNING to TERMINATED on agent_completed and de-duplicates event frames", async () => {
    const client = mockClient({ getWorkforceTree: vi.fn().mockResolvedValue([]) });
    const started = event("e1", "agent_started", {
      session_id: "sess-9",
      agent_role: "verifier",
      task_id: "t2",
    });
    const { rerender } = render(<WorkforceTree missionId="m1" client={client} latestEvents={[]} />);
    await screen.findByText(/No agent sessions/);
    rerender(<WorkforceTree missionId="m1" client={client} latestEvents={[started, started]} />);
    expect(screen.getAllByTestId("session-sess-9")).toHaveLength(1);
    expect(screen.getByTestId("session-sess-9")).toHaveAttribute("data-state", "RUNNING");
    const completed = event("e2", "agent_completed", { session_id: "sess-9" });
    rerender(
      <WorkforceTree
        missionId="m1"
        client={client}
        latestEvents={[started, started, completed, completed]}
      />,
    );
    expect(screen.getAllByTestId("session-sess-9")).toHaveLength(1);
    expect(screen.getByTestId("session-sess-9")).toHaveAttribute("data-state", "TERMINATED");
    expect(screen.getByTestId("session-sess-9")).toHaveTextContent("verifier");
    fireEvent.click(screen.getByRole("button", { name: "running" }));
    expect(screen.queryByTestId("session-sess-9")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "terminated" }));
    expect(screen.getByTestId("session-sess-9")).toBeInTheDocument();
  });
});

const dag = {
  mission_id: "m1",
  arch_version: 2,
  dag_metrics: {
    topological_order: ["t1", "t2"],
    parallel_tiers: [["t1"], ["t2"]],
    critical_path_task_ids: ["t1", "t2"],
    critical_path_minutes: 40,
    file_conflict_pairs: [],
  },
  tasks: [
    {
      task_id: "t1",
      group_id: "catalog",
      module: "catalog",
      title: "Build catalog",
      owned_paths: ["backend/catalog"],
      read_scopes: [],
      depends_on: [],
      estimated_minutes: 20,
      acceptance_criteria: ["works"],
      arch_version: 2,
      status: "COMPLETED",
    },
    {
      task_id: "t2",
      group_id: "payments",
      module: "payments",
      title: "Build payments",
      owned_paths: ["backend/payments"],
      read_scopes: [],
      depends_on: ["t1"],
      estimated_minutes: 20,
      acceptance_criteria: ["works"],
      arch_version: 2,
      status: "PENDING",
    },
  ],
};

describe("TaskExplorer", () => {
  it("renders groups, dependencies, split verification, C_max and worktrees", async () => {
    const client = mockClient({
      getTaskDag: vi.fn().mockResolvedValue(dag),
      getExecution: vi.fn().mockResolvedValue({
        mission_id: "m1",
        schedule_id: "s1",
        c_max: 3,
        active_workers: 1,
        waves: [],
        worktrees: [
          {
            lease_id: "l1",
            task_id: "t2",
            worktree_path: "/data/worktrees/t2",
            branch_name: "task/t2",
            status: "ACTIVE",
          },
        ],
      }),
    });
    render(<TaskExplorer missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByTestId("task-t2")).toHaveTextContent("Depends on: t1");
    expect(screen.getByTestId("task-t1")).toHaveTextContent("No prerequisites");
    expect(screen.getByRole("region", { name: "Group catalog" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Group payments" })).toBeInTheDocument();
    expect(screen.getByTestId("split-verifier")).toHaveTextContent("Split Verifier: DAG verified");
    expect(screen.getByTestId("cmax-meter")).toHaveTextContent("1 / 3");
    expect(screen.getByTestId("task-t2")).toHaveTextContent("Worktree /data/worktrees/t2");
    expect(screen.getByTestId("task-t1")).toHaveTextContent("No worktree allocated");
  });

  it("shows an empty state when no DAG exists", async () => {
    const client = mockClient({
      getTaskDag: vi.fn().mockRejectedValue(new ApiError(404, "NO_TASKS")),
      getExecution: vi.fn().mockResolvedValue(null),
    });
    render(<TaskExplorer missionId="m1" client={client} latestEvents={[]} />);
    expect(await screen.findByText(/No verified task DAG/)).toBeInTheDocument();
  });

  it("refetches when agent events arrive", async () => {
    const getTaskDag = vi.fn().mockResolvedValue(dag);
    const client = mockClient({ getTaskDag, getExecution: vi.fn().mockResolvedValue(null) });
    const { rerender } = render(<TaskExplorer missionId="m1" client={client} latestEvents={[]} />);
    await screen.findByTestId("task-t1");
    await act(async () => {
      rerender(
        <TaskExplorer
          missionId="m1"
          client={client}
          latestEvents={[event("e1", "agent_completed", { session_id: "s" })]}
        />,
      );
    });
    await waitFor(() => expect(getTaskDag).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("cmax-meter")).toHaveTextContent("not scheduled");
  });
});
