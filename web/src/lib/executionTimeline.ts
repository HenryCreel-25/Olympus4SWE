import type { RunEvent } from "../api/types";
import { publicId } from "./evidenceId";
import { positiveAttempt } from "./taskIncidents";

const executionEnds = new Map([
  ["task.verifying", "进入核验"], ["task.accepted", "任务已验收"],
  ["task.blocked", "任务受阻"], ["task.failed", "任务失败"],
  ["task.requeued", "已重新排队"], ["task.budget_paused", "预算暂停"],
  ["task.cancelled", "任务取消"], ["task.turn_cancelled", "停止本次尝试"],
]);
const deliveryMarkers = new Map([
  ["delivery.checks_completed", "交付检查已结束"], ["product.verified", "产品实机验证已记录"],
  ["post_dag.repair_turn_completed", "交付修复执行结束"], ["post_dag.repair_applied", "交付修复已应用"],
  ["post_dag.repair_rejected", "交付修复被退回"], ["post_dag.repro_rechecked", "交付复验已记录"],
]);

type Point = { seq: number; at: string; us: number; label: string };
type TimelineEvent =
  | { kind: "plan" }
  | { kind: "lease"; point: Point; task: string; attempt: number; generation: number }
  | { kind: "end"; point: Point; task: string; generation: number }
  | { kind: "delivery"; point: Point };

/** Retain the sub-millisecond part of RunEvent timestamps for ordering and overlap. */
function timestamp(value?: string) {
  const parts = value?.match(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d{1,6}))?(?:Z|[+-]\d{2}:\d{2})$/);
  if (!parts || !value) return;
  const us = Date.parse(value) * 1000 + Number((parts[1] ?? "").padEnd(6, "0").slice(3));
  if (Number.isSafeInteger(us)) return { at: value, us };
}

export function timelineEvent(event: RunEvent): TimelineEvent | undefined {
  const type = event.event_type;
  if (type === "plan.saved" || type === "run.reopened" || type === "run.revision_requested") return { kind: "plan" };
  const end = executionEnds.get(type);
  const delivery = deliveryMarkers.get(type);
  if (!end && !delivery && type !== "task.leased") return;
  const time = timestamp(event.created_at);
  if (!time) return;
  const point = { ...time, seq: event.event_seq, label: delivery ?? end ?? "领取执行租约" };
  if (delivery) return { kind: "delivery", point };
  const payload = event.payload ?? {};
  const task = payload.task_id;
  const generation = positiveAttempt(payload.lease_generation);
  if (!publicId(task) || generation === undefined) return;
  if (end) return { kind: "end", point, task, generation };
  const attempt = positiveAttempt(payload.attempt);
  if (attempt !== undefined) return { kind: "lease", point, task, attempt, generation };
}

export type TimelineRow = { start: Point; end?: Point; task?: string; attempt?: number };

/** Rows from the shared history reader are newest first. Pair boundaries in event sequence order. */
export function buildExecutionTimeline(newest: readonly TimelineEvent[]) {
  const active = new Map<string, { generation: number; row: TimelineRow }>();
  const rows: TimelineRow[] = [];
  for (let i = newest.length - 1; i >= 0; i--) {
    const event = newest[i];
    if (event.kind === "plan") {
      active.clear();
    } else if (event.kind === "delivery") {
      rows.push({ start: event.point });
    } else if (event.kind === "lease") {
      if ((active.get(event.task)?.generation ?? 0) >= event.generation) continue;
      const row = { start: event.point, task: event.task, attempt: event.attempt };
      active.set(event.task, { generation: event.generation, row });
      rows.push(row);
    } else {
      const lease = active.get(event.task);
      if (!lease || lease.generation !== event.generation) continue;
      active.delete(event.task);
      // A reversed wall clock cannot establish a duration even though the sequence matches.
      if (event.point.us >= lease.row.start.us) lease.row.end = event.point;
    }
  }

  const boundaries: { us: number; delta: number }[] = [];
  let first = Infinity;
  let last = -Infinity;
  for (const row of rows) {
    first = Math.min(first, row.start.us);
    last = Math.max(last, row.end?.us ?? row.start.us);
    if (row.end && row.end.us > row.start.us) {
      boundaries.push({ us: row.start.us, delta: 1 }, { us: row.end.us, delta: -1 });
    }
  }
  let concurrent = 0;
  let peak = 0;
  // Process ends first at the same time. Adjacent intervals do not overlap.
  boundaries.sort((a, b) => a.us - b.us || a.delta - b.delta);
  for (const edge of boundaries) {
    concurrent += edge.delta;
    peak = Math.max(peak, concurrent);
  }
  rows.sort((a, b) => a.start.us - b.start.us || a.start.seq - b.start.seq);
  return { rows, first, span: rows.length ? last - first : 0, peak, complete: boundaries.length / 2 };
}
