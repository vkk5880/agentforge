import { vi } from "vitest";

import type {
  AgentForgeApiClient,
  MissionRecord,
  SSEEventEnvelope,
  SSEEventType,
} from "../api/client";

export type MockClient = { [K in keyof AgentForgeApiClient]: ReturnType<typeof vi.fn> };

export function mockClient(overrides: Partial<MockClient> = {}): AgentForgeApiClient {
  const never = (): Promise<never> => new Promise(() => undefined);
  const base: Record<string, unknown> = {
    listMissions: vi.fn(never),
    createMission: vi.fn(never),
    getMission: vi.fn(never),
    submitClarification: vi.fn(never),
    approveCharter: vi.fn(never),
    getWorkforceTree: vi.fn(never),
    getTaskDag: vi.fn(never),
    getExecution: vi.fn(never),
    getHubZones: vi.fn(never),
    listIssues: vi.fn(never),
    listPermissionDecisions: vi.fn(never),
    getQaSummary: vi.fn(never),
    listPassports: vi.fn(never),
    triggerReplay: vi.fn(never),
    getGuardianStatus: vi.fn(never),
    listAgentLogs: vi.fn(never),
    getMissionGraph: vi.fn(never),
    getTaskGraph: vi.fn(never),
    enforceStageGate: vi.fn(never),
    resolvePermission: vi.fn(never),
    listRoleSettings: vi.fn(never),
    getRoleSettings: vi.fn(never),
    getRoleHistory: vi.fn(never),
    updateRoleSettings: vi.fn(never),
    listModels: vi.fn(never),
    listAclGrants: vi.fn(never),
    createAclGrant: vi.fn(never),
    revokeAclGrant: vi.fn(never),
  };
  return { ...base, ...overrides } as unknown as AgentForgeApiClient;
}

export function event(
  id: string,
  type: SSEEventType,
  payload: Record<string, unknown> = {},
  missionId = "m1",
): SSEEventEnvelope {
  return {
    event_id: id,
    mission_id: missionId,
    event_type: type,
    timestamp: "2026-01-01T00:00:00Z",
    payload,
  };
}

export function mission(overrides: Partial<MissionRecord> = {}): MissionRecord {
  return {
    mission_id: "m1",
    title: "Shop",
    raw_request: "Build a shop",
    constraints: [],
    stage: "CLARIFYING",
    clarification_round: 1,
    pending_questions: [],
    charter: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}
