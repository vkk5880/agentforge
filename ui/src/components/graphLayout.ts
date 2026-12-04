import { graphlib, layout } from "@dagrejs/dagre";

import type { GraphEdge, GraphNode, MissionGraph, SSEEventEnvelope } from "../api/client";

export const NODE_WIDTH = 190;
export const NODE_HEIGHT = 64;

export interface Position {
  x: number;
  y: number;
}

/** Left-to-right layered layout; returns top-left positions keyed by node id. */
export function layoutPositions(
  ids: readonly string[],
  links: readonly { source: string; target: string }[],
  direction: "LR" | "TB" = "LR",
): Map<string, Position> {
  const g = new graphlib.Graph();
  g.setGraph({ rankdir: direction, nodesep: 28, ranksep: 70 });
  g.setDefaultEdgeLabel(() => ({}));
  const known = new Set(ids);
  for (const id of ids) {
    g.setNode(id, { width: NODE_WIDTH, height: NODE_HEIGHT });
  }
  for (const link of links) {
    if (known.has(link.source) && known.has(link.target) && link.source !== link.target) {
      g.setEdge(link.source, link.target);
    }
  }
  layout(g);
  const out = new Map<string, Position>();
  for (const id of ids) {
    const n = g.node(id);
    out.set(id, { x: (n?.x ?? 0) - NODE_WIDTH / 2, y: (n?.y ?? 0) - NODE_HEIGHT / 2 });
  }
  return out;
}

const NODE_FIELDS = ["kind", "role", "status", "cost_usd", "task_id", "label", "summary", "updated_at"] as const;

function upsertNode(nodes: GraphNode[], payload: Record<string, unknown>): GraphNode[] {
  const id = payload.id;
  if (typeof id !== "string") {
    return nodes;
  }
  const index = nodes.findIndex((n) => n.id === id);
  const patch: Record<string, unknown> = {};
  for (const field of NODE_FIELDS) {
    if (field in payload) {
      patch[field] = payload[field];
    }
  }
  if (index >= 0) {
    const next = nodes.slice();
    next[index] = { ...(nodes[index] as GraphNode), ...patch } as GraphNode;
    return next;
  }
  const role = typeof payload.role === "string" ? payload.role : null;
  const created: GraphNode = {
    id,
    kind: "run",
    label: role ?? id,
    role,
    status: null,
    cost_usd: null,
    task_id: null,
    summary: null,
    updated_at: null,
    ...patch,
  } as GraphNode;
  return [...nodes, created];
}

function upsertEdge(edges: GraphEdge[], payload: Record<string, unknown>): GraphEdge[] {
  if (typeof payload.id !== "string" || typeof payload.kind !== "string") {
    return edges;
  }
  const edge = payload as unknown as GraphEdge;
  const index = edges.findIndex((e) => e.id === edge.id);
  if (index >= 0) {
    const next = edges.slice();
    next[index] = { ...next[index], ...edge } as GraphEdge;
    return next;
  }
  return [...edges, edge];
}

/** Apply one SSE envelope to the graph; returns the touched node/edge ids, or null when it does not apply. */
export function applyGraphEvent(
  graph: MissionGraph,
  event: SSEEventEnvelope,
): { graph: MissionGraph; touched: string[] } | null {
  if (event.event_type === "graph.node_updated") {
    const id = event.payload.id;
    return typeof id === "string"
      ? { graph: { ...graph, nodes: upsertNode(graph.nodes, event.payload) }, touched: [id] }
      : null;
  }
  if (event.event_type === "graph.edge_added") {
    const id = event.payload.id;
    return typeof id === "string"
      ? { graph: { ...graph, edges: upsertEdge(graph.edges, event.payload) }, touched: [id] }
      : null;
  }
  return null;
}

export const STATUS_COLORS: Record<string, string> = {
  running: "border-sky-400 bg-sky-950",
  done: "border-emerald-500 bg-emerald-950",
  blocked: "border-amber-400 bg-amber-950",
  failed: "border-red-500 bg-red-950",
};
