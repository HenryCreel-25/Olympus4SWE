import type { RunEvent, RunProjection } from "../api/types";
import { publicId } from "./evidenceId";
import { positiveAttempt } from "./taskIncidents";

export type RunEvidence =
  | { view: "events"; seq?: number }
  | { view: "waterfall" }
  | { view: "delivery" };

type EventCount = { count: number; lastSeq?: number };
export type ComparisonHistory = {
  elapsedEnd?: { at: number; seq: number };
  retry: EventCount;
  rejection: EventCount;
  deliverySeq?: number;
};

export function isTerminalRun(status: string) {
  return status === "completed" || status === "failed" || status === "cancelled";
}

/** The caller provides a contiguous event prefix ending at the snapshot's event sequence. */
export function comparisonHistory(events: readonly RunEvent[], projection: RunProjection): ComparisonHistory {
  const summary: ComparisonHistory = { retry: { count: 0 }, rejection: { count: 0 } };
  const leases = new Set<string>();
  for (const event of events) {
    const payload = event.payload ?? {};
    switch (event.event_type) {
      case "run.reopened":
      case "run.revision_requested":
        summary.elapsedEnd = undefined;
        break;
      case "run.status_changed": {
        if (payload.from === payload.to) break;
        const at = Date.parse(event.created_at ?? "");
        summary.elapsedEnd = payload.to === projection.status && isTerminalRun(projection.status) &&
          Number.isFinite(at) ? { at, seq: event.event_seq } : undefined;
        break;
      }
      case "plan.saved":
        leases.clear();
        break;
      case "task.leased": {
        const attempt = positiveAttempt(payload.attempt);
        if (attempt === undefined || attempt < 2 || !publicId(payload.task_id)) break;
        const key = JSON.stringify([payload.task_id, attempt, positiveAttempt(payload.lease_generation)]);
        if (leases.has(key)) break;
        leases.add(key);
        summary.retry = { count: summary.retry.count + 1, lastSeq: event.event_seq };
        break;
      }
      case "task.escape_hatch_rejected":
        summary.rejection = { count: summary.rejection.count + 1, lastSeq: event.event_seq };
        break;
      case "delivery.checks_completed":
        summary.deliverySeq = event.event_seq;
    }
  }
  return summary;
}
