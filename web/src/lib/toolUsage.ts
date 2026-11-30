import type { RunEvent } from "../api/types";
import { publicActor, publicId } from "./evidenceId";

type ToolOutcome = "ok" | "error" | "denied" | "unknown";

export function toolCompletion(event: RunEvent) {
  if (event.event_type !== "agent.tool_finished") return;
  const payload = event.payload ?? {};
  const status = payload.status;
  const outcome: ToolOutcome = status === "ok" || status === "error" || status === "denied"
    ? status : "unknown";
  const duration = payload.duration_ms;
  return {
    seq: event.event_seq,
    tool: publicId(payload.tool) ? payload.tool : undefined,
    actor: publicActor(event.actor),
    task: publicId(payload.task_id) ? payload.task_id : undefined,
    outcome,
    // Durable milestones also use 0 when an adapter has no measurement.
    timedMs: typeof duration === "number" && Number.isSafeInteger(duration) && duration > 0
      ? duration : undefined,
  };
}

export type ToolCompletion = NonNullable<ReturnType<typeof toolCompletion>>;

type Usage = Record<ToolOutcome, number> & { count: number; totalMs: number; timed: number };
type ToolRow = Usage & { tool?: string; latestSeq: number };

const emptyUsage = (): Usage => ({ count: 0, ok: 0, error: 0, denied: 0, unknown: 0, totalMs: 0, timed: 0 });

function add(usage: Usage, call: ToolCompletion) {
  usage.count++;
  usage[call.outcome]++;
  if (call.timedMs !== undefined) {
    usage.timed++;
    usage.totalMs += call.timedMs;
  }
}

export function summarizeTools(events: readonly ToolCompletion[]) {
  const totals = emptyUsage();
  const groups = new Map<string | undefined, ToolRow>();
  for (const call of events) {
    let row = groups.get(call.tool);
    if (!row) {
      row = { ...emptyUsage(), tool: call.tool, latestSeq: call.seq };
      groups.set(call.tool, row);
    }
    add(totals, call);
    add(row, call);
    row.latestSeq = Math.max(row.latestSeq, call.seq);
  }
  const rows = [...groups.values()].sort((a, b) =>
    b.totalMs - a.totalMs || b.count - a.count || (a.tool ?? "").localeCompare(b.tool ?? ""));
  return { totals, rows };
}
