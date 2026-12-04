import { useState, type ReactNode } from "react";

import {
  ApiError,
  type AgentForgeApiClient,
  type AgentPassport,
  type QASummary,
  type ReplayResult,
  type SSEEventEnvelope,
} from "../api/client";
import { countEvents, useLoad } from "../components/useLoad";

export interface VerificationAndReplayProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

export const QA_LEVELS: { key: string; label: string }[] = [
  { key: "L1_POINT_AND_SECURITY", label: "Point" },
  { key: "L2_GROUP_HANDLER", label: "Group Handler" },
  { key: "L3_MODULE_INTEGRATION", label: "Module" },
  { key: "L4_BASELINE_REGRESSION", label: "Protected Production Baseline" },
  { key: "L5_FINAL_VERIFIER", label: "Final Mission Verifier" },
];

interface Loaded {
  qa: QASummary | null;
  passports: AgentPassport[];
}

export function VerificationAndReplay({
  missionId,
  client,
  latestEvents,
}: VerificationAndReplayProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, ["passport_recorded", "issue_updated"]);
  const loaded = useLoad<Loaded>(
    async (signal) => ({
      qa: await client.getQaSummary(missionId, signal).catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 404) {
          return null;
        }
        throw err;
      }),
      passports: await client.listPassports(missionId, signal),
    }),
    [client, missionId, refreshKey],
  );
  const [selected, setSelected] = useState<AgentPassport | null>(null);
  const [fixtureId, setFixtureId] = useState("");
  const [replay, setReplay] = useState<ReplayResult | null>(null);
  const [replayError, setReplayError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);

  async function runReplay(): Promise<void> {
    if (fixtureId.trim() === "") {
      setReplayError("Enter a fixture id to replay.");
      return;
    }
    setRunning(true);
    setReplayError(null);
    try {
      setReplay(await client.triggerReplay(missionId, fixtureId.trim()));
    } catch (err) {
      setReplay(null);
      setReplayError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(false);
    }
  }

  if (loaded.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load verification data: {loaded.error}
      </p>
    );
  }
  if (loaded.data === null) {
    return <p>Loading verification data…</p>;
  }
  const { qa, passports } = loaded.data;
  const challengers = passports.filter((p) => p.agent_role === "challenger");
  const point = qa?.level_reports.L1_POINT_AND_SECURITY ?? [];
  const baseline = qa?.baseline_comparison ?? null;

  return (
    <section className="space-y-6">
      <h2 className="text-lg font-semibold">Verification &amp; Replay</h2>
      <ol aria-label="Five-level QA hierarchy" className="space-y-2">
        {QA_LEVELS.map((level, index) => {
          const reports = qa?.level_reports[level.key] ?? [];
          const failed = reports.filter((r) => !r.passed).length;
          const state = reports.length === 0 ? "NOT RUN" : failed === 0 ? "PASSED" : "FAILED";
          return (
            <li
              key={level.key}
              data-testid={`qa-${level.key}`}
              data-state={state}
              className="flex flex-wrap items-center gap-3 rounded bg-slate-900 p-2 text-sm"
            >
              <span className="font-mono text-xs">L{index + 1}</span>
              <span className="font-semibold">{level.label}</span>
              <span
                className={`rounded px-2 py-0.5 text-xs ${
                  state === "PASSED" ? "bg-emerald-700" : state === "FAILED" ? "bg-red-700" : "bg-slate-700"
                }`}
              >
                {state}
              </span>
              <span className="text-xs text-slate-400">
                {reports.length - failed}/{reports.length} passed
              </span>
            </li>
          );
        })}
      </ol>
      <div className="rounded border border-indigo-700 p-3 text-sm" data-testid="baseline-panel">
        <p className="font-semibold">🔒 Protected Production Baseline (/tests/baseline/) · LOCKED</p>
        {baseline ? (
          <ul className="mt-1 space-y-1">
            <li>
              Baseline regression: {baseline.candidate_total - baseline.newly_introduced_failures.length}/
              {baseline.candidate_total} passing, {baseline.newly_introduced_failures.length} newly introduced
              failures
            </li>
            <li>
              Task-level point tests: {point.filter((r) => r.passed).length}/{point.length} passed
            </li>
            <li>Integrity: {baseline.integrity.intact === false ? "TAMPERED" : "intact"}</li>
          </ul>
        ) : (
          <p className="mt-1 text-slate-400">No QA report recorded yet.</p>
        )}
      </div>
      <section aria-label="Challenger verdicts" className="space-y-2">
        <h3 className="font-semibold">Challenger verdicts</h3>
        {challengers.length === 0 ? <p className="text-sm">No Challenger runs recorded.</p> : null}
        {challengers.map((p) => (
          <article key={p.passport_id} className="rounded bg-slate-900 p-2 text-sm">
            <p>
              {p.status} · task {p.task_id ?? "n/a"}
            </p>
            <p className="text-xs text-slate-400">{p.evidence_refs.join(", ")}</p>
          </article>
        ))}
      </section>
      <section aria-label="Agent Passports" className="space-y-2">
        <h3 className="font-semibold">Agent Passports</h3>
        {passports.length === 0 ? <p className="text-sm">No passports recorded.</p> : null}
        <ul className="space-y-1">
          {passports.map((p) => (
            <li key={p.passport_id}>
              <button
                type="button"
                onClick={() => setSelected(p)}
                className="w-full rounded bg-slate-900 px-3 py-1 text-left text-sm hover:bg-slate-800"
              >
                {p.agent_role} · {p.session_id} · {p.status}
              </button>
            </li>
          ))}
        </ul>
      </section>
      {selected ? (
        <aside role="dialog" aria-label="Agent Passport details" className="space-y-1 rounded border border-slate-600 bg-slate-900 p-4 text-sm">
          <h4 className="font-semibold">Passport {selected.passport_id}</h4>
          <p>
            packet_sha256: <span className="break-all font-mono">{selected.packet_sha256}</span>
          </p>
          <p>grant_ids: {selected.grant_ids.join(", ") || "none"}</p>
          <p>tools_invoked: {selected.tools_invoked.join(", ") || "none"}</p>
          <p>policy_decisions: {selected.policy_decisions.join(", ") || "none"}</p>
          <p>evidence_refs: {selected.evidence_refs.join(", ") || "none"}</p>
          <p>
            tokens {selected.token_usage} · cost {selected.cost_usd} USD
          </p>
          <button type="button" onClick={() => setSelected(null)} className="rounded bg-slate-700 px-3 py-1">
            Close
          </button>
        </aside>
      ) : null}
      <section aria-label="Time-Machine Replay" className="space-y-2">
        <h3 className="font-semibold">Time-Machine Replay</h3>
        <div className="flex items-center gap-2 text-sm">
          <label htmlFor="fixture-id">Fixture id</label>
          <input
            id="fixture-id"
            className="rounded border border-slate-700 bg-slate-900 px-2 py-1"
            value={fixtureId}
            onChange={(e) => setFixtureId(e.target.value)}
          />
          <button
            type="button"
            disabled={running}
            onClick={() => void runReplay()}
            className="rounded bg-indigo-600 px-3 py-1 font-semibold disabled:opacity-50"
          >
            Run Time-Machine Replay
          </button>
        </div>
        {replayError ? (
          <p role="alert" className="text-red-400">
            {replayError}
          </p>
        ) : null}
        {replay ? (
          <dl data-testid="replay-result" className="grid grid-cols-2 gap-1 text-sm">
            <dt>external_calls_made</dt>
            <dd>{replay.external_calls_made}</dd>
            <dt>trace_digest_match</dt>
            <dd>{String(replay.trace_digest_match)}</dd>
            <dt>steps</dt>
            <dd>{replay.step_count}</dd>
            <dt>total cost (USD)</dt>
            <dd>{replay.total_cost_usd}</dd>
            <dt>replayed mission</dt>
            <dd className="font-mono">{replay.replayed_mission_id}</dd>
          </dl>
        ) : null}
      </section>
    </section>
  );
}
