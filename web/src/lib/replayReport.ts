import type { useT } from "../i18n";
import { publicId } from "./evidenceId";
import { eventLink } from "./eventLink";
import type { MilestoneCategory } from "./replayMilestones";
import { versionDecisionLabels, versionLabels, type SavedVersion, type VersionApproval } from "./specVersions";
import type { indexReplay } from "./taskReplay";

type Translate = ReturnType<typeof useT>;
type ReplayIndex = ReturnType<typeof indexReplay>;
const categoryIds = {
  "审批": "approval", "故障": "failure", "人工干预": "human_intervention",
  "重试": "retry", "审查与验收": "review_and_acceptance",
} as const satisfies Record<MilestoneCategory, string>;

function reportNote(note: { seq: number; label: string; actor?: string }, t: Translate) {
  return { event_seq: note.seq, label: t(note.label), actor: publicId(note.actor) ? note.actor : undefined };
}

export function buildReplayReport(runId: string, cursor: number, index: ReplayIndex, t: Translate) {
  const milestones = index.categoriesAt(cursor).flatMap(group => group.recent(0, group.count).map(stop => ({
    ...reportNote(stop, t),
    category: categoryIds[group.category],
    event_type: index.events[stop.seq - 1].event_type,
    target: stop.target,
  }))).sort((a, b) => a.event_seq - b.event_seq);
  const incidents = index.incidentsAt(cursor).map(item => ({
    task_id: publicId(item.id) ? item.id : undefined,
    attempt: item.attempt,
    failure: reportNote(item.failure, t),
    summary: item.reason,
    outcome: item.result?.label === "任务已验收" ? "accepted"
      : item.result ? "accepted_with_risk" : "unknown",
    outcome_label: t(item.result?.label ?? "尚无验收结果"),
    intervention: item.intervention && reportNote(item.intervention, t),
    retry: item.restart && reportNote(item.restart, t),
    resolution: item.result && reportNote(item.result, t),
  }));
  return {
    schema_version: 1,
    run_id: publicId(runId) ? runId : null,
    selected_event_seq: cursor,
    covered_range: cursor ? { first_event_seq: 1, last_event_seq: cursor } : null,
    milestones,
    incidents,
    spec_versions: index.specVersionsAt(cursor),
  };
}

type ReplayReport = ReturnType<typeof buildReplayReport>;

function markdownText(value: string) {
  return value.replace(/[&<>]/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[char]!)
    .replace(/[\\`*_[\]{}()~|]/g, "\\$&");
}

function versionMetadata(record: SavedVersion | VersionApproval) {
  return [record.artifact_id, record.content_hash, record.actor, record.created_at]
    .filter(Boolean).map(value => "`" + value + "`").join(" · ");
}

function reportMarkdown(report: ReplayReport, t: Translate): string {
  const range = report.covered_range;
  const event = (sequence: number) => {
    const link = eventLink(report.run_id, sequence);
    return link ? `[#${sequence}](<${link}>)` : `#${sequence}`;
  };
  const markdownNote = ({ event_seq, label, actor }: ReturnType<typeof reportNote>) =>
    `${event(event_seq)} ${markdownText(label)}${actor ? ` · \`${actor}\`` : ""}`;
  const lines = [
    `# ${t("故障复盘报告")}`, "",
    `- ${t("运行编号")} ${report.run_id ? `\`${report.run_id}\`` : t("未显示")}`,
    `- ${t("事件序号")} ${event(report.selected_event_seq)}`,
    `- ${t("覆盖范围")} ${range ? `#${range.first_event_seq}–#${range.last_event_seq}` : t("尚无事件记录")}`,
    "", `## ${t("关键节点总览")}`, "",
  ];
  if (!report.milestones.length) lines.push(t("这段历史中没有关键节点。"));
  for (const stop of report.milestones) {
    lines.push(`- ${markdownNote(stop)}${stop.target ? ` · \`${stop.target}\`` : ""}`);
  }
  lines.push("", `## ${t("故障任务")}`, "");
  if (!report.incidents.length) lines.push(t("这段历史中没有记录到任务故障。"));
  for (const item of report.incidents) {
    const task = item.task_id ? `\`${item.task_id}\`` : t("任务标识未显示");
    const attempt = item.attempt ? ` · ${t("第 {n} 次尝试", { n: item.attempt })}` : "";
    const summary = item.summary ? ` · ${markdownText(item.summary)}` : "";
    lines.push(`- ${task}${attempt} · ${markdownNote(item.failure)}${summary}`);
    for (const note of [item.intervention, item.retry]) if (note) lines.push(`  - ${markdownNote(note)}`);
    lines.push(`  - ${item.resolution ? markdownNote(item.resolution) : markdownText(item.outcome_label)}`);
  }
  lines.push("", "## " + t("规格版本追溯"), "");
  const { versions, unlinked_approvals: unlinked } = report.spec_versions;
  if (!versions.length && !unlinked.length) lines.push(t("此时尚无规格版本或相关审批记录。"));
  for (const saved of versions) {
    const version = saved.version === undefined ? t("版本号未记录") : "v" + saved.version;
    const source = "- " + event(saved.event_seq) + " " + t(versionLabels[saved.target]) + " · " + version;
    lines.push([source, versionMetadata(saved)].filter(Boolean).join(" · "));
    for (const approval of saved.approvals) {
      lines.push("  - " + markdownNote({ ...approval, actor: approval.actor, label: t(versionDecisionLabels[approval.decision]) }) +
        (approval.created_at ? " · `" + approval.created_at + "`" : ""));
    }
  }
  for (const approval of unlinked) {
    lines.push(["- " + markdownNote({ ...approval, label: t(versionDecisionLabels[approval.decision]), actor: undefined }),
      t(versionLabels[approval.target]), t("保存记录未匹配"), versionMetadata(approval)].filter(Boolean).join(" · "));
  }
  return lines.join("\n") + "\n";
}

export function downloadReplayReport(report: ReplayReport, format: "md" | "json", t: Translate) {
  const isJson = format === "json";
  const content = isJson ? JSON.stringify(report, null, 2) + "\n" : reportMarkdown(report, t);
  const mime = isJson ? "application/json" : "text/markdown";
  const url = URL.createObjectURL(new Blob([content], { type: `${mime};charset=utf-8` }));
  const download = document.createElement("a");
  download.href = url;
  download.download = `replay-${report.run_id ?? "run"}-${report.selected_event_seq}.${format}`;
  document.body.append(download);
  download.click();
  download.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
