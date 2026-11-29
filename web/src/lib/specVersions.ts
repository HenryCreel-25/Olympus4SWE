import type { RunEvent } from "../api/types";
import { publicActor, publicId } from "./evidenceId";
import { positiveAttempt } from "./taskIncidents";

export const versionLabels = {
  goal_spec: "需求规格", design_spec: "设计规格", task_plan: "任务计划",
} as const;
export const versionDecisionLabels = {
  approved: "审批通过", rejected: "审批被退回", accept_risk: "审批接受风险",
} as const;

type Target = keyof typeof versionLabels;
type Decision = keyof typeof versionDecisionLabels;
type Evidence = {
  target: Target;
  artifact_id?: string;
  content_hash?: string;
  event_seq: number;
  created_at?: string;
  actor?: string;
};
export type VersionApproval = Evidence & { decision: Decision };
export type SavedVersion = Evidence & { version?: number; approvals: VersionApproval[] };
export type SpecVersionHistory = { versions: SavedVersion[]; unlinked_approvals: VersionApproval[] };

const saves = new Map<string, [Target, string]>([
  ["spec.saved", ["goal_spec", "spec_id"]], ["design.saved", ["design_spec", "design_id"]],
  ["plan.saved", ["task_plan", "plan_id"]],
]);

function evidence(event: RunEvent, target: Target, id: unknown, hash: unknown): Evidence {
  const timestamp = event.created_at ? Date.parse(event.created_at) : NaN;
  return {
    target, artifact_id: publicId(id) ? id : undefined,
    content_hash: typeof hash === "string" && /^(?:sha256:)?[0-9a-f]{64}$/.test(hash) ? hash : undefined,
    event_seq: event.event_seq, actor: publicActor(event.actor),
    created_at: Number.isFinite(timestamp) ? new Date(timestamp).toISOString() : undefined,
  };
}

function identity({ target, artifact_id, content_hash }: Evidence) {
  if (artifact_id && content_hash) return JSON.stringify([target, artifact_id, content_hash]);
}

export function indexSpecVersions(events: readonly RunEvent[]) {
  const versions: SavedVersion[] = [];
  const unlinked: VersionApproval[] = [];
  const latest = new Map<string, SavedVersion>();
  for (const event of events) {
    const p = event.payload ?? {};
    const save = saves.get(event.event_type);
    if (save) {
      const record: SavedVersion = {
        ...evidence(event, save[0], p[save[1]], p.content_hash),
        version: positiveAttempt(p.version), approvals: [],
      };
      versions.push(record);
      const key = identity(record);
      if (key) latest.set(key, record);
    } else if (event.event_type === "approval.recorded") {
      const { target, decision } = p;
      if (typeof target !== "string" || !Object.hasOwn(versionLabels, target) ||
          typeof decision !== "string" || !Object.hasOwn(versionDecisionLabels, decision)) continue;
      const record = { ...evidence(event, target as Target, p.target_id, p.target_hash), decision: decision as Decision };
      const key = identity(record);
      const prior = key ? latest.get(key) : undefined;
      if (prior) prior.approvals.push(record);
      else unlinked.push(record);
    }
  }

  return (cursor: number): SpecVersionHistory => ({
    versions: versions.filter(v => v.event_seq <= cursor).map(v => ({
      ...v, approvals: v.approvals.filter(a => a.event_seq <= cursor),
    })),
    unlinked_approvals: unlinked.filter(a => a.event_seq <= cursor),
  });
}
