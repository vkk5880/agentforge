import type { ReactNode } from "react";

import type {
  AgentForgeApiClient,
  AgentLog,
  GuardianStatus,
  SSEEventEnvelope,
} from "../api/client";
import { percentOf } from "../components/safe";
import { countEvents, payloadText, useLoad } from "../components/useLoad";

export interface GuardianAndLogsProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

interface Loaded {
  status: GuardianStatus;
  logs: AgentLog[];
}

interface AlertRow {
  key: string;
  finding_type: string;
  summary: string;
  issue_id: string | null;
}

export function GuardianAndLogs({ missionId, client, latestEvents }: GuardianAndLogsProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, ["guardian_alert", "passport_recorded"]);
  const loaded = useLoad<Loaded>(
    async (signal) => ({
      status: await client.getGuardianStatus(missionId, signal),
      logs: await client.listAgentLogs(missionId, signal),
    }),
    [client, missionId, refreshKey],
  );

  if (loaded.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load guardian data: {loaded.error}
      </p>
    );
  }
  if (loaded.data === null) {
    return <p>Loading guardian data…</p>;
  }
  const { status, logs } = loaded.data;
  const issueByAlert = new Map<string, string>();
  for (const issue of status.guardian_issues) {
    for (const ref of issue.evidence_refs) {
      if (ref.startsWith("guardian-alert:")) {
        issueByAlert.set(ref.slice("guardian-alert:".length), issue.issue_id);
      }
    }
  }
  const rows = new Map<string, AlertRow>();
  for (const alert of status.alerts) {
    rows.set(alert.alert_id, {
      key: alert.alert_id,
      finding_type: alert.finding_type,
      summary: alert.summary,
      issue_id: issueByAlert.get(alert.alert_id) ?? null,
    });
  }
  const seen = new Set<string>();
  for (const event of latestEvents) {
    if (event.mission_id !== missionId || event.event_type !== "guardian_alert" || seen.has(event.event_id)) {
      continue;
    }
    seen.add(event.event_id);
    const alertId = payloadText(event, "alert_id") ?? event.event_id;
    const existing = rows.get(alertId);
    rows.set(alertId, {
      key: alertId,
      finding_type: payloadText(event, "finding_type") ?? existing?.finding_type ?? "UNKNOWN",
      summary: payloadText(event, "summary") ?? existing?.summary ?? "",
      issue_id: payloadText(event, "issue_id") ?? existing?.issue_id ?? null,
    });
  }
  const completions: string[] = logs.map((l) => `[${l.role}] ${l.completed_summary}`);
  const liveSeen = new Set<string>();
  for (const event of latestEvents) {
    if (event.mission_id === missionId && event.event_type === "agent_completed" && !liveSeen.has(event.event_id)) {
      liveSeen.add(event.event_id);
      completions.push(
        `[${payloadText(event, "agent_role") ?? "agent"}] ${payloadText(event, "summary") ?? "completed"}`,
      );
    }
  }
  const cost = status.cost;
  const percent = percentOf(cost.total_cost_usd, cost.budget_ceiling_usd);

  return (
    <section className="space-y-5">
      <h2 className="text-lg font-semibold">Guardian &amp; Logs</h2>
      <div
        data-testid="authority-banner"
        data-authority={status.authority}
        className="rounded border border-amber-500 bg-amber-950 p-3 text-sm font-semibold"
      >
        MONITOR-ONLY (NO WRITE ACCESS) · READ / REPORT-ONLY: the Guardian inspects state and opens issues. It
        never edits charters, notes, tasks, permissions or code.
      </div>
      <section aria-label="Guardian alerts" className="space-y-2">
        <h3 className="font-semibold">Alerts</h3>
        {rows.size === 0 ? <p className="text-sm">No alerts. The mission is on track.</p> : null}
        {[...rows.values()].map((row) => (
          <article key={row.key} data-testid={`alert-${row.key}`} className="rounded bg-slate-900 p-3 text-sm">
            <span className="rounded bg-amber-600 px-2 py-0.5 text-xs font-bold">{row.finding_type}</span>
            <p className="mt-1">{row.summary}</p>
            <p className="text-xs text-slate-400">
              {row.issue_id ? `Opened issue ${row.issue_id}` : "No issue opened yet"}
            </p>
          </article>
        ))}
      </section>
      <section aria-label="Budget" className="space-y-1 text-sm">
        <h3 className="font-semibold">CostTracker budget</h3>
        <p data-testid="cost-total">
          {cost.total_cost_usd} USD of {cost.budget_ceiling_usd ?? "no ceiling"} USD
          {cost.remaining_usd !== null ? ` (${cost.remaining_usd} USD remaining)` : ""}
        </p>
        <p>
          {cost.total_prompt_tokens} prompt tokens · {cost.total_completion_tokens} completion tokens ·{" "}
          {cost.entries} runs
        </p>
        <div
          role="progressbar"
          aria-label="Budget used"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          className="h-2 w-64 rounded bg-slate-800"
        >
          <div className={`h-2 rounded ${cost.over_budget ? "bg-red-500" : "bg-emerald-500"}`} style={{ width: `${percent}%` }} />
        </div>
        {cost.over_budget ? <p className="font-semibold text-red-400">Budget ceiling exceeded</p> : null}
      </section>
      <section aria-label="Completion logs" className="space-y-1">
        <h3 className="font-semibold">Agent completion logs</h3>
        {completions.length === 0 ? <p className="text-sm">No completion logs yet.</p> : null}
        <ol className="space-y-1 text-sm">
          {completions.map((line, index) => (
            <li key={`${index}-${line}`} className="rounded bg-slate-900 px-2 py-1">
              {line}
            </li>
          ))}
        </ol>
      </section>
    </section>
  );
}
