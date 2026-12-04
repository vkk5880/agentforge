// Typed REST + SSE client. It renders authoritative backend verdicts and holds no domain logic.

export const EVENT_TYPES = [
  "stage_changed",
  "agent_started",
  "agent_completed",
  "issue_updated",
  "permission_decided",
  "guardian_alert",
  "passport_recorded",
  "graph.node_updated",
  "graph.edge_added",
  "graph.setting_changed",
  "heartbeat",
] as const;

export type SSEEventType = (typeof EVENT_TYPES)[number];

export interface SSEEventEnvelope {
  event_id: string;
  mission_id: string;
  event_type: SSEEventType;
  timestamp: string;
  payload: Record<string, unknown>;
}

export type MissionStage =
  | "DRAFT"
  | "CLARIFYING"
  | "AWAITING_CHARTER_APPROVAL"
  | "CHARTER_APPROVED"
  | "BROAD_RESEARCH"
  | "ARCHITECTURE"
  | "PLANNING"
  | "EXECUTION"
  | "VERIFICATION"
  | "COMPLETED"
  | "FAILED";

export interface ClarificationQuestion {
  question_id: string;
  question: string;
  rationale: string;
}

export interface MissionCharter {
  mission_id: string;
  version: number;
  title: string;
  raw_request: string;
  objective: string;
  requirements: string[];
  constraints: string[];
  acceptance_criteria: string[];
  stage: MissionStage;
  approved_at: string | null;
  approved_by: string | null;
}

export interface MissionRecord {
  mission_id: string;
  title: string;
  raw_request: string;
  constraints: string[];
  stage: MissionStage;
  clarification_round: number;
  pending_questions: ClarificationQuestion[];
  charter: MissionCharter | null;
  created_at: string;
  updated_at: string;
}

export interface MissionCreatePayload {
  title: string;
  raw_request: string;
  constraints?: string[];
}

export interface ClarificationAnswerPayload {
  question_id: string;
  answer: string;
}

export interface WorkforceNode {
  run_id: string;
  session_id: string;
  agent_role: string;
  task_id: string;
  status: string;
  summary: string;
  spawn_flags: Record<string, boolean>;
  session_terminated: boolean;
  created_at: string;
}

export interface TaskNode {
  task_id: string;
  group_id: string;
  module: string;
  title: string;
  owned_paths: string[];
  read_scopes: string[];
  depends_on: string[];
  estimated_minutes: number;
  acceptance_criteria: string[];
  arch_version: number;
  status: string;
}

export interface TaskDag {
  mission_id: string;
  arch_version: number;
  dag_metrics: {
    topological_order: string[];
    parallel_tiers: string[][];
    critical_path_task_ids: string[];
    critical_path_minutes: number;
    file_conflict_pairs: [string, string][];
  };
  tasks: TaskNode[];
}

export interface ExecutionView {
  mission_id: string;
  schedule_id: string | null;
  c_max: number | null;
  active_workers: number;
  waves: { wave_index: number; task_ids: string[] }[];
  worktrees: {
    lease_id: string;
    task_id: string;
    worktree_path: string;
    branch_name: string;
    status: string;
  }[];
}

export type HubZoneName =
  | "MISSION_CHARTER"
  | "RESEARCH_LIBRARY"
  | "SUMMARY_NOTES"
  | "SHARED_WATCHLIST"
  | "CROSS_AGENT_REQUESTS"
  | "AGENT_LOGS"
  | "ACCESS_CONTROL_DECISIONS";

export const HUB_ZONES: HubZoneName[] = [
  "MISSION_CHARTER",
  "RESEARCH_LIBRARY",
  "SUMMARY_NOTES",
  "SHARED_WATCHLIST",
  "CROSS_AGENT_REQUESTS",
  "AGENT_LOGS",
  "ACCESS_CONTROL_DECISIONS",
];

/** One normalized hub entry, whichever zone endpoint produced it. */
export interface HubEntry {
  id: string;
  path: string;
  title: string;
  body: string;
  status: string | null;
  author: string;
  evidence_refs: string[];
  grant_id?: string | null;
}

export type IssueStatus =
  | "OPEN"
  | "TRIAGED"
  | "ASSIGNED"
  | "IN_PROGRESS"
  | "BLOCKED"
  | "FIXED"
  | "VERIFYING"
  | "RESOLVED"
  | "REOPENED"
  | "WAIVED";

export const ISSUE_STATUSES: IssueStatus[] = [
  "OPEN",
  "TRIAGED",
  "ASSIGNED",
  "IN_PROGRESS",
  "BLOCKED",
  "FIXED",
  "VERIFYING",
  "RESOLVED",
  "REOPENED",
  "WAIVED",
];

export interface IssueRecord {
  issue_id: string;
  mission_id: string;
  status: IssueStatus;
  severity: "MANDATORY" | "OPTIONAL" | "INFORMATIONAL";
  issue_type: string;
  title: string;
  description: string;
  evidence_refs: string[];
  affected_task_id: string | null;
  recommended_action: string;
  stage_gate: string | null;
  opened_by_role: string;
  assigned_role: string | null;
  created_at: string;
}

export interface PermissionDecision {
  decision_id: string;
  request_id: string;
  outcome: "APPROVE" | "DENY" | "ALTERNATIVE";
  rationale: string;
  alternative_summary_path: string | null;
  issued_grant_id: string | null;
  requires_human_approval: boolean;
  session_run_id: string;
  approved_read_prefixes: string[];
  approved_write_prefixes: string[];
  created_at: string | null;
}

export interface AgentPassport {
  passport_id: string;
  mission_id: string;
  session_id: string;
  agent_role: string;
  task_id: string | null;
  packet_sha256: string;
  grant_ids: string[];
  tools_invoked: string[];
  evidence_refs: string[];
  started_at: string;
  completed_at: string;
  status: string;
  policy_decisions: string[];
  token_usage: number;
  cost_usd: string;
  digest: string;
}

export interface ReplayResult {
  fixture_id: string;
  replayed_mission_id: string;
  step_count: number;
  trace_digest_match: boolean;
  external_calls_made: number;
  total_cost_usd: string;
}

export interface QALevelReport {
  level: string;
  subject_id: string;
  reviewer_role: string;
  passed: boolean;
  findings: string[];
  opened_issue_ids: string[];
}

export interface QASummary {
  mission_id: string;
  arch_version: number;
  level_reports: Record<string, QALevelReport[]>;
  baseline_comparison: {
    integrity: { intact?: boolean; [key: string]: unknown };
    candidate_total: number;
    candidate_failures: string[];
    reference_failures: string[];
    pre_existing_failures: string[];
    newly_introduced_failures: string[];
    execution_error: string;
  };
  charter_accepted: boolean;
  opened_issue_ids: string[];
}

export interface GuardianAlert {
  alert_id: string;
  mission_id: string;
  finding_type: string;
  summary: string;
  evidence_refs: string[];
  affected_task_id: string | null;
  detected_at: string;
}

export interface CostSummary {
  mission_id: string;
  entries: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_cost_usd: string;
  budget_ceiling_usd: string | null;
  remaining_usd: string | null;
  over_budget: boolean;
}

export interface GuardianStatus {
  mission_id: string;
  authority: string;
  alerts: GuardianAlert[];
  guardian_issues: IssueRecord[];
  cost: CostSummary;
}

export interface AgentLog {
  agent_id: string;
  task_id: string;
  role: string;
  status: string;
  completed_summary: string;
  output_paths: string[];
  outstanding_items: string[];
  next_step: string;
  created_at: string | null;
}

export type GraphNodeKind = "mission" | "run" | "knowledge_hub" | "issue_hub";
export type GraphNodeStatus = "running" | "done" | "blocked" | "failed";

export interface GraphNode {
  id: string;
  kind: GraphNodeKind;
  label: string;
  role: string | null;
  status: GraphNodeStatus | null;
  cost_usd: string | null;
  task_id: string | null;
  summary: string | null;
  updated_at: string | null;
}

export type PermissionOutcome = "APPROVE" | "DENY" | "ALTERNATIVE";

interface GraphEdgeBase {
  id: string;
  source: string;
  target: string;
}

export interface SpawnedByEdge extends GraphEdgeBase {
  kind: "spawned_by";
  /** True when no record names the parent; the link follows from run order and roles. */
  inferred: boolean;
}

export interface HubAccessEdge extends GraphEdgeBase {
  kind: "hub_read" | "hub_write";
  zone: string;
  path: string;
  allowed: boolean;
  count: number;
  last_at: string | null;
}

export interface PermissionRequestEdge extends GraphEdgeBase {
  kind: "permission_request";
  request_id: string;
  decision_id: string;
  zone: string;
  path: string;
  action: string;
  decision: PermissionOutcome;
  rationale: string;
  requires_human_approval: boolean;
  pending_review: boolean;
  resolved_decision: PermissionOutcome | null;
  resolved_by: string | null;
  created_at: string | null;
}

export interface GuardianIssueEdge extends GraphEdgeBase {
  kind: "guardian_issue";
  issue_id: string;
  severity: string;
  issue_status: string;
  title: string;
  created_at: string | null;
}

export type GraphEdge = SpawnedByEdge | HubAccessEdge | PermissionRequestEdge | GuardianIssueEdge;

export interface MissionGraph {
  mission_id: string;
  version: number;
  generated_at: string;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface TaskGraphNode {
  task_id: string;
  title: string;
  group_id: string;
  module: string;
  status: string;
  wave: number;
}

export interface TaskGraph {
  mission_id: string;
  arch_version: number;
  nodes: TaskGraphNode[];
  edges: { source: string; target: string }[];
  waves: string[][];
}

export interface RoleSettings {
  role: string;
  budget_ceiling_usd: string;
  timeout_seconds: number;
  max_retries: number;
  max_challenge_rounds: number;
  /** False when no loop reads the limit for this role, so it is shown read-only. */
  max_retries_editable: boolean;
  max_challenge_rounds_editable: boolean;
  model: string | null;
  version: number;
  source: "default" | "override";
  updated_by: string | null;
  updated_at: string | null;
  reason: string | null;
}

export interface RoleSettingsVersion {
  role: string;
  version: number;
  budget_ceiling_usd: string;
  timeout_seconds: number;
  max_retries: number;
  max_challenge_rounds: number;
  model: string | null;
  author: string;
  reason: string;
  created_at: string;
}

export interface RoleSettingsUpdate {
  expected_version: number;
  budget_ceiling_usd: string;
  timeout_seconds: number;
  max_retries: number;
  max_challenge_rounds: number;
  model: string | null;
  reason: string;
}

export interface ModelOption {
  name: string;
  description: string;
}

export interface AclGrant {
  id: string;
  role: string;
  zone: string;
  path: string;
  mode: "read" | "write";
  reason: string;
  granted_by: string;
  created_at: string;
  revoked: boolean;
  revoked_by: string | null;
  revoked_at: string | null;
}

export interface AclGrantCreate {
  role: string;
  zone: string;
  path: string;
  mode: "read" | "write";
  reason: string;
}

export interface PermissionResolution {
  decision_id: string;
  request_id: string;
  outcome: PermissionOutcome;
  rationale: string;
  alternative_summary_path: string | null;
  issued_grant_id: string | null;
  resolved_by: string;
  resolved_kind: string;
  created_at: string;
}

export interface StageGateResult {
  [key: string]: unknown;
}

/** The single place that names the human principal sent with every state change. */
export const HUMAN_PRINCIPAL_HEADERS: Readonly<Record<string, string>> = {
  "X-Principal": "human-owner",
  "X-Principal-Id": "mission-control-ui",
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, message: string, code: string | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export interface AgentIdentity {
  agentId: string;
  runId: string;
  role: string;
}

/** The dashboard reads hub zones as an observer identity; it never writes through them. */
export const DASHBOARD_IDENTITY: AgentIdentity = {
  agentId: "mission-control-ui",
  runId: "mission-control-session",
  role: "MASTER",
};

const DEFAULT_TIMEOUT_MS = 15_000;

const ZONE_DEFAULT_PREFIX: Partial<Record<HubZoneName, string>> = {
  MISSION_CHARTER: "charter",
  RESEARCH_LIBRARY: "research",
  SUMMARY_NOTES: "research",
};

type Json = Record<string, unknown>;

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function textList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

export function normalizeHubEntries(zone: HubZoneName, raw: unknown): HubEntry[] {
  const items: Json[] = Array.isArray(raw) ? (raw as Json[]) : raw ? [raw as Json] : [];
  return items.map((item, index) => {
    switch (zone) {
      case "SUMMARY_NOTES":
        return {
          id: text(item.note_id) || `note-${index}`,
          path: text(item.branch_path),
          title: text(item.branch_path),
          body: text(item.summary),
          status: `rev ${String(item.revision ?? 1)}`,
          author: text(item.author_agent_id),
          evidence_refs: textList(item.evidence_refs),
        };
      case "SHARED_WATCHLIST":
        return {
          id: text(item.entry_id) || `watch-${index}`,
          path: text(item.domain_tag),
          title: text(item.domain_tag),
          body: text(item.warning_text),
          status: text(item.status) || null,
          author: text(item.author_agent_id),
          evidence_refs: textList(item.evidence_refs),
        };
      case "CROSS_AGENT_REQUESTS":
        return {
          id: text(item.request_id) || `req-${index}`,
          path: text(item.suggested_destination),
          title: text(item.suggested_destination),
          body: text(item.finding),
          status: text(item.status) || null,
          author: text(item.source_agent_id),
          evidence_refs: textList(item.evidence_refs),
        };
      case "AGENT_LOGS":
        return {
          id: `${text(item.agent_id)}-${text(item.task_id)}-${index}`,
          path: text(item.task_id),
          title: `${text(item.role)} / ${text(item.task_id)}`,
          body: text(item.completed_summary),
          status: text(item.status) || null,
          author: text(item.agent_id),
          evidence_refs: textList(item.output_paths),
        };
      default:
        return {
          id: text(item.artifact_id) || `artifact-${index}`,
          path: text(item.branch_path),
          title: text(item.title) || text(item.branch_path),
          body: text(item.content),
          status: item.version === undefined ? null : `v${String(item.version)}`,
          author: text(item.author_agent_id),
          evidence_refs: [],
        };
    }
  });
}

export class AgentForgeApiClient {
  private readonly baseUrl: string;
  private readonly identity: AgentIdentity;
  private readonly timeoutMs: number;

  constructor(
    baseUrl: string,
    identity: AgentIdentity = DASHBOARD_IDENTITY,
    timeoutMs: number = DEFAULT_TIMEOUT_MS,
  ) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.identity = identity;
    this.timeoutMs = timeoutMs;
  }

  static query(params: Record<string, string | number | boolean | null | undefined>): string {
    const search = new URLSearchParams();
    for (const key of Object.keys(params).sort()) {
      const value = params[key];
      if (value !== null && value !== undefined) {
        search.set(key, String(value));
      }
    }
    const rendered = search.toString();
    return rendered ? `?${rendered}` : "";
  }

  private async request<T>(
    path: string,
    options: {
      method?: string;
      body?: unknown;
      identity?: boolean;
      principal?: boolean;
      signal?: AbortSignal;
    } = {},
  ): Promise<T> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (options.identity) {
      headers["X-Agent-Id"] = this.identity.agentId;
      headers["X-Agent-Run-Id"] = this.identity.runId;
      headers["X-Agent-Role"] = this.identity.role;
    }
    if (options.principal) {
      Object.assign(headers, HUMAN_PRINCIPAL_HEADERS);
    }
    const timeout = AbortSignal.timeout(this.timeoutMs);
    const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
    const init: RequestInit = { method: options.method ?? "GET", headers, signal };
    if (options.body !== undefined) {
      init.body = JSON.stringify(options.body);
    }
    const response = await fetch(`${this.baseUrl}${path}`, init);
    if (!response.ok) {
      throw await toApiError(response);
    }
    return (await response.json()) as T;
  }

  listMissions(signal?: AbortSignal): Promise<MissionRecord[]> {
    return this.request("/api/v1/missions", { signal });
  }

  createMission(payload: MissionCreatePayload): Promise<MissionRecord> {
    return this.request("/api/v1/missions", { method: "POST", body: payload });
  }

  getMission(id: string, signal?: AbortSignal): Promise<MissionRecord> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}`, { signal });
  }

  submitClarification(id: string, answers: ClarificationAnswerPayload[]): Promise<MissionRecord> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/clarify`, {
      method: "POST",
      body: { answers },
    });
  }

  approveCharter(id: string, approvedBy: string, version?: number): Promise<MissionRecord> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/approve-charter`, {
      method: "POST",
      body: version === undefined ? { approved_by: approvedBy } : { approved_by: approvedBy, version },
    });
  }

  getWorkforceTree(id: string, signal?: AbortSignal): Promise<WorkforceNode[]> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/workforce`, { signal });
  }

  getTaskDag(id: string, signal?: AbortSignal): Promise<TaskDag> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/tasks`, { signal });
  }

  getExecution(id: string, signal?: AbortSignal): Promise<ExecutionView> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/execution`, { signal });
  }

  async getHubZones(
    id: string,
    zone: HubZoneName,
    branchPrefix?: string,
    signal?: AbortSignal,
  ): Promise<HubEntry[]> {
    const mission = encodeURIComponent(id);
    const prefix = branchPrefix || ZONE_DEFAULT_PREFIX[zone];
    let path: string;
    switch (zone) {
      case "SUMMARY_NOTES":
        path = `/api/v1/hub/${mission}/summaries${AgentForgeApiClient.query({ branch_prefix: prefix })}`;
        break;
      case "SHARED_WATCHLIST":
        path = `/api/v1/hub/${mission}/watchlist`;
        break;
      case "CROSS_AGENT_REQUESTS":
        path = `/api/v1/hub/${mission}/requests`;
        break;
      case "AGENT_LOGS":
        path = `/api/v1/hub/${mission}/logs`;
        break;
      case "ACCESS_CONTROL_DECISIONS": {
        const decisions = await this.listPermissionDecisions(id, signal);
        return decisions.map((d) => ({
          id: d.decision_id,
          path: d.alternative_summary_path ?? d.request_id,
          title: `${d.outcome} ${d.request_id}`,
          body: d.rationale,
          status: d.outcome,
          author: d.session_run_id,
          evidence_refs: [...d.approved_read_prefixes, ...d.approved_write_prefixes],
          grant_id: d.issued_grant_id,
        }));
      }
      default:
        path = `/api/v1/hub/${mission}/artifacts${AgentForgeApiClient.query({
          branch_prefix: prefix,
          zone,
        })}`;
    }
    const raw = await this.request<unknown>(path, { identity: true, signal });
    return normalizeHubEntries(zone, raw);
  }

  listIssues(id: string, signal?: AbortSignal): Promise<IssueRecord[]> {
    return this.request(`/api/v1/issues/${encodeURIComponent(id)}`, { identity: true, signal });
  }

  listPermissionDecisions(id: string, signal?: AbortSignal): Promise<PermissionDecision[]> {
    return this.request(`/api/v1/permissions/${encodeURIComponent(id)}/decisions`, {
      identity: true,
      signal,
    });
  }

  getQaSummary(id: string, signal?: AbortSignal): Promise<QASummary> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/qa`, { signal });
  }

  listPassports(id: string, signal?: AbortSignal): Promise<AgentPassport[]> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/passports`, { signal });
  }

  triggerReplay(id: string, fixtureId: string): Promise<ReplayResult> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/replay`, {
      method: "POST",
      body: { fixture_id: fixtureId },
    });
  }

  getGuardianStatus(id: string, signal?: AbortSignal): Promise<GuardianStatus> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/guardian`, { signal });
  }

  listAgentLogs(id: string, signal?: AbortSignal): Promise<AgentLog[]> {
    return this.request(`/api/v1/hub/${encodeURIComponent(id)}/logs`, { identity: true, signal });
  }
  getMissionGraph(id: string, signal?: AbortSignal): Promise<MissionGraph> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/graph`, { signal });
  }

  getTaskGraph(id: string, signal?: AbortSignal): Promise<TaskGraph> {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/tasks/graph`, { signal });
  }

  enforceStageGate(id: string, stage: string): Promise<StageGateResult> {
    return this.request(
      `/api/v1/missions/${encodeURIComponent(id)}/graph/gates/${encodeURIComponent(stage)}/enforce`,
      { method: "POST", principal: true },
    );
  }

  resolvePermission(
    missionId: string,
    decisionId: string,
    body: { outcome: PermissionOutcome; rationale: string; alternative_summary_path?: string },
  ): Promise<PermissionResolution> {
    return this.request(
      `/api/v1/permissions/${encodeURIComponent(missionId)}/decisions/${encodeURIComponent(decisionId)}/resolve`,
      { method: "POST", body, principal: true },
    );
  }

  listRoleSettings(signal?: AbortSignal): Promise<RoleSettings[]> {
    return this.request("/api/v1/settings/roles", { signal });
  }

  getRoleSettings(role: string, signal?: AbortSignal): Promise<RoleSettings> {
    return this.request(`/api/v1/settings/roles/${encodeURIComponent(role)}`, { signal });
  }

  getRoleHistory(role: string, signal?: AbortSignal): Promise<RoleSettingsVersion[]> {
    return this.request(`/api/v1/settings/roles/${encodeURIComponent(role)}/history`, { signal });
  }

  updateRoleSettings(role: string, body: RoleSettingsUpdate): Promise<RoleSettings> {
    return this.request(`/api/v1/settings/roles/${encodeURIComponent(role)}`, {
      method: "PUT",
      body,
      principal: true,
    });
  }

  async listModels(signal?: AbortSignal): Promise<ModelOption[]> {
    const body = await this.request<{ models: ModelOption[] }>("/api/v1/settings/models", { signal });
    return body.models;
  }

  listAclGrants(signal?: AbortSignal): Promise<AclGrant[]> {
    return this.request("/api/v1/settings/acl/grants", { signal });
  }

  createAclGrant(body: AclGrantCreate): Promise<AclGrant> {
    return this.request("/api/v1/settings/acl/grants", { method: "POST", body, principal: true });
  }

  revokeAclGrant(grantId: string): Promise<AclGrant> {
    return this.request(`/api/v1/settings/acl/grants/${encodeURIComponent(grantId)}`, {
      method: "DELETE",
      principal: true,
    });
  }
}

async function toApiError(response: Response): Promise<ApiError> {
  let message = `${response.status} ${response.statusText}`.trim();
  let code: string | null = null;
  try {
    const body = (await response.json()) as { detail?: unknown; code?: unknown };
    if (typeof body.detail === "string") {
      message = body.detail;
    } else if (Array.isArray(body.detail)) {
      message = body.detail
        .map((d) => (typeof d === "object" && d && "msg" in d ? String((d as Json).msg) : String(d)))
        .join("; ");
    }
    if (typeof body.code === "string") {
      code = body.code;
    }
  } catch {
    // the body was not JSON; keep the status line
  }
  return new ApiError(response.status, message, code);
}

/** Parse one SSE data payload; returns null for anything that is not a valid envelope. */
export function parseEnvelope(data: unknown): SSEEventEnvelope | null {
  if (typeof data !== "string") {
    return null;
  }
  try {
    const value = JSON.parse(data) as Partial<SSEEventEnvelope>;
    if (
      typeof value.event_id === "string" &&
      typeof value.mission_id === "string" &&
      typeof value.event_type === "string" &&
      (EVENT_TYPES as readonly string[]).includes(value.event_type) &&
      typeof value.payload === "object" &&
      value.payload !== null
    ) {
      return value as SSEEventEnvelope;
    }
  } catch {
    // keepalive comments and malformed frames are ignored
  }
  return null;
}

export function subscribeMissionStream(
  missionId: string,
  onEvent: (ev: SSEEventEnvelope) => void,
  onError?: (err: Event) => void,
  onOpen?: () => void,
): () => void {
  const source = new EventSource(`/api/v1/missions/${encodeURIComponent(missionId)}/stream`);
  const listener = (message: Event): void => {
    const envelope = parseEnvelope((message as MessageEvent).data);
    if (envelope !== null) {
      onEvent(envelope);
    }
  };
  const errorListener = (err: Event): void => onError?.(err);
  const openListener = (): void => onOpen?.();
  for (const type of EVENT_TYPES) {
    source.addEventListener(type, listener);
  }
  source.addEventListener("error", errorListener);
  source.addEventListener("open", openListener);
  let closed = false;
  return () => {
    if (closed) {
      return;
    }
    closed = true;
    for (const type of EVENT_TYPES) {
      source.removeEventListener(type, listener);
    }
    source.removeEventListener("error", errorListener);
    source.removeEventListener("open", openListener);
    source.close();
  };
}
