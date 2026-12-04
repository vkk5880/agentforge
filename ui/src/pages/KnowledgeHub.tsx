import { useState, type ReactNode } from "react";

import {
  HUB_ZONES,
  type AgentForgeApiClient,
  type HubEntry,
  type HubZoneName,
  type SSEEventEnvelope,
} from "../api/client";
import { safeHref } from "../components/safe";
import { useLoad } from "../components/useLoad";

export interface KnowledgeHubProps {
  missionId: string;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
}

const ZONE_LABEL: Record<HubZoneName, string> = {
  MISSION_CHARTER: "Mission Charter",
  RESEARCH_LIBRARY: "Research Library",
  SUMMARY_NOTES: "Summary Notes",
  SHARED_WATCHLIST: "Shared Watchlist",
  CROSS_AGENT_REQUESTS: "Cross-Agent Research Requests",
  AGENT_LOGS: "Mission & Agent Logs",
  ACCESS_CONTROL_DECISIONS: "Access Control & Decisions",
};

function Evidence({ value }: { value: string }): ReactNode {
  const href = safeHref(value);
  return href === null ? (
    <span className="mr-2 break-all text-slate-400">{value}</span>
  ) : (
    <a className="mr-2 break-all text-indigo-300 underline" href={href} rel="noopener noreferrer" target="_blank">
      {value}
    </a>
  );
}

export function KnowledgeHub({ missionId, client }: KnowledgeHubProps): ReactNode {
  const [zone, setZone] = useState<HubZoneName>("MISSION_CHARTER");
  const [prefix, setPrefix] = useState("");
  const entries = useLoad<HubEntry[]>(
    (signal) => client.getHubZones(missionId, zone, prefix || undefined, signal),
    [client, missionId, zone, prefix],
  );
  const denied = entries.error !== null && /denied|may not|403/i.test(entries.error);

  return (
    <section className="space-y-4">
      <h2 className="text-lg font-semibold">Knowledge Hub</h2>
      <div role="tablist" aria-label="Hub zones" className="flex flex-wrap gap-1">
        {HUB_ZONES.map((name, index) => (
          <button
            key={name}
            role="tab"
            type="button"
            aria-selected={zone === name}
            onClick={() => setZone(name)}
            className={`rounded px-3 py-1 text-xs ${zone === name ? "bg-indigo-600" : "bg-slate-800"}`}
          >
            {index + 1}. {ZONE_LABEL[name]}
          </button>
        ))}
      </div>
      <div className="flex items-center gap-2 text-sm">
        <label htmlFor="branch-filter">Branch path filter</label>
        <input
          id="branch-filter"
          className="rounded border border-slate-700 bg-slate-900 px-2 py-1"
          value={prefix}
          onChange={(e) => setPrefix(e.target.value)}
        />
        <span
          data-testid="acl-badge"
          className={`rounded px-2 py-0.5 text-xs ${
            entries.error === null ? "bg-emerald-700" : denied ? "bg-red-700" : "bg-slate-700"
          }`}
        >
          {entries.error === null ? "ACL: read allowed" : denied ? "ACL: read denied" : "ACL: unknown"}
        </span>
      </div>
      {entries.error ? (
        <p role="alert" className="text-red-400">
          {entries.error}
        </p>
      ) : null}
      {entries.loading ? <p>Loading {ZONE_LABEL[zone]}…</p> : null}
      {!entries.loading && entries.data?.length === 0 ? <p>No entries in this zone.</p> : null}
      <ul aria-label={`${ZONE_LABEL[zone]} entries`} className="space-y-2">
        {(entries.data ?? []).map((entry) => (
          <li key={entry.id} data-testid={`entry-${entry.id}`} className="rounded bg-slate-900 p-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs text-slate-400">{entry.path}</span>
              <strong>{entry.title}</strong>
              {entry.status ? (
                <span data-testid={`status-${entry.id}`} className="rounded bg-slate-700 px-2 py-0.5 text-xs">
                  {entry.status}
                </span>
              ) : null}
              {entry.grant_id ? (
                <span className="rounded bg-indigo-800 px-2 py-0.5 text-xs">GRANT {entry.grant_id}</span>
              ) : null}
            </div>
            <p className="mt-1 whitespace-pre-wrap">{entry.body}</p>
            {entry.evidence_refs.length > 0 ? (
              <p className="mt-1 text-xs">
                {entry.evidence_refs.map((ref) => (
                  <Evidence key={ref} value={ref} />
                ))}
              </p>
            ) : null}
            <p className="mt-1 text-xs text-slate-500">by {entry.author}</p>
          </li>
        ))}
      </ul>
    </section>
  );
}
