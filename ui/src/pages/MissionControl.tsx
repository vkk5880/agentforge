import { useState, type ReactNode } from "react";

import type {
  AgentForgeApiClient,
  MissionRecord,
  MissionStage,
  SSEEventEnvelope,
} from "../api/client";
import { countEvents, payloadText, useLoad } from "../components/useLoad";

export const PIPELINE_STAGES: MissionStage[] = [
  "DRAFT",
  "CLARIFYING",
  "AWAITING_CHARTER_APPROVAL",
  "CHARTER_APPROVED",
  "BROAD_RESEARCH",
  "ARCHITECTURE",
  "PLANNING",
  "EXECUTION",
  "VERIFICATION",
  "COMPLETED",
];

export interface MissionControlProps {
  missionId: string | null;
  client: AgentForgeApiClient;
  latestEvents: SSEEventEnvelope[];
  onMissionCreated?: (missionId: string) => void;
}

function latestStage(events: SSEEventEnvelope[], missionId: string): string | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (event && event.mission_id === missionId && event.event_type === "stage_changed") {
      return payloadText(event, "stage");
    }
  }
  return null;
}

export function MissionControl({
  missionId,
  client,
  latestEvents,
  onMissionCreated,
}: MissionControlProps): ReactNode {
  const refreshKey = countEvents(latestEvents, missionId, ["stage_changed"]);
  const mission = useLoad<MissionRecord | null>(
    (signal) => (missionId === null ? Promise.resolve(null) : client.getMission(missionId, signal)),
    [client, missionId, refreshKey],
  );
  const [objective, setObjective] = useState("");
  const [constraints, setConstraints] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<void>): Promise<void> {
    setBusy(true);
    setFormError(null);
    try {
      await action();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function submitIntake(): Promise<void> {
    const text = objective.trim();
    if (text === "") {
      setFormError("Describe the mission before submitting.");
      return;
    }
    await run(async () => {
      const created = await client.createMission({
        title: (text.split("\n")[0] ?? text).trim().slice(0, 80),
        raw_request: text,
        constraints: constraints
          .split("\n")
          .map((c) => c.trim())
          .filter((c) => c !== ""),
      });
      setObjective("");
      setConstraints("");
      onMissionCreated?.(created.mission_id);
    });
  }

  async function submitAnswers(record: MissionRecord): Promise<void> {
    const payload = record.pending_questions.map((q) => ({
      question_id: q.question_id,
      answer: (answers[q.question_id] ?? "").trim(),
    }));
    if (payload.some((p) => p.answer === "")) {
      setFormError("Answer every clarification question before submitting.");
      return;
    }
    await run(async () => {
      await client.submitClarification(record.mission_id, payload);
      setAnswers({});
      mission.reload();
    });
  }

  async function approve(record: MissionRecord): Promise<void> {
    const version = record.charter?.version;
    await run(async () => {
      await client.approveCharter(record.mission_id, "mission-control-user", version);
      mission.reload();
    });
  }

  if (missionId === null) {
    return (
      <section aria-labelledby="intake-heading" className="max-w-2xl space-y-3">
        <h2 id="intake-heading" className="text-lg font-semibold">
          Start a mission
        </h2>
        <label className="block text-sm" htmlFor="mission-objective">
          Mission objective
        </label>
        <textarea
          id="mission-objective"
          className="h-32 w-full rounded border border-slate-700 bg-slate-900 p-2"
          value={objective}
          onChange={(e) => setObjective(e.target.value)}
        />
        <label className="block text-sm" htmlFor="mission-constraints">
          Constraints (one per line)
        </label>
        <textarea
          id="mission-constraints"
          className="h-20 w-full rounded border border-slate-700 bg-slate-900 p-2"
          value={constraints}
          onChange={(e) => setConstraints(e.target.value)}
        />
        {formError ? (
          <p role="alert" className="text-sm text-red-400">
            {formError}
          </p>
        ) : null}
        <button
          type="button"
          disabled={busy}
          onClick={() => void submitIntake()}
          className="rounded bg-indigo-600 px-4 py-2 text-sm font-semibold disabled:opacity-50"
        >
          Submit mission
        </button>
      </section>
    );
  }

  if (mission.error) {
    return (
      <p role="alert" className="text-red-400">
        Could not load mission: {mission.error}
      </p>
    );
  }
  const record = mission.data;
  if (record === null) {
    return <p>Loading mission…</p>;
  }
  const live = latestStage(latestEvents, record.mission_id);
  const stage = live ?? record.stage;
  const reached = PIPELINE_STAGES.indexOf(stage as MissionStage);

  return (
    <section className="space-y-5">
      <header className="flex items-center gap-3">
        <h2 className="text-lg font-semibold">{record.title}</h2>
        <span data-testid="mission-stage" className="rounded-full bg-indigo-600 px-3 py-1 text-xs">
          {stage}
        </span>
      </header>
      <p className="text-sm text-slate-300">{record.raw_request}</p>
      <ol aria-label="Pipeline progress" className="flex flex-wrap gap-2">
        {PIPELINE_STAGES.map((name, index) => (
          <li
            key={name}
            data-testid={`stage-${name}`}
            data-state={index < reached ? "done" : index === reached ? "current" : "pending"}
            aria-current={index === reached ? "step" : undefined}
            className={`rounded px-2 py-1 text-xs ${
              index < reached
                ? "bg-emerald-800"
                : index === reached
                  ? "bg-indigo-600 font-bold"
                  : "bg-slate-800 text-slate-400"
            }`}
          >
            {name}
          </li>
        ))}
      </ol>
      {formError ? (
        <p role="alert" className="text-sm text-red-400">
          {formError}
        </p>
      ) : null}
      {record.pending_questions.length > 0 ? (
        <div className="space-y-3 rounded border border-slate-700 p-4">
          <h3 className="font-semibold">Clarifier questions</h3>
          {record.pending_questions.map((q) => (
            <div key={q.question_id}>
              <label htmlFor={`answer-${q.question_id}`} className="block text-sm">
                {q.question}
              </label>
              <p className="text-xs text-slate-400">{q.rationale}</p>
              <input
                id={`answer-${q.question_id}`}
                className="mt-1 w-full rounded border border-slate-700 bg-slate-900 p-2"
                value={answers[q.question_id] ?? ""}
                onChange={(e) => setAnswers({ ...answers, [q.question_id]: e.target.value })}
              />
            </div>
          ))}
          <button
            type="button"
            disabled={busy}
            onClick={() => void submitAnswers(record)}
            className="rounded bg-indigo-600 px-4 py-2 text-sm font-semibold disabled:opacity-50"
          >
            Submit answers
          </button>
        </div>
      ) : null}
      {record.charter ? (
        <article aria-label="Mission Charter" className="space-y-2 rounded border border-slate-700 p-4">
          <h3 className="font-semibold">
            Mission Charter <span data-testid="charter-version">v{record.charter.version}</span>
          </h3>
          <p className="text-sm">{record.charter.objective}</p>
          <ul className="list-disc pl-5 text-sm">
            {record.charter.requirements.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
          <h4 className="text-sm font-semibold">Acceptance criteria</h4>
          <ul className="list-disc pl-5 text-sm">
            {record.charter.acceptance_criteria.map((a) => (
              <li key={a}>{a}</li>
            ))}
          </ul>
          {record.charter.approved_at ? (
            <p className="text-sm text-emerald-400">Approved by {record.charter.approved_by}</p>
          ) : (
            <button
              type="button"
              disabled={busy}
              onClick={() => void approve(record)}
              className="rounded bg-emerald-600 px-4 py-2 text-sm font-semibold disabled:opacity-50"
            >
              Approve charter
            </button>
          )}
        </article>
      ) : null}
    </section>
  );
}
