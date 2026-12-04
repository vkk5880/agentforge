import { useEffect, useState, type FormEvent, type ReactNode } from "react";

import {
  ApiError,
  type AclGrant,
  type AgentForgeApiClient,
  type GraphEdge,
  type GraphNode,
  type ModelOption,
  type PermissionOutcome,
  type RoleSettings,
  type RoleSettingsVersion,
} from "../api/client";
import { useLoad } from "./useLoad";

export type PanelSelection =
  | { type: "node"; node: GraphNode }
  | { type: "edge"; edge: GraphEdge };

export interface NodeSettingsPanelProps {
  client: AgentForgeApiClient;
  missionId: string;
  selection: PanelSelection;
  onClose: () => void;
  /** Called after any successful state change so the graph can refetch. */
  onChanged: () => void;
}

const GRANT_ZONES = ["RESEARCH_LIBRARY", "SUMMARY_NOTES"] as const;
const GATE_STAGES = ["BROAD_RESEARCH", "ARCHITECTURE", "PLANNING", "EXECUTION", "VERIFICATION"] as const;
const AGENT_ROLES = [
  "MASTER",
  "SUBMASTER",
  "RESEARCH_WORKER",
  "VERIFIER",
  "CHALLENGER",
  "IMPLEMENTATION_WORKER",
  "QA_SECURITY",
  "MISSION_GUARDIAN",
];

/** Backend errors are shown verbatim, with the machine code when one is present. */
export function describeError(err: unknown): string {
  if (err instanceof ApiError) {
    return err.code ? `${err.status} ${err.code}: ${err.message}` : `${err.status}: ${err.message}`;
  }
  return err instanceof Error ? err.message : String(err);
}

function aclRole(role: string | null): string | null {
  if (role === null) {
    return null;
  }
  const candidate = role.toUpperCase().replace(/-/g, "_");
  return AGENT_ROLES.includes(candidate) ? candidate : null;
}

function ErrorLine({ message }: { message: string | null }): ReactNode {
  return message === null ? null : (
    <p role="alert" data-testid="panel-error" className="rounded bg-red-950 p-2 text-sm text-red-300">
      {message}
    </p>
  );
}

const inputClass = "w-full rounded border border-slate-700 bg-slate-800 px-2 py-1 text-sm disabled:opacity-50";
const buttonClass = "rounded bg-indigo-600 px-3 py-1 text-sm font-semibold disabled:opacity-50";

export function NodeSettingsPanel({
  client,
  missionId,
  selection,
  onClose,
  onChanged,
}: NodeSettingsPanelProps): ReactNode {
  let title = "Settings";
  let body: ReactNode = null;
  if (selection.type === "edge") {
    title = `Edge: ${selection.edge.kind}`;
    body = <EdgeSection client={client} missionId={missionId} edge={selection.edge} onChanged={onChanged} />;
  } else if (selection.node.kind === "run" && selection.node.role !== null) {
    title = `Agent: ${selection.node.role}`;
    body = (
      <AgentSection
        key={selection.node.role}
        client={client}
        node={selection.node}
        role={selection.node.role}
        onChanged={onChanged}
      />
    );
  } else if (selection.node.kind === "mission") {
    title = "Mission";
    body = <MissionSection client={client} missionId={missionId} onChanged={onChanged} />;
  } else {
    title = selection.node.label;
    body = <p className="text-sm text-slate-300">{selection.node.summary ?? "No editable settings."}</p>;
  }
  return (
    <aside
      data-testid="settings-panel"
      aria-label="Settings panel"
      className="w-96 shrink-0 space-y-3 overflow-y-auto rounded border border-slate-700 bg-slate-900 p-4"
    >
      <div className="flex items-center justify-between">
        <h3 className="text-base font-semibold">{title}</h3>
        <button type="button" aria-label="Close settings panel" onClick={onClose} className="text-slate-400">
          Close
        </button>
      </div>
      {body}
    </aside>
  );
}

function MissionSection({
  client,
  missionId,
  onChanged,
}: {
  client: AgentForgeApiClient;
  missionId: string;
  onChanged: () => void;
}): ReactNode {
  const [stage, setStage] = useState<string>(GATE_STAGES[0]);
  const [result, setResult] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const enforce = (): void => {
    setBusy(true);
    setError(null);
    setResult(null);
    client
      .enforceStageGate(missionId, stage)
      .then(() => {
        setResult(`Stage gate ${stage} enforced.`);
        onChanged();
      })
      .catch((err: unknown) => setError(describeError(err)))
      .finally(() => setBusy(false));
  };
  return (
    <div className="space-y-2">
      <p className="text-sm text-slate-300">Ask the backend to evaluate a stage gate for this mission.</p>
      <label className="block text-sm" htmlFor="gate-stage">
        Stage gate
      </label>
      <select id="gate-stage" className={inputClass} value={stage} onChange={(e) => setStage(e.target.value)}>
        {GATE_STAGES.map((s) => (
          <option key={s} value={s}>
            {s}
          </option>
        ))}
      </select>
      <button type="button" data-testid="enforce-gate" className={buttonClass} disabled={busy} onClick={enforce}>
        Enforce stage gate
      </button>
      {result ? <p role="status" className="text-sm text-emerald-300">{result}</p> : null}
      <ErrorLine message={error} />
    </div>
  );
}

function EdgeSection({
  client,
  missionId,
  edge,
  onChanged,
}: {
  client: AgentForgeApiClient;
  missionId: string;
  edge: GraphEdge;
  onChanged: () => void;
}): ReactNode {
  const [rationale, setRationale] = useState("");
  const [alternative, setAlternative] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setRationale("");
    setAlternative("");
    setError(null);
    setDone(null);
  }, [edge.id]);

  if (edge.kind === "permission_request") {
    const resolve = (outcome: PermissionOutcome): void => {
      setBusy(true);
      setError(null);
      setDone(null);
      const body: { outcome: PermissionOutcome; rationale: string; alternative_summary_path?: string } = {
        outcome,
        rationale,
      };
      if (outcome === "ALTERNATIVE" && alternative.trim() !== "") {
        body.alternative_summary_path = alternative.trim();
      }
      client
        .resolvePermission(missionId, edge.decision_id, body)
        .then((res) => {
          setDone(`Resolved as ${res.outcome} by ${res.resolved_by}.`);
          onChanged();
        })
        .catch((err: unknown) => setError(describeError(err)))
        .finally(() => setBusy(false));
    };
    const disabled = busy || rationale.trim() === "";
    return (
      <div className="space-y-2 text-sm">
        <dl className="space-y-1">
          <dt className="text-slate-400">Request</dt>
          <dd>{edge.action} {edge.zone}/{edge.path}</dd>
          <dt className="text-slate-400">Automatic decision</dt>
          <dd>{edge.decision}: {edge.rationale}</dd>
          <dt className="text-slate-400">State</dt>
          <dd data-testid="permission-state">
            {edge.pending_review
              ? "Pending human review"
              : `Resolved${edge.resolved_decision ? ` as ${edge.resolved_decision}` : ""}${
                  edge.resolved_by ? ` by ${edge.resolved_by}` : ""
                }`}
          </dd>
        </dl>
        {edge.pending_review ? (
          <div className="space-y-2">
            <label className="block" htmlFor="perm-rationale">
              Rationale
            </label>
            <textarea
              id="perm-rationale"
              className={inputClass}
              value={rationale}
              maxLength={2000}
              onChange={(e) => setRationale(e.target.value)}
            />
            <label className="block" htmlFor="perm-alt">
              Alternative summary path (optional)
            </label>
            <input
              id="perm-alt"
              className={inputClass}
              value={alternative}
              onChange={(e) => setAlternative(e.target.value)}
            />
            <div className="flex gap-2">
              <button type="button" data-testid="approve-permission" className={buttonClass} disabled={disabled} onClick={() => resolve("APPROVE")}>
                Approve
              </button>
              <button type="button" data-testid="deny-permission" className={buttonClass} disabled={disabled} onClick={() => resolve("DENY")}>
                Deny
              </button>
              <button type="button" data-testid="alternative-permission" className={buttonClass} disabled={disabled} onClick={() => resolve("ALTERNATIVE")}>
                Alternative
              </button>
            </div>
          </div>
        ) : null}
        {done ? <p role="status" className="text-emerald-300">{done}</p> : null}
        <ErrorLine message={error} />
      </div>
    );
  }
  if (edge.kind === "hub_read" || edge.kind === "hub_write") {
    return (
      <p className="text-sm text-slate-300">
        {edge.kind === "hub_read" ? "Read" : "Write"} {edge.zone}/{edge.path}, {edge.allowed ? "allowed" : "refused"},{" "}
        {edge.count} time(s).
      </p>
    );
  }
  if (edge.kind === "guardian_issue") {
    return (
      <p className="text-sm text-slate-300">
        {edge.severity} issue "{edge.title}" ({edge.issue_status})
      </p>
    );
  }
  return (
    <p className="text-sm text-slate-300">
      {edge.kind === "spawned_by" && edge.inferred
        ? "Inferred link: no record names the parent. It follows from run order and roles."
        : "Recorded link between this agent and the mission."}
    </p>
  );
}

interface Draft {
  budget: string;
  timeout: string;
  retries: string;
  rounds: string;
  model: string;
  reason: string;
}

function toDraft(s: RoleSettings): Draft {
  return {
    budget: s.budget_ceiling_usd,
    timeout: String(s.timeout_seconds),
    retries: String(s.max_retries),
    rounds: String(s.max_challenge_rounds),
    model: s.model ?? "",
    reason: "",
  };
}

function AgentSection({
  client,
  node,
  role,
  onChanged,
}: {
  client: AgentForgeApiClient;
  node: GraphNode;
  role: string;
  onChanged: () => void;
}): ReactNode {
  const settings = useLoad<RoleSettings>((signal) => client.getRoleSettings(role, signal), [client, role]);
  const history = useLoad<RoleSettingsVersion[]>((signal) => client.getRoleHistory(role, signal), [client, role]);
  const models = useLoad<ModelOption[]>((signal) => client.listModels(signal), [client]);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (settings.data !== null) {
      setDraft(toDraft(settings.data));
    }
  }, [settings.data]);

  if (settings.error) {
    return <ErrorLine message={`Could not load settings: ${settings.error}`} />;
  }
  if (settings.data === null || draft === null) {
    return <p>Loading settings…</p>;
  }
  const current = settings.data;
  const set = (patch: Partial<Draft>): void => setDraft({ ...draft, ...patch });

  const save = (e: FormEvent): void => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setSaved(null);
    setConflict(false);
    client
      .updateRoleSettings(role, {
        expected_version: current.version,
        budget_ceiling_usd: draft.budget,
        timeout_seconds: Number(draft.timeout),
        max_retries: Number(draft.retries),
        max_challenge_rounds: Number(draft.rounds),
        model: draft.model === "" ? null : draft.model,
        reason: draft.reason,
      })
      .then((view) => {
        setSaved(`Saved version ${view.version}.`);
        settings.reload();
        history.reload();
        onChanged();
      })
      .catch((err: unknown) => {
        if (err instanceof ApiError && err.code === "SETTINGS_VERSION_CONFLICT") {
          setConflict(true);
        }
        setError(describeError(err));
      })
      .finally(() => setBusy(false));
  };

  return (
    <div className="space-y-4">
      <p className="text-xs text-slate-400">
        {node.label} · version {current.version} ({current.source})
      </p>
      <form onSubmit={save} className="space-y-2" aria-label="Role settings">
        <label className="block text-sm" htmlFor="set-budget">Budget ceiling (USD)</label>
        <input id="set-budget" className={inputClass} value={draft.budget} onChange={(e) => set({ budget: e.target.value })} />
        <label className="block text-sm" htmlFor="set-timeout">Timeout (seconds)</label>
        <input id="set-timeout" type="number" className={inputClass} value={draft.timeout} onChange={(e) => set({ timeout: e.target.value })} />
        <label className="block text-sm" htmlFor="set-retries">Max retries</label>
        <input id="set-retries" type="number" className={inputClass} value={draft.retries} readOnly={!current.max_retries_editable} onChange={(e) => set({ retries: e.target.value })} />
        <label className="block text-sm" htmlFor="set-rounds">Max challenge rounds</label>
        <input id="set-rounds" type="number" className={inputClass} value={draft.rounds} readOnly={!current.max_challenge_rounds_editable} onChange={(e) => set({ rounds: e.target.value })} />
        {!current.max_retries_editable || !current.max_challenge_rounds_editable ? (
          <p data-testid="limits-read-only" className="text-xs text-slate-400">
            {[
              !current.max_retries_editable ? "Max retries" : null,
              !current.max_challenge_rounds_editable ? "Max challenge rounds" : null,
            ]
              .filter((x) => x !== null)
              .join(" and ")}{" "}
            {!current.max_retries_editable && !current.max_challenge_rounds_editable ? "are" : "is"} read-only:
            no loop reads {!current.max_retries_editable && !current.max_challenge_rounds_editable ? "them" : "it"} for
            this role, so a saved change would have no effect.
          </p>
        ) : null}
        <label className="block text-sm" htmlFor="set-model">Model</label>
        <select id="set-model" className={inputClass} value={draft.model} onChange={(e) => set({ model: e.target.value })}>
          <option value="">Default model</option>
          {draft.model !== "" && !(models.data ?? []).some((m) => m.name === draft.model) ? (
            <option value={draft.model}>{draft.model}</option>
          ) : null}
          {(models.data ?? []).map((m) => (
            <option key={m.name} value={m.name}>
              {m.name}
            </option>
          ))}
        </select>
        {models.loading && models.data === null ? (
          <p className="text-xs text-slate-400">Loading models…</p>
        ) : null}
        {models.error ? (
          <p data-testid="models-unavailable" className="text-xs text-amber-300">
            Model list unavailable: {models.error}
          </p>
        ) : null}
        <label className="block text-sm" htmlFor="set-reason">Reason for change</label>
        <input id="set-reason" className={inputClass} value={draft.reason} maxLength={500} onChange={(e) => set({ reason: e.target.value })} />
        <button type="submit" data-testid="save-settings" className={buttonClass} disabled={busy || draft.reason.trim() === ""}>
          Save settings
        </button>
        {saved ? <p role="status" className="text-sm text-emerald-300">{saved}</p> : null}
        {conflict ? (
          <p data-testid="settings-conflict" className="text-sm text-amber-300">
            These settings changed since you opened them. Reload to see the latest version.{" "}
            <button type="button" className="underline" onClick={() => { setConflict(false); setError(null); settings.reload(); }}>
              Reload
            </button>
          </p>
        ) : null}
        <ErrorLine message={error} />
      </form>
      <GrantsSection client={client} role={role} onChanged={onChanged} />
      <section aria-label="Version history">
        <h4 className="text-sm font-semibold">Version history</h4>
        {history.data === null || history.data.length === 0 ? (
          <p className="text-xs text-slate-400">No saved versions yet.</p>
        ) : (
          <ul data-testid="settings-history" className="space-y-1 text-xs">
            {history.data.map((h) => (
              <li key={h.version}>
                v{h.version} by {h.author}: {h.reason} (budget {h.budget_ceiling_usd}, timeout {h.timeout_seconds}s)
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function GrantsSection({
  client,
  role,
  onChanged,
}: {
  client: AgentForgeApiClient;
  role: string;
  onChanged: () => void;
}): ReactNode {
  const grantRole = aclRole(role);
  const guardian = grantRole === "MISSION_GUARDIAN";
  const grants = useLoad<AclGrant[]>((signal) => client.listAclGrants(signal), [client]);
  const [zone, setZone] = useState<string>(GRANT_ZONES[0]);
  const [path, setPath] = useState("");
  const [mode, setMode] = useState<"read" | "write">("read");
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const mine = (grants.data ?? []).filter((g) => g.role === grantRole && !g.revoked);
  const run = (action: Promise<unknown>): void => {
    setBusy(true);
    setError(null);
    action
      .then(() => {
        grants.reload();
        onChanged();
      })
      .catch((err: unknown) => setError(describeError(err)))
      .finally(() => setBusy(false));
  };
  const add = (e: FormEvent): void => {
    e.preventDefault();
    if (grantRole !== null) {
      run(client.createAclGrant({ role: grantRole, zone, path, mode, reason }));
    }
  };
  const locked = guardian || grantRole === null;

  return (
    <section aria-label="Hub grants" className="space-y-2">
      <h4 className="text-sm font-semibold">Knowledge Hub grants</h4>
      {guardian ? (
        <p data-testid="guardian-readonly" className="text-xs text-amber-300">
          The Mission Guardian is monitor-only. It can read the Hub but never write, so grants cannot be changed.
        </p>
      ) : null}
      {grantRole === null ? (
        <p className="text-xs text-slate-400">Grants apply to base agent roles; this role has none to edit.</p>
      ) : null}
      {mine.length === 0 ? (
        <p className="text-xs text-slate-400">No extra grants.</p>
      ) : (
        <ul data-testid="grant-list" className="space-y-1 text-xs">
          {mine.map((g) => (
            <li key={g.id} className="flex items-center justify-between gap-2">
              <span>{g.mode} {g.zone}/{g.path}</span>
              <button
                type="button"
                data-testid={`revoke-grant-${g.id}`}
                aria-label={`Revoke grant ${g.zone}/${g.path}`}
                disabled={locked || busy}
                className="rounded bg-slate-700 px-2 py-0.5 disabled:opacity-50"
                onClick={() => run(client.revokeAclGrant(g.id))}
              >
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={add} className="space-y-1" aria-label="Add grant">
        <label className="block text-xs" htmlFor="grant-zone">Zone</label>
        <select id="grant-zone" disabled={locked} className={inputClass} value={zone} onChange={(e) => setZone(e.target.value)}>
          {GRANT_ZONES.map((z) => (
            <option key={z} value={z}>{z}</option>
          ))}
        </select>
        <label className="block text-xs" htmlFor="grant-path">Path</label>
        <input id="grant-path" disabled={locked} className={inputClass} value={path} onChange={(e) => setPath(e.target.value)} />
        <label className="block text-xs" htmlFor="grant-mode">Mode</label>
        <select id="grant-mode" disabled={locked} className={inputClass} value={mode} onChange={(e) => setMode(e.target.value as "read" | "write")}>
          <option value="read">read</option>
          <option value="write">write</option>
        </select>
        <label className="block text-xs" htmlFor="grant-reason">Reason</label>
        <input id="grant-reason" disabled={locked} className={inputClass} value={reason} onChange={(e) => setReason(e.target.value)} />
        <button type="submit" data-testid="add-grant" className={buttonClass} disabled={locked || busy || path.trim() === "" || reason.trim() === ""}>
          Add grant
        </button>
      </form>
      <ErrorLine message={grants.error ? `Could not load grants: ${grants.error}` : error} />
    </section>
  );
}
