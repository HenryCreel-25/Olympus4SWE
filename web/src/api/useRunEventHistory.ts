import { useEffect, useRef, useState } from "react";

import { fetchRunEvents } from "./client";
import type { RunEvent } from "./types";

type History<Row> = { through: number; rows: Row[] };

/** Consumers are keyed by run ID and can retain their last verified prefix while a read is pending. */
export function useRunEventHistory<Row>(runId: string, latestSeq: number, enabled: boolean,
  project: (event: RunEvent) => Row | undefined) {
  const [history, setHistory] = useState<History<Row> | null>(null);
  const [failedAt, setFailedAt] = useState<number | null>(null);
  const pending = useRef<AbortController | null>(null);

  useEffect(() => () => {
    pending.current?.abort();
    pending.current = null;
  }, [enabled, runId]);

  useEffect(() => {
    if (!enabled || pending.current || failedAt === latestSeq || (history && history.through >= latestSeq)) return;
    const controller = new AbortController();
    const after = history?.through ?? 0;
    // Finish the current read against its original bound even when a newer snapshot arrives.
    pending.current = controller;
    fetchRunEvents(runId, controller.signal, after).then(events => {
      if (controller.signal.aborted) return;
      const prefix = events.filter(event => event.event_seq <= latestSeq);
      if (prefix.length !== latestSeq - after || prefix.some((event, index) =>
        event.run_id !== runId || event.event_seq !== after + index + 1)) throw new Error("Incomplete event history");
      const added: Row[] = [];
      for (const event of prefix) {
        const row = project(event);
        if (row !== undefined) added.push(row);
      }
      pending.current = null;
      setHistory({ through: latestSeq, rows: [...added.reverse(), ...(history?.rows ?? [])] });
    }).catch(() => {
      if (controller.signal.aborted) return;
      pending.current = null;
      setFailedAt(latestSeq);
    });
  }, [enabled, failedAt, history, latestSeq, project, runId]);

  const failed = failedAt === latestSeq;
  return { history, failed, loading: !failed && (history?.through ?? -1) < latestSeq,
    retry: () => setFailedAt(null) };
}
