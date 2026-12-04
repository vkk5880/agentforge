import { useState, type ReactNode } from "react";

import {
  ISSUE_STATUSES,
  type AgentForgeApiClient,
  type IssueRecord,
  type IssueStatus,
  type PermissionDecision,
  type SSEEventEnvelope,
} from "../api/client";
import { countEvents, useLoad } from "../components/useLoad";

export interface IssueAndPermissionCenterProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

const CLOSED: IssueStatus[] = ["RESOLVED", "WAIVED"];

interface Loaded {
  issues: IssueRecord[];
  decisions: PermissionDecision[];
}

const OUTCOME_TONE: Record<PermissionDecision["outcome"], string> = {
  APPROVE: "bg-emerald-700",
  DENY: "bg-red-700",
  ALTERNATIVE: "bg-amber-600",
};

export function IssueAndPermissionCenter({
  missionId,
  client,
  latestEvents,
}: IssueAndPermissionCenterProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, ["issue_updated", "permission_decided"]);
  const loaded = useLoad<Loaded>(
    async (signal) => ({
      issues: await client.listIssues(missionId, signal),
      decisions: await client.listPermissionDecisions(missionId, signal),
    }),
    [client, missionId, refreshKey],
  );
  const [status, setStatus] = useState<IssueStatus | "ALL">("ALL");
  const [mandatoryOnly, setMandatoryOnly] = useState(false);

  if (loaded.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load governance data: {loaded.error}
      </p>
    );
  }
  if (loaded.data === null) {
    return <p>Loading issues and permissions…</p>;
  }
  const { issues, decisions } = loaded.data;
  const shown = issues.filter(
    (i) => (status === "ALL" || i.status === status) && (!mandatoryOnly || i.severity === "MANDATORY"),
  );
  const blockers = issues.filter((i) => i.severity === "MANDATORY" && !CLOSED.includes(i.status));
  const blockerIds = new Set(blockers.map((i) => i.issue_id));

  return (
    <section className="space-y-5">
      <h2 className="text-lg font-semibold">Issues &amp; Permissions</h2>
      {blockers.length > 0 ? (
        <div role="alert" data-testid="gate-banner" className="rounded border border-red-500 bg-red-950 p-3 text-sm">
          Master Stage Gate blocked by {blockers.length} unresolved mandatory{" "}
          {blockers.length === 1 ? "issue" : "issues"}: {blockers.map((b) => b.issue_id).join(", ")}
        </div>
      ) : (
        <div data-testid="gate-banner" className="rounded border border-emerald-600 bg-emerald-950 p-3 text-sm">
          No mandatory issue is blocking the Master Stage Gate.
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <label htmlFor="status-filter">Status</label>
        <select
          id="status-filter"
          className="rounded border border-slate-700 bg-slate-800 px-2 py-1"
          value={status}
          onChange={(e) => setStatus(e.target.value as IssueStatus | "ALL")}
        >
          <option value="ALL">All states</option>
          {ISSUE_STATUSES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <label className="flex items-center gap-1">
          <input type="checkbox" checked={mandatoryOnly} onChange={(e) => setMandatoryOnly(e.target.checked)} />
          Mandatory only
        </label>
      </div>
      <div className="grid gap-3 md:grid-cols-5">
        {ISSUE_STATUSES.map((s) => {
          const column = shown.filter((i) => i.status === s);
          return (
            <section key={s} aria-label={`${s} issues`} data-testid={`column-${s}`} className="rounded border border-slate-700 p-2">
              <h3 className="text-xs font-semibold">
                {s} ({column.length})
              </h3>
              <ul className="mt-2 space-y-2">
                {column.map((issue) => (
                  <li
                    key={issue.issue_id}
                    data-testid={`issue-${issue.issue_id}`}
                    data-blocking={blockerIds.has(issue.issue_id)}
                    className={`rounded p-2 text-xs ${
                      blockerIds.has(issue.issue_id) ? "bg-red-950 ring-1 ring-red-500" : "bg-slate-900"
                    }`}
                  >
                    <p className="font-semibold">{issue.title}</p>
                    <p className="text-slate-400">
                      {issue.issue_type} · {issue.severity}
                    </p>
                    {issue.assigned_role ? (
                      <span className="rounded bg-indigo-800 px-1.5 py-0.5">routed to {issue.assigned_role}</span>
                    ) : null}
                  </li>
                ))}
              </ul>
            </section>
          );
        })}
      </div>
      <section aria-label="Permission Agent decisions" className="space-y-3">
        <h3 className="font-semibold">Permission Agent decisions</h3>
        {decisions.length === 0 ? <p className="text-sm">No permission decisions yet.</p> : null}
        {decisions.map((d) => (
          <article
            key={d.decision_id}
            data-testid={`decision-${d.decision_id}`}
            data-outcome={d.outcome}
            className="space-y-1 rounded border border-slate-700 p-3 text-sm"
          >
            <div className="flex items-center gap-2">
              <span className={`rounded px-2 py-0.5 text-xs font-bold ${OUTCOME_TONE[d.outcome]}`}>{d.outcome}</span>
              <span className="font-mono text-xs">Request {d.request_id}</span>
              {d.requires_human_approval ? (
                <span className="rounded bg-amber-600 px-2 py-0.5 text-xs">human approval required</span>
              ) : null}
            </div>
            <p>
              <strong>{d.outcome === "DENY" ? "Denial Reason" : "Rationale"}:</strong> {d.rationale}
            </p>
            {d.alternative_summary_path ? (
              <p className="rounded bg-slate-900 p-2">
                <strong>Safe Verified Alternative Summary:</strong> {d.alternative_summary_path}
              </p>
            ) : null}
            {d.issued_grant_id ? <p className="text-xs text-indigo-300">Grant {d.issued_grant_id}</p> : null}
          </article>
        ))}
      </section>
    </section>
  );
}
