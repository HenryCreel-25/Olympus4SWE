import type { RunEvent } from "../api/types";
import { publicActor, publicEvidenceSummary, publicId } from "./evidenceId";
import { classifyMilestone } from "./replayMilestones";
import { positiveAttempt } from "./taskIncidents";
import { toolCompletion } from "./toolUsage";

const phases = new Map([
  ["run.created", "运行已创建"], ["spec.saved", "需求规格已保存"],
  ["design.saved", "设计规格已保存"], ["plan.saved", "任务计划已保存"],
]);
const routine = new Map([
  ["agent.swimlane", "Agent 泳道记录"], ["budget.reserved", "预留模型调用"],
  ["budget.settled", "模型调用已结算"], ["task.leased", "任务执行已开始"],
  ["agent.tool_finished", "工具调用已结束"],
]);

/** Project a public record once. Search, display and copy all use this same allowlist. */
export function eventEvidence(event: RunEvent) {
  const p = event.payload ?? {};
  const type = publicId(event.event_type) ? event.event_type : undefined;
  const milestone = classifyMilestone(event);
  const phase = type ? phases.get(type) : undefined;
  const date = event.created_at ? Date.parse(event.created_at) : NaN;
  const tool = toolCompletion(event);
  const record = {
    event_seq: event.event_seq,
    event_type: type,
    stage: publicId(event.stage) ? event.stage : undefined,
    actor: publicActor(event.actor),
    task_id: publicId(p.task_id) ? p.task_id : undefined,
    created_at: Number.isFinite(date) ? new Date(date).toISOString() : undefined,
    attempt: positiveAttempt(type === "agent.swimlane" ? p.attempts : p.attempt),
    lease_generation: positiveAttempt(p.lease_generation),
    tool: tool?.tool,
    tool_outcome: tool?.outcome,
    tool_duration_ms: tool?.timedMs,
    target_id: type === "approval.recorded" && publicId(p.target_id) ? p.target_id : undefined,
    decision: type === "approval.recorded" &&
      (p.decision === "approved" || p.decision === "rejected" || p.decision === "accept_risk") ? p.decision : undefined,
    passed: (type === "review.verdict_recorded" || type === "check.command_completed" || type === "product.verified") &&
      typeof p.passed === "boolean" ? p.passed : undefined,
    summary: type === "agent.swimlane" ? publicEvidenceSummary(p.summary) : undefined,
  };
  return { record, keyEvent: Boolean(milestone || phase), category: milestone?.[0],
    label: milestone?.[1] ?? phase ?? (type ? routine.get(type) : undefined) };
}
