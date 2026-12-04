import type { ReactNode } from "react";

import type { MissionRecord } from "../api/client";

export type NavSectionId =
  | "mission"
  | "workforce"
  | "tasks"
  | "hub"
  | "governance"
  | "verification"
  | "guardian"
  | "network";

export type ConnectionState = "connected" | "reconnecting" | "offline";

export const NAV_ITEMS: { id: NavSectionId; label: string; path: string }[] = [
  { id: "mission", label: "Mission Control", path: "/" },
  { id: "workforce", label: "Agent Workforce", path: "/workforce" },
  { id: "tasks", label: "Task Explorer", path: "/tasks" },
  { id: "hub", label: "Knowledge Hub", path: "/hub" },
  { id: "governance", label: "Issues & Permissions", path: "/governance" },
  { id: "verification", label: "Verification & Replay", path: "/verification" },
  { id: "guardian", label: "Guardian & Logs", path: "/guardian" },
  { id: "network", label: "Agent Network", path: "/network" },
];

const BADGE: Record<ConnectionState, { label: string; tone: string }> = {
  connected: { label: "Live: connected", tone: "bg-emerald-600 text-white" },
  reconnecting: { label: "Live: reconnecting", tone: "bg-amber-500 text-black" },
  offline: { label: "Live: offline", tone: "bg-slate-600 text-white" },
};

export interface LayoutProps {
  activeRoute: NavSectionId;
  missionId: string | null;
  connectionState: ConnectionState;
  children: ReactNode;
  stage?: string | null;
  missions?: MissionRecord[];
  onNavigate?: (section: NavSectionId) => void;
  onSelectMission?: (missionId: string | null) => void;
}

export function Layout({
  activeRoute,
  missionId,
  connectionState,
  children,
  stage = null,
  missions = [],
  onNavigate,
  onSelectMission,
}: LayoutProps): ReactNode {
  const badge = BADGE[connectionState];
  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-900 px-6 py-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-xl font-bold tracking-tight">AgentForge Mission Control</h1>
            <p className="text-xs text-slate-400">
              Context-Isolated Fresh Sessions · Backend-Enforced ACL · Monitor-Only Guardian
            </p>
          </div>
          <div className="flex items-center gap-3">
            <label className="text-sm text-slate-300" htmlFor="mission-switcher">
              Active mission
            </label>
            <select
              id="mission-switcher"
              className="rounded border border-slate-700 bg-slate-800 px-2 py-1 text-sm"
              value={missionId ?? ""}
              onChange={(e) => onSelectMission?.(e.target.value === "" ? null : e.target.value)}
            >
              <option value="">No mission selected</option>
              {missions.map((m) => (
                <option key={m.mission_id} value={m.mission_id}>
                  {m.title}
                </option>
              ))}
            </select>
            {stage ? (
              <span
                data-testid="stage-pill"
                className="rounded-full bg-indigo-600 px-3 py-1 text-xs font-semibold"
              >
                {stage}
              </span>
            ) : null}
            <span
              role="status"
              data-testid="connection-badge"
              data-state={connectionState}
              className={`rounded-full px-3 py-1 text-xs font-semibold ${badge.tone}`}
            >
              {badge.label}
            </span>
          </div>
        </div>
      </header>
      <div className="flex">
        <nav aria-label="Mission Control sections" className="w-56 shrink-0 border-r border-slate-800 p-3">
          <ul className="space-y-1">
            {NAV_ITEMS.map((item) => {
              const active = item.id === activeRoute;
              return (
                <li key={item.id}>
                  <button
                    type="button"
                    aria-current={active ? "page" : undefined}
                    onClick={() => onNavigate?.(item.id)}
                    className={`w-full rounded px-3 py-2 text-left text-sm ${
                      active ? "bg-indigo-600 font-semibold" : "text-slate-300 hover:bg-slate-800"
                    }`}
                  >
                    {item.label}
                  </button>
                </li>
              );
            })}
          </ul>
        </nav>
        <main className="min-w-0 flex-1 p-6">{children}</main>
      </div>
    </div>
  );
}

export const MissionControlShell = Layout;
