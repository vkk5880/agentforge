import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import pkg from "../../package.json";
import {
  AgentForgeApiClient,
  ApiError,
  parseEnvelope,
  subscribeMissionStream,
  type SSEEventEnvelope,
} from "../api/client";
import { Layout, NAV_ITEMS } from "../components/Layout";

describe("package pins", () => {
  it("uses exact X.Y.Z versions only", () => {
    const specs = { ...pkg.dependencies, ...pkg.devDependencies };
    expect(Object.keys(specs).length).toBeGreaterThan(5);
    for (const [name, version] of Object.entries(specs)) {
      expect(version, name).toMatch(/^\d+\.\d+\.\d+$/);
    }
  });
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("AgentForgeApiClient", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("builds exact /api/v1 paths and sorted, encoded query strings", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse([])));
    vi.stubGlobal("fetch", fetchMock);
    const client = new AgentForgeApiClient("http://backend/");
    await client.listMissions();
    await client.getHubZones("m 1", "SUMMARY_NOTES", "research/auth & pay");
    const urls = fetchMock.mock.calls.map((c) => c[0] as string);
    expect(urls[0]).toBe("http://backend/api/v1/missions");
    expect(urls[1]).toBe(
      "http://backend/api/v1/hub/m%201/summaries?branch_prefix=research%2Fauth+%26+pay",
    );
    expect(AgentForgeApiClient.query({ b: 2, a: "x", c: null })).toBe("?a=x&b=2");
    expect(AgentForgeApiClient.query({})).toBe("");
  });

  it("sends the observer identity headers only on identity-gated routes", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse([])));
    vi.stubGlobal("fetch", fetchMock);
    const client = new AgentForgeApiClient("");
    await client.listMissions();
    await client.listIssues("m1");
    const first = (fetchMock.mock.calls[0]?.[1] as RequestInit).headers as Record<string, string>;
    const second = (fetchMock.mock.calls[1]?.[1] as RequestInit).headers as Record<string, string>;
    expect(first["X-Agent-Role"]).toBeUndefined();
    expect(second["X-Agent-Role"]).toBe("MASTER");
    expect(second["X-Agent-Id"]).toBe("mission-control-ui");
  });

  it("never puts an owner token in browser requests; the dev proxy adds it", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse([])));
    vi.stubGlobal("fetch", fetchMock);
    const client = new AgentForgeApiClient("");
    await client.getRoleSettings("master");
    await client.listMissions();
    for (const call of fetchMock.mock.calls) {
      const headers = (call[1] as RequestInit).headers as Record<string, string>;
      expect(Object.keys(headers).map((k) => k.toLowerCase())).not.toContain("x-owner-token");
    }
  });

  it("raises typed ApiError for 403, 404 and 422 payloads", async () => {
    const client = new AgentForgeApiClient("");
    const cases: [number, unknown, string][] = [
      [403, { detail: "denied", code: "PERMISSION_DENIED" }, "denied"],
      [404, { detail: "mission 'x' not found" }, "mission 'x' not found"],
      [422, { detail: [{ msg: "field required" }, { msg: "bad type" }] }, "field required; bad type"],
    ];
    for (const [status, body, message] of cases) {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse(body, status)));
      const error = await client.getMission("x").catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).status).toBe(status);
      expect((error as ApiError).message).toBe(message);
    }
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({}, 403)));
    const coded = await client.getMission("x").catch((e: unknown) => e);
    expect((coded as ApiError).code).toBeNull();
  });

  it("passes cancellation through an AbortSignal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init: RequestInit) => {
        return new Promise((_resolve, reject) => {
          init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        });
      }),
    );
    const controller = new AbortController();
    const pending = new AgentForgeApiClient("").listMissions(controller.signal);
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("times out slow requests", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init: RequestInit) => {
        return new Promise((_resolve, reject) => {
          init.signal?.addEventListener("abort", () => reject(new DOMException("timeout", "TimeoutError")));
        });
      }),
    );
    const slow = new AgentForgeApiClient("", undefined, 5);
    await expect(slow.listMissions()).rejects.toMatchObject({ name: "TimeoutError" });
  });
});

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  closed = false;
  url: string;
  listeners = new Map<string, Set<(e: Event) => void>>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, fn: (e: Event) => void): void {
    const set = this.listeners.get(type) ?? new Set();
    set.add(fn);
    this.listeners.set(type, set);
  }

  removeEventListener(type: string, fn: (e: Event) => void): void {
    this.listeners.get(type)?.delete(fn);
  }

  close(): void {
    this.closed = true;
  }

  emit(type: string, data: string): void {
    for (const fn of this.listeners.get(type) ?? []) {
      fn(new MessageEvent(type, { data }));
    }
  }
}

describe("subscribeMissionStream", () => {
  afterEach(() => {
    FakeEventSource.instances = [];
    vi.unstubAllGlobals();
  });

  const envelope: SSEEventEnvelope = {
    event_id: "e1",
    mission_id: "m1",
    event_type: "stage_changed",
    timestamp: "2026-01-01T00:00:00Z",
    payload: { stage: "EXECUTION" },
  };

  it("delivers valid frames, ignores malformed ones and closes on dispose", () => {
    vi.stubGlobal("EventSource", FakeEventSource);
    const onEvent = vi.fn();
    const dispose = subscribeMissionStream("m 1", onEvent);
    const source = FakeEventSource.instances[0] as FakeEventSource;
    expect(source.url).toBe("/api/v1/missions/m%201/stream");
    source.emit("stage_changed", JSON.stringify(envelope));
    source.emit("stage_changed", ": keepalive");
    source.emit("stage_changed", JSON.stringify({ event_id: 3 }));
    source.emit("heartbeat", JSON.stringify({ ...envelope, event_type: "heartbeat" }));
    expect(onEvent).toHaveBeenCalledTimes(2);
    expect(onEvent.mock.calls[0]?.[0]).toEqual(envelope);
    dispose();
    expect(source.closed).toBe(true);
    for (const set of source.listeners.values()) {
      expect(set.size).toBe(0);
    }
    dispose();
    source.emit("stage_changed", JSON.stringify(envelope));
    expect(onEvent).toHaveBeenCalledTimes(2);
  });

  it("reports connection errors and openings", () => {
    vi.stubGlobal("EventSource", FakeEventSource);
    const onError = vi.fn();
    const onOpen = vi.fn();
    subscribeMissionStream("m1", vi.fn(), onError, onOpen);
    const source = FakeEventSource.instances[0] as FakeEventSource;
    source.listeners.get("open")?.forEach((fn) => fn(new Event("open")));
    source.listeners.get("error")?.forEach((fn) => fn(new Event("error")));
    expect(onOpen).toHaveBeenCalledOnce();
    expect(onError).toHaveBeenCalledOnce();
  });

  it("parseEnvelope rejects non-string and non-envelope data", () => {
    expect(parseEnvelope(42)).toBeNull();
    expect(parseEnvelope("{}")).toBeNull();
    expect(parseEnvelope(JSON.stringify({ ...envelope, event_type: "nope" }))).toBeNull();
    expect(parseEnvelope(JSON.stringify(envelope))).toEqual(envelope);
  });
});

describe("Layout", () => {
  it("shows all 8 sections, marks the active one and invokes navigation", () => {
    const onNavigate = vi.fn();
    render(
      <Layout activeRoute="tasks" missionId={null} connectionState="connected" onNavigate={onNavigate}>
        <p>body</p>
      </Layout>,
    );
    expect(NAV_ITEMS).toHaveLength(8);
    const nav = screen.getByRole("navigation");
    expect(nav.querySelectorAll("button")).toHaveLength(8);
    expect(screen.getByRole("button", { name: "Task Explorer" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.getByRole("button", { name: "Mission Control" })).not.toHaveAttribute("aria-current");
    fireEvent.click(screen.getByRole("button", { name: "Guardian & Logs" }));
    expect(onNavigate).toHaveBeenCalledWith("guardian");
    expect(screen.getByText("body")).toBeInTheDocument();
    expect(screen.getByText(/Monitor-Only Guardian/)).toBeInTheDocument();
  });

  it.each([
    ["connected", "Live: connected"],
    ["reconnecting", "Live: reconnecting"],
    ["offline", "Live: offline"],
  ] as const)("reflects the %s SSE state", (state, label) => {
    render(
      <Layout activeRoute="mission" missionId="m1" connectionState={state} stage="EXECUTION">
        <span />
      </Layout>,
    );
    const badge = screen.getByTestId("connection-badge");
    expect(badge).toHaveTextContent(label);
    expect(badge).toHaveAttribute("data-state", state);
    expect(screen.getByTestId("stage-pill")).toHaveTextContent("EXECUTION");
  });

  it("switches missions through the callback", () => {
    const onSelect = vi.fn();
    render(
      <Layout
        activeRoute="mission"
        missionId={null}
        connectionState="offline"
        onSelectMission={onSelect}
        missions={[
          {
            mission_id: "m1",
            title: "Shop",
            raw_request: "r",
            constraints: [],
            stage: "DRAFT",
            clarification_round: 0,
            pending_questions: [],
            charter: null,
            created_at: "",
            updated_at: "",
          },
        ]}
      >
        <span />
      </Layout>,
    );
    fireEvent.change(screen.getByLabelText("Active mission"), { target: { value: "m1" } });
    expect(onSelect).toHaveBeenCalledWith("m1");
  });
});
