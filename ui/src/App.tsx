import { useEffect, useMemo, useState, type ReactNode } from "react";

import { AgentForgeApiClient, subscribeMissionStream, type MissionRecord, type SSEEventEnvelope } from "./api/client";
import { Layout, type ConnectionState, type NavSectionId } from "./components/Layout";
import { AgentNetwork } from "./pages/AgentNetwork";
import { GuardianAndLogs } from "./pages/GuardianAndLogs";
import { IssueAndPermissionCenter } from "./pages/IssueAndPermissionCenter";
import { KnowledgeHub } from "./pages/KnowledgeHub";
import { MissionControl } from "./pages/MissionControl";
import { TaskExplorer } from "./pages/TaskExplorer";
import { VerificationAndReplay } from "./pages/VerificationAndReplay";
import { WorkforceTree } from "./pages/WorkforceTree";

const MAX_EVENTS = 500;

export function App(): ReactNode {
  const client = useMemo(() => new AgentForgeApiClient(""), []);
  const [route, setRoute] = useState<NavSectionId>("mission");
  const [missions, setMissions] = useState<MissionRecord[]>([]);
  const [missionId, setMissionId] = useState<string | null>(null);
  const [events, setEvents] = useState<SSEEventEnvelope[]>([]);
  const [connection, setConnection] = useState<ConnectionState>("offline");

  useEffect(() => {
    const controller = new AbortController();
    client
      .listMissions(controller.signal)
      .then(setMissions)
      .catch(() => setMissions([]));
    return () => controller.abort();
  }, [client, missionId]);

  useEffect(() => {
    setEvents([]);
    if (missionId === null) {
      setConnection("offline");
      return undefined;
    }
    setConnection("reconnecting");
    return subscribeMissionStream(
      missionId,
      (ev) => {
        if (ev.event_type !== "heartbeat") {
          setEvents((prev) => [...prev, ev].slice(-MAX_EVENTS));
        }
      },
      () => setConnection("reconnecting"),
      () => setConnection("connected"),
    );
  }, [missionId]);

  const stage = missions.find((m) => m.mission_id === missionId)?.stage ?? null;
  const page = ((): ReactNode => {
    if (route === "mission") {
      return (
        <MissionControl
          missionId={missionId}
          client={client}
          latestEvents={events}
          onMissionCreated={setMissionId}
        />
      );
    }
    if (missionId === null) {
      return <p>Select or start a mission to use this view.</p>;
    }
    const props = { missionId, client, latestEvents: events };
    switch (route) {
      case "workforce":
        return <WorkforceTree {...props} />;
      case "tasks":
        return <TaskExplorer {...props} />;
      case "hub":
        return <KnowledgeHub {...props} />;
      case "governance":
        return <IssueAndPermissionCenter {...props} />;
      case "verification":
        return <VerificationAndReplay {...props} />;
      case "network":
        return <AgentNetwork {...props} />;
      default:
        return <GuardianAndLogs {...props} />;
    }
  })();

  return (
    <Layout
      activeRoute={route}
      missionId={missionId}
      connectionState={connection}
      stage={stage}
      missions={missions}
      onNavigate={setRoute}
      onSelectMission={setMissionId}
    >
      {page}
    </Layout>
  );
}
