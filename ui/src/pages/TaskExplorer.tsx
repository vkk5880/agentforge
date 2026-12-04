import type { ReactNode } from "react";

import {
  ApiError,
  type AgentForgeApiClient,
  type ExecutionView,
  type SSEEventEnvelope,
  type TaskDag,
  type TaskNode,
} from "../api/client";
import { TaskGraphView } from "../components/TaskGraphView";
import { countEvents, useLoad } from "../components/useLoad";

export interface TaskExplorerProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

interface Loaded {
  dag: TaskDag | null;
  execution: ExecutionView | null;
}

async function loadAll(
  client: AgentForgeApiClient,
  missionId: string,
  signal: AbortSignal,
): Promise<Loaded> {
  let dag: TaskDag | null = null;
  try {
    dag = await client.getTaskDag(missionId, signal);
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 404)) {
      throw err;
    }
  }
  const execution = await client.getExecution(missionId, signal).catch((err: unknown) => {
    if (err instanceof ApiError && err.status === 404) {
      return null;
    }
    throw err;
  });
  return { dag, execution };
}

export function TaskExplorer({ missionId, client, latestEvents }: TaskExplorerProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, [
    "stage_changed",
    "agent_started",
    "agent_completed",
  ]);
  const loaded = useLoad((signal) => loadAll(client, missionId, signal), [
    client,
    missionId,
    refreshKey,
  ]);

  if (loaded.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load tasks: {loaded.error}
      </p>
    );
  }
  if (loaded.loading && loaded.data === null) {
    return <p>Loading tasks…</p>;
  }
  const dag = loaded.data?.dag ?? null;
  const execution = loaded.data?.execution ?? null;
  if (dag === null) {
    return <p>No verified task DAG exists for this mission yet.</p>;
  }

  const groups = new Map<string, TaskNode[]>();
  for (const task of dag.tasks) {
    groups.set(task.group_id, [...(groups.get(task.group_id) ?? []), task]);
  }
  const worktrees = new Map((execution?.worktrees ?? []).map((w) => [w.task_id, w]));
  const cMax = execution?.c_max ?? null;
  const active = execution?.active_workers ?? 0;
  const critical = new Set(dag.dag_metrics.critical_path_task_ids);

  return (
    <section className="space-y-4">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold">Task Explorer</h2>
        <p className="text-sm text-slate-300">
          Architecture v{dag.arch_version} ·{" "}
          <span data-testid="split-verifier" className="rounded bg-emerald-700 px-2 py-0.5 text-xs">
            Split Verifier: DAG verified
          </span>{" "}
          · critical path {dag.dag_metrics.critical_path_minutes} min
        </p>
        <div aria-label="Concurrency slots" className="text-sm">
          <p>
            C_max = min(C_API, C_budget, C_runtime, C_project):{" "}
            <strong data-testid="cmax-meter">
              {cMax === null ? "not scheduled" : `${active} / ${cMax}`}
            </strong>
          </p>
          {cMax !== null ? (
            <div className="mt-1 h-2 w-64 rounded bg-slate-800">
              <div
                className="h-2 rounded bg-indigo-500"
                style={{ width: `${cMax === 0 ? 0 : Math.min(100, (active / cMax) * 100)}%` }}
              />
            </div>
          ) : null}
        </div>
      </header>
      <TaskGraphView missionId={missionId} client={client} latestEvents={latestEvents} />
      {[...groups.entries()].map(([group, tasks]) => (
        <section key={group} aria-label={`Group ${group}`} className="rounded border border-slate-700 p-3">
          <h3 className="text-sm font-semibold">Group {group}</h3>
          <ul className="mt-2 space-y-2">
            {tasks.map((task) => {
              const lease = worktrees.get(task.task_id);
              return (
                <li
                  key={task.task_id}
                  data-testid={`task-${task.task_id}`}
                  className="rounded bg-slate-900 p-3 text-sm"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono">{task.task_id}</span>
                    <span>{task.title}</span>
                    <span className="rounded bg-slate-700 px-2 py-0.5 text-xs">{task.status}</span>
                    {critical.has(task.task_id) ? (
                      <span className="rounded bg-amber-600 px-2 py-0.5 text-xs">critical path</span>
                    ) : null}
                  </div>
                  <p className="mt-1 text-xs text-slate-400">
                    {task.depends_on.length === 0 ? (
                      "No prerequisites"
                    ) : (
                      <>
                        Depends on:{" "}
                        {task.depends_on.map((d) => (
                          <span key={d} className="mr-1 rounded bg-slate-700 px-1.5 py-0.5">
                            {d}
                          </span>
                        ))}
                      </>
                    )}
                  </p>
                  {lease ? (
                    <p className="mt-1 text-xs text-indigo-300">
                      Worktree {lease.worktree_path} · branch {lease.branch_name} · {lease.status}
                    </p>
                  ) : (
                    <p className="mt-1 text-xs text-slate-500">No worktree allocated</p>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      ))}
    </section>
  );
}
