import { useEffect, useMemo, useRef, useState } from "react";

import { fetchRunEvents } from "../api/client";
import { AttemptEvidence } from "./AttemptEvidence";
import { ReplayMilestoneOverview } from "./ReplayMilestoneOverview";
import { SpecVersionHistory } from "./SpecVersionHistory";
import { useT } from "../i18n";
import { statusMeta } from "../lib/labels";
import { publicActor, publicId } from "../lib/evidenceId";
import { eventEvidence } from "../lib/eventEvidence";
import { buildReplayReport, downloadReplayReport } from "../lib/replayReport";
import { indexReplay } from "../lib/taskReplay";
import "../styles/replay.css";

export function ReplayDialog({ runId, horizon, liveSeq, initialSeq, onExit }: {
  runId: string; horizon: number; liveSeq: number; initialSeq?: number; onExit: () => void;
}) {
  const t = useT();
  const dialog = useRef<HTMLDialogElement>(null);
  const eventHeading = useRef<HTMLHeadingElement>(null);
  const focusSelected = useRef(initialSeq !== undefined);
  const [index, setIndex] = useState<ReturnType<typeof indexReplay> | null>(null);
  const [cursor, setCursor] = useState(0);
  const [raw, setRaw] = useState(initialSeq !== undefined);
  const [failed, setFailed] = useState(false);
  const [request, setRequest] = useState(0);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    setFailed(false);
    fetchRunEvents(runId, abort.signal).then(events => {
      if (abort.signal.aborted) return;
      const loaded = indexReplay(runId, horizon, events);
      setIndex(loaded);
      setCursor(initialSeq ?? horizon);
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [runId, horizon, initialSeq, request]);
  const tasks = useMemo(() => index?.tasksAt(cursor) ?? [], [index, cursor]);
  const exportThrough = raw ? cursor : horizon;
  const versions = useMemo(() => index?.specVersionsAt(exportThrough), [index, exportThrough]);
  const groups = useMemo(() => index?.categoriesAt(horizon), [index, horizon]);
  const incidents = useMemo(() => index?.incidentsAt(horizon) ?? [], [index, horizon]);
  function openSource(seq: number) {
    focusSelected.current = true;
    setCursor(seq);
    setRaw(true);
    if (raw && cursor === seq) {
      eventHeading.current?.focus();
      focusSelected.current = false;
    }
  }
  useEffect(() => {
    if (raw && focusSelected.current && eventHeading.current) {
      eventHeading.current.focus();
      focusSelected.current = false;
    }
  }, [raw, cursor, index]);
  const source = index?.events[cursor - 1];
  const event = source && eventEvidence(source).record;
  const milestones = raw ? index?.milestonesAt(cursor) : undefined;
  const currentStop = milestones?.current;
  const step = (delta: number) => setCursor(value => Math.max(0, Math.min(value + delta, horizon)));
  return (
    <dialog id="run-replay" ref={dialog} aria-labelledby="replay-title" onClose={onExit}
      onKeyDown={e => {
        if (!index || !raw || e.altKey || e.ctrlKey || e.metaKey) return;
        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
          const forward = e.key === "ArrowRight";
          if (e.shiftKey) {
            e.preventDefault();
            const destination = forward ? milestones?.next : milestones?.previous;
            if (destination !== undefined) setCursor(destination);
            return;
          }
          if (e.target instanceof HTMLElement && e.target.closest("input")) return;
          e.preventDefault();
          step(forward ? 1 : -1);
        }
      }}>
      <header className="replay-head">
        <div><span className="badge" data-variant="live">{t("只读回放")}</span>
          <h2 id="replay-title" className="dialog-title">{t("故障复盘")}</h2><code>{runId}</code></div>
        <button type="button" className="btn" onClick={() => dialog.current?.close()}>{t("回到实时")}</button>
      </header>
      {failed ? <div role="alert">{t("未能读取完整历史。")}
        <button type="button" className="btn" onClick={() => setRequest(n => n + 1)}>{t("重试")}</button></div>
        : !index ? <p role="status">{t("正在读取事件…")}</p>
        : <>
          <section aria-label={t("整体概览")}>
          <div className="replay-row replay-summary">
            <strong>{t("涉及 {n} 个故障任务", { n: incidents.length })}</strong>
            <small>{t("概览截至事件 {n}", { n: horizon })}</small>
            {liveSeq > horizon && <span className="badge" data-variant="live">{t("实时新增 {n} 条", { n: liveSeq - horizon })}</span>}
          </div>
          {groups && <ReplayMilestoneOverview groups={groups} selectedSeq={raw ? cursor : undefined} onEvent={openSource} />}
          {!incidents.length && <p>{t("这段历史中没有记录到任务故障。")}</p>}
          {incidents.map(item => <article key={item.id} className="incident-card"
            aria-label={publicId(item.id) ? item.id : t("任务标识未显示")}>
            <header className="replay-row"><strong>{publicId(item.id) ? item.id : t("任务标识未显示")}</strong>
              <span className="badge" data-variant={item.result?.label === "任务已验收" ? "ok" : "warn"}>
                {t(item.result?.label ?? "尚无验收结果")}
              </span>
            </header>
            <h3>{item.reason ?? t(item.failure.label)}</h3>
            <p>{publicActor(item.failure.actor)}{item.attempt && <> · {t("第 {n} 次尝试", { n: item.attempt })}</>}</p>
            <dl>
              <dt>{t("故障证据")}</dt><dd><button className="btn" onClick={() => openSource(item.failure.seq)}>
                {t(item.failure.label)} · #{item.failure.seq}</button></dd>
              <dt>{t("后续处理")}</dt><dd>{!item.intervention && !item.restart && t("暂无重试或改派记录")}
                {[item.intervention, item.restart].map(note => note && <button key={note.seq} className="btn" onClick={() => {
                  openSource(note.seq);
                }}>{t(note.label)}{publicActor(note.actor) && ` · ${note.actor}`} · #{note.seq}</button>)}</dd>
              <dt>{t("验证结果")}</dt><dd>{item.result ? <button className="btn" onClick={() => {
                openSource(item.result!.seq);
              }}>{t(item.result.label)} · #{item.result.seq}</button> : t("尚未记录该任务后续通过验收")}</dd>
            </dl>
            {publicId(item.id) && <AttemptEvidence runId={runId} incident={item} onEvent={openSource} />}
          </article>)}
          </section>
          <section className="replay-history" aria-labelledby="replay-history-heading">
          <h3 id="replay-history-heading">{t("历史详情")}</h3>
          <div className="replay-row replay-history-actions">
            <button type="button" className="btn" aria-expanded={raw} aria-controls="replay-source"
              onClick={() => setRaw(value => !value)}>{t(raw ? "收起原始事件" : "查看原始事件")}</button>
            <div className="replay-row replay-downloads" role="group" aria-label={t("导出复盘")}>
              <small>{t("报告截至事件 {n}", { n: exportThrough })}</small>
              {(["md", "json"] as const).map(format => <button className="btn" key={format} type="button"
                onClick={() => downloadReplayReport(buildReplayReport(runId, exportThrough, index, t), format, t)}>
                {t(format === "md" ? "下载 Markdown" : "下载 JSON")}
              </button>)}
            </div>
          </div>
          {versions && <SpecVersionHistory history={versions} through={exportThrough} onEvent={openSource} />}
          <div id="replay-source" hidden={!raw}>{raw && <>
          <section className="replay-controls" aria-label={t("回放位置")}>
            <div className="replay-row">
              <strong>{t("事件序号")} <output>#{cursor}</output> / {horizon}</strong>
            </div>
            <input type="range" min={0} max={horizon} value={cursor} disabled={!horizon}
              aria-label={t("回放位置")} onChange={e => setCursor(Number(e.target.value))} />
            <div className="replay-row replay-milestones" role="group" aria-label={t("关键节点跳转")}>
              <button className="btn" type="button" aria-keyshortcuts="Shift+ArrowLeft"
                disabled={milestones?.previous === undefined}
                onClick={() => milestones?.previous !== undefined && setCursor(milestones.previous)}>
                {t("上一个关键节点")}
              </button>
              <button className="btn" type="button" aria-keyshortcuts="Shift+ArrowRight"
                disabled={milestones?.next === undefined}
                onClick={() => milestones?.next !== undefined && setCursor(milestones.next)}>
                {t("下一个关键节点")}
              </button>
              <small>{!currentStop && milestones?.previous === undefined && milestones?.next === undefined
                ? t("这段历史中没有关键节点。") : "Shift + ← / →"}</small>
            </div>
            <div className="replay-row">
              <button className="btn" type="button" disabled={!cursor} onClick={() => step(-1)}>{t("上一步")}</button>
              <button className="btn" type="button" disabled={cursor >= horizon} onClick={() => step(1)}>{t("下一步")}</button>
            </div>
          </section>
          <section className="replay-event" aria-label={t("当前事件")}>
            {event ? <><h3 ref={eventHeading} tabIndex={-1} aria-live="polite">{t(currentStop?.label ?? "当前事件")} <code>#{event.event_seq}</code></h3>
              <code>{event.event_type ?? t("事件类型未显示")}</code>
              <p>{[event.stage, event.actor].filter(Boolean).join(" · ")}
                {event.created_at && <> · <time dateTime={event.created_at}>{event.created_at}</time></>}</p>
              {(currentStop?.target || event.task_id) && <code>{currentStop?.target ?? event.task_id}</code>}
            </> : <p>{t("尚无事件记录")}</p>}
          </section>
          <section aria-label={t("已观测任务")}>
            <h3>{t("已观测任务")} · {tasks.length}</h3>
            {!tasks.length ? <p>{t("此时尚无任务状态记录。")}</p> :
              <ul className="replay-tasks">{tasks.map(task => {
                const meta = statusMeta(task.status, task.status === "accepted_with_risk" ? "risk" : null);
                return <li key={task.seq}>
                  <div><strong>{publicId(task.id) ? task.id : t("任务标识未显示")}</strong>
                    <small>{publicActor(task.actor)}{task.attempt && <> · {t("第 {n} 次尝试", { n: task.attempt })}</>}</small></div>
                  <span className="badge" data-variant={meta.variant}>{meta.glyph} {meta.label}</span>
                  <button type="button" className="btn" aria-label={t("查看事件 {n}", { n: task.seq })}
                    onClick={() => setCursor(task.seq)}>#{task.seq}</button>
                </li>;
              })}</ul>}
          </section>
          </>}</div>
          </section>
        </>}
    </dialog>
  );
}
