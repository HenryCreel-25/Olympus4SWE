import type { RunProjection } from "../api/types";

const DISPATCH_LABELS = {
  queued: "就绪待派发",
  waiting: "等待前置验收",
  blocked: "依赖受阻",
  budget: "预算暂停",
  paused: "调度已暂停",
} as const;

export type DispatchState = {
  kind: keyof typeof DISPATCH_LABELS;
  label: (typeof DISPATCH_LABELS)[keyof typeof DISPATCH_LABELS];
  dependencies: string[];
};

export function taskDispatchStates(projection: RunProjection): Map<string, DispatchState> {
  const states = new Map<string, DispatchState>();
  if (!projection.plan_approved || projection.blueprint_completed ||
      !["running", "awaiting_human", "paused"].includes(projection.status)) return states;

  const accepted = new Set(
    projection.dag.nodes.filter(task => task.status === "accepted").map(task => task.task_id),
  );
  const hold = projection.hitl_banner?.kind === "budget_exhausted" ? "budget"
    : projection.status === "paused" ? "paused" : "queued";
  for (const task of projection.dag.nodes) {
    if (task.status !== "waiting" && task.status !== "ready") continue;
    const failed = task.blocked_by || [];
    const unmet = (task.depends_on || []).filter(id => !accepted.has(id));
    const kind = failed.length ? "blocked" : unmet.length ? "waiting" : hold;
    states.set(task.task_id, {
      kind, label: DISPATCH_LABELS[kind], dependencies: failed.length ? failed : unmet,
    });
  }
  return states;
}
