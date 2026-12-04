import { Background, Controls, MarkerType, MiniMap, ReactFlow, type Edge, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useMemo, type ReactNode } from "react";

import { ApiError, type AgentForgeApiClient, type SSEEventEnvelope, type TaskGraph } from "../api/client";
import { layoutPositions, NODE_WIDTH } from "./graphLayout";
import { countEvents, useLoad } from "./useLoad";

const STATUS_FILL: Record<string, string> = {
  running: "#0c4a6e",
  in_progress: "#0c4a6e",
  done: "#064e3b",
  completed: "#064e3b",
  blocked: "#78350f",
  failed: "#7f1d1d",
};

export function taskFlow(graph: TaskGraph): { nodes: Node[]; edges: Edge[] } {
  const positions = layoutPositions(
    graph.nodes.map((n) => n.task_id),
    graph.edges,
  );
  const nodes: Node[] = graph.nodes.map((n) => ({
    id: n.task_id,
    position: positions.get(n.task_id) ?? { x: 0, y: 0 },
    data: { label: `W${n.wave + 1} · ${n.task_id}: ${n.title}` },
    style: {
      width: NODE_WIDTH,
      fontSize: 11,
      color: "#f1f5f9",
      border: "2px solid #64748b",
      borderRadius: 8,
      background: STATUS_FILL[n.status.toLowerCase()] ?? "#0f172a",
    },
    sourcePosition: "right" as Node["sourcePosition"],
    targetPosition: "left" as Node["targetPosition"],
  }));
  const edges: Edge[] = graph.edges.map((e) => ({
    id: `${e.source}->${e.target}`,
    source: e.source,
    target: e.target,
    markerEnd: { type: MarkerType.ArrowClosed },
    style: { stroke: "#94a3b8" },
  }));
  return { nodes, edges };
}

export interface TaskGraphViewProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

/** Real dependency graph of the verified task DAG, laid out in waves. */
export function TaskGraphView({ missionId, client, latestEvents }: TaskGraphViewProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, ["stage_changed", "agent_started", "agent_completed"]);
  const loaded = useLoad(
    (signal) =>
      client.getTaskGraph(missionId, signal).catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 404) {
          return null;
        }
        throw err;
      }),
    [client, missionId, refreshKey],
  );
  const flow = useMemo(() => (loaded.data ? taskFlow(loaded.data) : null), [loaded.data]);

  if (loaded.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load the task graph: {loaded.error}
      </p>
    );
  }
  if (loaded.data === null || flow === null) {
    return loaded.loading ? <p>Loading task graph…</p> : null;
  }
  return (
    <section data-testid="task-graph" aria-label="Task dependency graph" className="space-y-2">
      <h3 className="text-sm font-semibold">Dependency graph</h3>
      <ul aria-label="Waves" className="flex flex-wrap gap-2 text-xs text-slate-300">
        {loaded.data.waves.map((wave, index) => (
          <li key={index} data-testid={`wave-${index + 1}`} className="rounded bg-slate-800 px-2 py-0.5">
            Wave {index + 1}: {wave.join(", ")}
          </li>
        ))}
      </ul>
      <div className="h-[420px] rounded border border-slate-700">
        <ReactFlow
          nodes={flow.nodes}
          edges={flow.edges}
          fitView
          nodesDraggable={false}
          nodesConnectable={false}
        >
          <MiniMap pannable zoomable />
          <Controls showInteractive={false} />
          <Background />
        </ReactFlow>
      </div>
    </section>
  );
}
