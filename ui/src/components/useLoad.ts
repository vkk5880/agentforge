import { useCallback, useEffect, useState } from "react";

import type { SSEEventEnvelope, SSEEventType } from "../api/client";

export interface LoadState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/** Load data for a view and cancel the request when the inputs change or the view unmounts. */
export function useLoad<T>(
  loader: (signal: AbortSignal) => Promise<T>,
  deps: readonly unknown[],
): LoadState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [version, setVersion] = useState(0);
  const reload = useCallback(() => setVersion((v) => v + 1), []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    loader(controller.signal)
      .then((value) => {
        setData(value);
        setError(null);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        setData(null);
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      });
    return () => controller.abort();
  }, [...deps, version]);

  return { data, error, loading, reload };
}

/** Number of events of the given types for a mission; use it as a refetch key. */
export function countEvents(
  events: SSEEventEnvelope[],
  missionId: string | null,
  types: readonly SSEEventType[],
): number {
  return events.filter((e) => e.mission_id === missionId && types.includes(e.event_type)).length;
}

export function payloadText(event: SSEEventEnvelope, key: string): string | null {
  const value = event.payload[key];
  return typeof value === "string" ? value : null;
}
