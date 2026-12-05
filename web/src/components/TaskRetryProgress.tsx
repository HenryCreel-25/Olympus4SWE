import { useState } from "react";

import type { DagNode, RunProjection } from "../api/types";
import { useRunEventHistory } from "../api/useRunEventHistory";
import { useT } from "../i18n";
import type { AttemptRef } from "../lib/taskIncidents";
import { latestTaskRetry, projectRetryEvent } from "../lib/taskRetry";
import type { Workbench } from "../state/workbench";
import { AttemptColumn } from "./AttemptEvidence";
import { Card, KeyValues, Row } from "./ui";

const phases = {
  waiting: "等待重新派发",
  running: "正在重新执行",
  verifying: "正在核验本次尝试",
  accepted: "本次重试已验收",
  failed: "本次重试未通过",
  requeued: "本次尝试未通过，已重新排队",
  interrupted: "本次尝试已中断",
} as const;

function RetryAttemptColumns({ runId, taskId, before, current, onEvent }: {
  runId: string; taskId: string; before?: AttemptRef; current?: AttemptRef; onEvent: (seq: number) => void;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  return <details className="attempt-evidence" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t("查看重试前后的检查证据")}</summary>
    {open && <div className="attempt-columns">
      {[before, current].map(attempt => attempt && <AttemptColumn key={attempt.number}
        runId={runId} taskId={taskId} attempt={attempt} onEvent={onEvent} showCheckLogs />)}
    </div>}
  </details>;
}

export function TaskRetryProgress({ workbench, projection, task }: {
  workbench: Workbench; projection: RunProjection; task: DagNode;
}) {
  const t = useT();
  const runId = projection.run_id;
  const attemptedRetry = projection.plan?.tasks.some(entry =>
    entry.task_id === task.task_id && entry.in_place_recoveries > 0);
  const recentRequest = projection.events.some(event =>
    event.event_type === "task.retried_by_human" && event.payload?.task_id === task.task_id);
  const enabled = Boolean(attemptedRetry || recentRequest);
  const { history, failed, retry: retryRead } = useRunEventHistory(
    runId, projection.latest_event_seq, enabled, projectRetryEvent,
  );
  const progress = latestTaskRetry(history?.rows ?? [], task.task_id);
  if (!enabled || (!progress && !failed)) return null;

  const openEvent = (seq: number) => workbench.openOracleTab(runId, { view: "events", eventSeq: seq });
  const eventLink = (seq: number) => (
    <button type="button" className="btn" aria-label={t("查看事件 {n}", { n: seq })} onClick={() => openEvent(seq)}>
      #{seq}
    </button>
  );
  const current = progress?.result && progress.lease
    ? { number: progress.lease.number, seq: progress.result } : undefined;

  return (
    <Card id="task-retry-progress" title={t("任务重试进度")}>
      {failed && <p>
        {t("重试记录读取失败。")}{" "}
        <button className="btn" onClick={retryRead}>{t("重试")}</button>
      </p>}
      {progress && <>
        <p role="status">{t(phases[progress.phase])}</p>
        <KeyValues>
          {progress.previous && <Row label={t("上次任务失败")}>{eventLink(progress.previous.seq)}</Row>}
          <Row label={t("已记录重试请求")}>{eventLink(progress.request)}</Row>
          {progress.lease && <Row label={t("第 {n} 次尝试", { n: progress.lease.number })}>
            {eventLink(progress.lease.seq)}
          </Row>}
          {progress.verification && <Row label={t("进入核验")}>{eventLink(progress.verification)}</Row>}
          {progress.result && <Row label={t("本次尝试结果")}>{eventLink(progress.result)}</Row>}
        </KeyValues>
        {(progress.previous || current) && <RetryAttemptColumns key={progress.request}
          runId={runId} taskId={task.task_id} before={progress.previous}
          current={current} onEvent={openEvent} />}
      </>}
    </Card>
  );
}
