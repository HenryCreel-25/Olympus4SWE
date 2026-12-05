import type { RunEvent } from "../api/types";
import { positiveAttempt, type AttemptRef } from "./taskIncidents";

const leasePhases = new Map<string, LeasePhase>([
  ["task.verifying", "verifying"],
  ["task.accepted", "accepted"],
  ["task.blocked", "failed"],
  ["task.failed", "failed"],
  ["task.requeued", "requeued"],
  ["task.turn_cancelled", "interrupted"],
  ["task.budget_paused", "interrupted"],
  ["task.cancelled", "interrupted"],
]);

type LeasePhase = "verifying" | "accepted" | "failed" | "requeued" | "interrupted";
type RetryPhase = "waiting" | "running" | LeasePhase;
type RetryEvent =
  | { type: "reset" }
  | { type: "requested"; taskId: string; seq: number }
  | { type: "leased"; taskId: string; seq: number; generation: number; attempt: number }
  | { type: "stage"; taskId: string; seq: number; generation: number; phase: LeasePhase };

export type TaskRetry = {
  request: number;
  previous?: AttemptRef;
  lease?: AttemptRef;
  verification?: number;
  result?: number;
  phase: RetryPhase;
};

export function projectRetryEvent(event: RunEvent): RetryEvent | undefined {
  const type = event.event_type;
  if (type === "plan.saved" || type === "run.reopened" || type === "run.revision_requested") {
    return { type: "reset" };
  }
  const payload = event.payload ?? {};
  const taskId = payload.task_id;
  if (typeof taskId !== "string" || !taskId) return;
  const seq = event.event_seq;
  if (type === "task.retried_by_human") return { type: "requested", taskId, seq };

  const generation = positiveAttempt(payload.lease_generation);
  if (generation === undefined) return;
  if (type === "task.leased") {
    const attempt = positiveAttempt(payload.attempt);
    if (attempt !== undefined) return { type: "leased", taskId, seq, generation, attempt };
  } else {
    const phase = leasePhases.get(type);
    if (phase) return { type: "stage", taskId, seq, generation, phase };
  }
}

/** Follow recorded leases for the selected task in the current plan. */
export function latestTaskRetry(newest: readonly RetryEvent[], taskId: string): TaskRetry | undefined {
  let lease: { generation: number; ref: AttemptRef } | undefined;
  let previousFailure: AttemptRef | undefined;
  let retry: TaskRetry | undefined;
  for (let index = newest.length - 1; index >= 0; index--) {
    const event = newest[index];
    if (event.type === "reset") {
      lease = undefined;
      previousFailure = undefined;
      retry = undefined;
      continue;
    }
    if (event.taskId !== taskId) continue;
    if (event.type === "requested") {
      retry = { request: event.seq, previous: previousFailure, phase: "waiting" };
    } else if (event.type === "leased") {
      if (lease && event.generation <= lease.generation) continue;
      lease = { generation: event.generation, ref: { number: event.attempt, seq: event.seq } };
      previousFailure = undefined;
      if (retry && retry.phase !== "accepted" && retry.phase !== "failed") {
        retry = { ...retry, lease: lease.ref, verification: undefined, result: undefined, phase: "running" };
      }
    } else if (lease?.generation === event.generation) {
      if (event.phase === "failed") previousFailure = { ...lease.ref, seq: event.seq };
      if (!retry || retry.lease?.seq !== lease.ref.seq ||
          (retry.phase !== "running" && retry.phase !== "verifying")) continue;
      retry = event.phase === "verifying"
        ? { ...retry, phase: event.phase, verification: event.seq }
        : { ...retry, phase: event.phase, result: event.seq };
    }
  }
  return retry;
}
