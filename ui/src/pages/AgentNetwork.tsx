import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
  type NodeTypes,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import type { AgentForgeApiClient, GraphEdge, GraphNode, MissionGraph, SSEEventEnvelope } from "../api/client";
import { applyGraphEvent, layoutPositions, STATUS_COLORS } from "../components/graphLayout";
import { NodeSettingsPanel, type PanelSelection } from "../components/NodeSettingsPanel";
import { countEvents, useLoad } from "../components/useLoad";

export interface AgentNetworkProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

const PULSE_MS = 3000;
/** A mission has up to ~20 runs. The default minimum zoom (0.5) would leave some outside the canvas. */
export const MIN_ZOOM = 0.1;
export const FIT_VIEW_OPTIONS = { padding: 0.2, minZoom: MIN_ZOOM, maxZoom: 1 } as const;

type NetworkNodeData = { graphNode: GraphNode; pulse: boolean };
type NetworkNode = Node<NetworkNodeData, "agent" | "hub">;

const ROLE_ACCENT: Record<string, string> = {
  MASTER: "text-indigo-300",
  MISSION_GUARDIAN: "text-fuchsia-300",
};

function testId(node: GraphNode): string {
  if (node.kind === "run") {
    return `node-${node.role ?? node.id}`;
  }
  return `node-${node.kind}`;
}

function AgentNodeView({ data }: NodeProps<NetworkNode>): ReactNode {
  const { graphNode: node, pulse } = data;
  const colors = node.status ? STATUS_COLORS[node.status] : "border-slate-600 bg-slate-900";
  const accent = ROLE_ACCENT[node.role ?? ""] ?? "text-slate-100";
  return (
    <div
      data-testid={testId(node)}
      data-status={node.status ?? "none"}
      data-pulse={pulse ? "true" : "false"}
      className={`w-[190px] rounded-lg border-2 px-3 py-2 text-xs ${colors} ${pulse ? "animate-pulse" : ""}`}
    >
      <Handle type="target" position={Position.Left} />
      <p className={`truncate font-semibold ${accent}`}>{node.label}</p>
      <p className="truncate text-slate-300">
        {node.kind === "mission" ? "mission" : node.status ?? "unknown"}
        {node.cost_usd !== null ? ` · $${node.cost_usd}` : ""}
      </p>
      <Handle type="source" position={Position.Right} />
    </div>
  );
}

function HubNodeView({ data }: NodeProps<NetworkNode>): ReactNode {
  const { graphNode: node, pulse } = data;
  return (
    <div
      data-testid={testId(node)}
      data-pulse={pulse ? "true" : "false"}
      className={`w-[190px] rounded-full border-2 border-violet-400 bg-violet-950 px-4 py-3 text-center text-xs font-semibold ${
        pulse ? "animate-pulse" : ""
      }`}
    >
      <Handle type="target" position={Position.Left} />
      {node.label}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}

const NODE_TYPES: NodeTypes = { agent: AgentNodeView, hub: HubNodeView };

function edgeLabel(edge: GraphEdge): string | undefined {
  switch (edge.kind) {
    case "spawned_by":
      return undefined;
    case "hub_read":
    case "hub_write": {
      const verb = edge.kind === "hub_read" ? "read" : "write";
      return `${verb} ${edge.zone}${edge.allowed ? "" : " (refused)"}${edge.count > 1 ? ` x${edge.count}` : ""}`;
    }
    case "permission_request":
      return edge.pending_review
        ? `permission: pending (${edge.decision})`
        : `permission: ${edge.resolved_decision ?? edge.decision}`;
    case "guardian_issue":
      return `issue: ${edge.severity}`;
  }
}

function edgeStyle(edge: GraphEdge): { stroke: string; dash?: string } {
  switch (edge.kind) {
    case "spawned_by":
      return edge.inferred ? { stroke: "#64748b", dash: "5 4" } : { stroke: "#64748b" };
    case "hub_read":
      return edge.allowed ? { stroke: "#38bdf8" } : { stroke: "#ef4444", dash: "4 3" };
    case "hub_write":
      return edge.allowed ? { stroke: "#34d399" } : { stroke: "#ef4444", dash: "4 3" };
    case "permission_request":
      if (edge.pending_review) {
        return { stroke: "#fbbf24", dash: "6 4" };
      }
      return { stroke: (edge.resolved_decision ?? edge.decision) === "DENY" ? "#ef4444" : "#a78bfa" };
    case "guardian_issue":
      return { stroke: "#f472b6", dash: "2 3" };
  }
}

export function toFlow(
  graph: MissionGraph,
  pulsing: ReadonlySet<string>,
): { nodes: NetworkNode[]; edges: Edge[] } {
  const positions = layoutPositions(
    graph.nodes.map((n) => n.id),
    graph.edges.map((e) => ({ source: e.target, target: e.source })),
  );
  const ids = new Set(graph.nodes.map((n) => n.id));
  const nodes: NetworkNode[] = graph.nodes.map((n) => ({
    id: n.id,
    type: n.kind === "knowledge_hub" || n.kind === "issue_hub" ? "hub" : "agent",
    position: positions.get(n.id) ?? { x: 0, y: 0 },
    data: { graphNode: n, pulse: pulsing.has(n.id) },
  }));
  const edges: Edge[] = graph.edges
    .filter((e) => ids.has(e.source) && ids.has(e.target))
    .map((e) => {
      const style = edgeStyle(e);
      const pending = e.kind === "permission_request" && e.pending_review;
      return {
        id: e.id,
        source: e.source,
        target: e.target,
        label: edgeLabel(e),
        animated: pending || pulsing.has(e.id),
        data: { graphEdge: e },
        className: pending ? "edge-pending" : undefined,
        style: { stroke: style.stroke, strokeDasharray: style.dash, strokeWidth: pending ? 3 : 1.5 },
        labelStyle: { fill: "#e2e8f0", fontSize: 10 },
        labelBgStyle: { fill: "#0f172a" },
        markerEnd: { type: MarkerType.ArrowClosed, color: style.stroke },
      };
    });
  return { nodes, edges };
}

const LEGEND: { label: string; swatch: string }[] = [
  { label: "running", swatch: "bg-sky-400" },
  { label: "done", swatch: "bg-emerald-500" },
  { label: "blocked", swatch: "bg-amber-400" },
  { label: "failed", swatch: "bg-red-500" },
  { label: "Hub read", swatch: "bg-sky-400" },
  { label: "Hub write", swatch: "bg-emerald-400" },
  { label: "spawned by (recorded)", swatch: "bg-slate-500" },
  { label: "spawned by (inferred, dashed)", swatch: "border border-dashed border-slate-400 bg-transparent" },
  { label: "refused or denied", swatch: "bg-red-500" },
  { label: "permission pending", swatch: "bg-amber-400" },
  { label: "Guardian issue", swatch: "bg-pink-400" },
];

export function AgentNetwork({ missionId, client, latestEvents }: AgentNetworkProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, [
    "stage_changed",
    "agent_started",
    "agent_completed",
  ]);
  const loaded = useLoad((signal) => client.getMissionGraph(missionId, signal), [client, missionId, refreshKey]);
  const [graph, setGraph] = useState<MissionGraph | null>(null);
  const [pulsing, setPulsing] = useState<ReadonlySet<string>>(new Set());
  const [selection, setSelection] = useState<PanelSelection | null>(null);
  const seen = useRef<Set<string>>(new Set());
  const timers = useRef<number[]>([]);

  useEffect(() => {
    setGraph(loaded.data);
  }, [loaded.data]);

  useEffect(() => {
    setGraph(null);
    setSelection(null);
    seen.current = new Set();
  }, [missionId]);

  useEffect(
    () => () => {
      timers.current.forEach((t) => window.clearTimeout(t));
    },
    [],
  );

  useEffect(() => {
    const fresh = latestEvents.filter(
      (e) =>
        e.mission_id === missionId &&
        (e.event_type === "graph.node_updated" || e.event_type === "graph.edge_added") &&
        !seen.current.has(e.event_id),
    );
    if (fresh.length === 0) {
      return;
    }
    fresh.forEach((e) => seen.current.add(e.event_id));
    setGraph((current) => {
      if (current === null) {
        return current;
      }
      return fresh.reduce((acc, e) => applyGraphEvent(acc, e)?.graph ?? acc, current);
    });
    const touched = fresh.flatMap((e) => (typeof e.payload.id === "string" ? [e.payload.id] : []));
    setPulsing((prev) => new Set([...prev, ...touched]));
    const timer = window.setTimeout(() => {
      setPulsing((prev) => {
        const next = new Set(prev);
        touched.forEach((id) => next.delete(id));
        return next;
      });
    }, PULSE_MS);
    timers.current.push(timer);
  }, [latestEvents, missionId]);

  const flow = useMemo(() => (graph === null ? null : toFlow(graph, pulsing)), [graph, pulsing]);
  const pending = useMemo(
    () => (graph?.edges ?? []).filter((e) => e.kind === "permission_request" && e.pending_review),
    [graph],
  );

  const selectedEdge = selection?.type === "edge" ? graph?.edges.find((e) => e.id === selection.edge.id) : undefined;
  const selectedNode = selection?.type === "node" ? graph?.nodes.find((n) => n.id === selection.node.id) : undefined;
  const panelSelection: PanelSelection | null =
    selectedEdge !== undefined
      ? { type: "edge", edge: selectedEdge }
      : selectedNode !== undefined
        ? { type: "node", node: selectedNode }
        : null;

  const onChanged = useCallback(() => loaded.reload(), [loaded.reload]);

  if (loaded.error && graph === null) {
    return (
      <p role="alert" className="text-red-400">
        Could not load the agent network: {loaded.error}
      </p>
    );
  }
  if (graph === null || flow === null) {
    return <p>Loading agent network…</p>;
  }
  const hasRuns = graph.nodes.some((n) => n.kind === "run");

  return (
    <section data-testid="agent-network" aria-label="Agent Network" className="space-y-3">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold">Agent Network</h2>
        <p className="text-sm text-slate-300">
          Live graph of agents, Hub access, permission requests and Guardian issues. Click a node or an edge to
          inspect and change its settings.
        </p>
      </header>
      {!hasRuns ? (
        <p data-testid="network-empty" className="text-sm text-slate-400">
          No agents have run for this mission yet. They appear here as soon as they start.
        </p>
      ) : null}
      <ul aria-label="Legend" className="relative z-0 flex flex-wrap gap-3 text-xs text-slate-300">
        {LEGEND.map((l) => (
          <li key={l.label} className="flex items-center gap-1">
            <span className={`inline-block h-2 w-4 rounded ${l.swatch}`} />
            {l.label}
          </li>
        ))}
      </ul>
      <div className="flex gap-3">
        <div
          data-testid="network-canvas"
          className="relative h-[620px] min-w-0 flex-1 overflow-hidden rounded border border-slate-700"
        >
          <ReactFlow
            nodes={flow.nodes}
            edges={flow.edges}
            nodeTypes={NODE_TYPES}
            fitView
            fitViewOptions={FIT_VIEW_OPTIONS}
            minZoom={MIN_ZOOM}
            nodesDraggable={false}
            nodesConnectable={false}
            onNodeClick={(_, n) => {
              const found = graph.nodes.find((g) => g.id === n.id);
              if (found) {
                setSelection({ type: "node", node: found });
              }
            }}
            onEdgeClick={(_, e) => {
              const found = graph.edges.find((g) => g.id === e.id);
              if (found) {
                setSelection({ type: "edge", edge: found });
              }
            }}
            onPaneClick={() => setSelection(null)}
          >
            <MiniMap pannable zoomable />
            <Controls showInteractive={false} />
            <Background />
          </ReactFlow>
        </div>
        {panelSelection ? (
          <NodeSettingsPanel
            client={client}
            missionId={missionId}
            selection={panelSelection}
            onClose={() => setSelection(null)}
            onChanged={onChanged}
          />
        ) : null}
      </div>
      <section aria-label="Pending permission requests" className="space-y-1">
        <h3 className="text-sm font-semibold">Pending permission requests ({pending.length})</h3>
        {pending.length === 0 ? (
          <p className="text-xs text-slate-400">Nothing waiting for review.</p>
        ) : (
          <ul className="space-y-1 text-sm">
            {pending.map((e) =>
              e.kind === "permission_request" ? (
                <li key={e.id}>
                  <button
                    type="button"
                    data-testid={`pending-${e.decision_id}`}
                    className="rounded bg-amber-700 px-2 py-1 text-left"
                    onClick={() => setSelection({ type: "edge", edge: e })}
                  >
                    {e.action} {e.zone}/{e.path} ({e.decision})
                  </button>
                </li>
              ) : null,
            )}
          </ul>
        )}
      </section>
    </section>
  );
}
