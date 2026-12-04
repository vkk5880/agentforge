import { useMemo, useState, type ReactNode } from "react";

import type { AgentForgeApiClient, SSEEventEnvelope, WorkforceNode } from "../api/client";
import { payloadText, useLoad } from "../components/useLoad";

export interface WorkforceTreeProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

interface SessionView {
  session_id: string;
  agent_role: string;
  task_id: string;
  state: "RUNNING" | "TERMINATED";
  terminated_at: string | null;
  flags: Record<string, boolean>;
}

type Filter = "all" | "running" | "terminated";

const ISOLATED_FLAGS = { include_memory: false, include_lessons: false, include_project: false, keep: false };

/** Merge stored runs with live events. Keyed by session id, so replays never duplicate a node. */
export function mergeSessions(
  stored: WorkforceNode[],
  events: SSEEventEnvelope[],
  missionId: string,
): SessionView[] {
  const sessions = new Map<string, SessionView>();
  for (const node of stored) {
    sessions.set(node.session_id, {
      session_id: node.session_id,
      agent_role: node.agent_role,
      task_id: node.task_id,
      state: node.session_terminated ? "TERMINATED" : "RUNNING",
      terminated_at: node.session_terminated ? node.created_at : null,
      flags: node.spawn_flags,
    });
  }
  const seen = new Set<string>();
  for (const event of events) {
    if (event.mission_id !== missionId || seen.has(event.event_id)) {
      continue;
    }
    seen.add(event.event_id);
    const sessionId = payloadText(event, "session_id");
    if (sessionId === null) {
      continue;
    }
    const existing = sessions.get(sessionId);
    if (event.event_type === "agent_started") {
      sessions.set(sessionId, {
        session_id: sessionId,
        agent_role: payloadText(event, "agent_role") ?? existing?.agent_role ?? "unknown",
        task_id: payloadText(event, "task_id") ?? existing?.task_id ?? "unassigned",
        state: existing?.state === "TERMINATED" ? "TERMINATED" : "RUNNING",
        terminated_at: existing?.terminated_at ?? null,
        flags: existing?.flags ?? ISOLATED_FLAGS,
      });
    } else if (event.event_type === "agent_completed") {
      sessions.set(sessionId, {
        session_id: sessionId,
        agent_role: payloadText(event, "agent_role") ?? existing?.agent_role ?? "unknown",
        task_id: payloadText(event, "task_id") ?? existing?.task_id ?? "unassigned",
        state: "TERMINATED",
        terminated_at: event.timestamp,
        flags: existing?.flags ?? ISOLATED_FLAGS,
      });
    }
  }
  return [...sessions.values()];
}

export function WorkforceTree({ missionId, client, latestEvents }: WorkforceTreeProps): ReactNode {
  const stored = useLoad((signal) => client.getWorkforceTree(missionId, signal), [client, missionId]);
  const [filter, setFilter] = useState<Filter>("all");

  const sessions = useMemo(
    () => mergeSessions(stored.data ?? [], latestEvents, missionId),
    [stored.data, latestEvents, missionId],
  );
  const visible = sessions.filter(
    (s) => filter === "all" || (filter === "running" ? s.state === "RUNNING" : s.state === "TERMINATED"),
  );
  const byTask = new Map<string, SessionView[]>();
  for (const s of visible) {
    byTask.set(s.task_id, [...(byTask.get(s.task_id) ?? []), s]);
  }

  if (stored.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load workforce: {stored.error}
      </p>
    );
  }
  return (
    <section className="space-y-4">
      <header className="flex items-center gap-3">
        <h2 className="text-lg font-semibold">Agent Workforce</h2>
        <div role="group" aria-label="Session filter" className="flex gap-1">
          {(["all", "running", "terminated"] as Filter[]).map((f) => (
            <button
              key={f}
              type="button"
              aria-pressed={filter === f}
              onClick={() => setFilter(f)}
              className={`rounded px-2 py-1 text-xs ${filter === f ? "bg-indigo-600" : "bg-slate-800"}`}
            >
              {f}
            </button>
          ))}
        </div>
      </header>
      {stored.loading ? <p>Loading workforce…</p> : null}
      {!stored.loading && sessions.length === 0 ? (
        <p>No agent sessions have run for this mission yet.</p>
      ) : null}
      <ul aria-label="Workforce tree" className="space-y-4">
        {[...byTask.entries()].map(([task, group]) => (
          <li key={task} className="rounded border border-slate-700 p-3">
            <h3 className="text-sm font-semibold">Task {task}</h3>
            <ul className="mt-2 space-y-2 border-l border-slate-600 pl-4">
              {group.map((s) => {
                const isolated =
                  s.flags.include_memory === false && s.flags.keep === false;
                return (
                  <li
                    key={s.session_id}
                    data-testid={`session-${s.session_id}`}
                    data-state={s.state}
                    className="space-y-1 rounded bg-slate-900 p-2 text-sm"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono">{s.session_id}</span>
                      <span className="text-slate-300">{s.agent_role}</span>
                      <span
                        className={`rounded px-2 py-0.5 text-xs ${
                          s.state === "RUNNING" ? "bg-emerald-700" : "bg-slate-700"
                        }`}
                      >
                        {s.state}
                      </span>
                      <span className="rounded bg-indigo-800 px-2 py-0.5 text-xs">
                        FRESH SESSION (include_memory=false)
                      </span>
                      {isolated ? (
                        <span className="rounded bg-indigo-800 px-2 py-0.5 text-xs">
                          Context Isolated · keep=false
                        </span>
                      ) : (
                        <span className="rounded bg-red-700 px-2 py-0.5 text-xs">ISOLATION UNPROVEN</span>
                      )}
                    </div>
                    {s.terminated_at ? (
                      <p className="text-xs text-slate-400">TERMINATED at {s.terminated_at}</p>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </li>
        ))}
      </ul>
    </section>
  );
}
