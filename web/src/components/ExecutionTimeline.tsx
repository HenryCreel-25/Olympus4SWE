import { useMemo, useState, type CSSProperties } from "react";

import type { RunProjection } from "../api/types";
import { useRunEventHistory } from "../api/useRunEventHistory";
import { useI18n } from "../i18n";
import { buildExecutionTimeline, timelineEvent } from "../lib/executionTimeline";
import type { Workbench } from "../state/workbench";
import { Badge, Notice, StatCells } from "./ui";
import "../styles/execution-timeline.css";

const PAGE_SIZE = 12;
const ZOOM = [1, 2, 4] as const;

export function ExecutionTimeline({ projection, workbench, onReplay }: {
  projection: RunProjection; workbench: Workbench; onReplay: (seq: number) => void;
}) {
  const { t, locale } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const [zoom, setZoom] = useState(0);
  const [page, setPage] = useState(0);
  const [selectedSeq, setSelectedSeq] = useState<number>();
  const { history, failed, loading, retry } = useRunEventHistory(
    projection.run_id, projection.latest_event_seq, expanded, timelineEvent,
  );
  const model = useMemo(() => buildExecutionTimeline(history?.rows ?? []), [history]);
  const selected = model.rows.find(row => row.start.seq === selectedSeq);
  const pages = Math.ceil(model.rows.length / PAGE_SIZE);
  const current = Math.min(page, Math.max(0, pages - 1));
  const task = selected?.task;
  const canOpenTask = task !== undefined && projection.dag.nodes.some(node => node.task_id === task);
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  const time = new Intl.DateTimeFormat(locale, {
    hour: "numeric", minute: "numeric", second: "numeric", fractionalSecondDigits: 3,
  });
  const duration = (us: number) => us >= 1_000_000
    ? number.format(us / 1_000_000) + " s" : number.format(us / 1000) + " ms";
  const ticks = Math.min(model.span, 4);
  const percent = (us: number) => model.span > 0 ? (100 * us / model.span) + "%" : "0%";

  return <section className="card execution-timeline" aria-labelledby="execution-timeline-title">
    <h3 className="card-title" id="execution-timeline-title">{t("执行时间轴")}</h3>
    <details onToggle={event => setExpanded(event.currentTarget.open)}>
      <summary>{t("查看并行执行记录")}</summary>
      {expanded && <div className="execution-timeline-body">
        {loading && <p role="status">{t("正在读取完整历史…")}</p>}
        {failed && <div className="timeline-actions" role="alert">
          {t("未能读取完整历史。")} <button type="button" className="btn" onClick={retry}>{t("重试")}</button>
        </div>}
        {history && <>
          <div className="timeline-toolbar">
            <StatCells items={[
              { label: t("已确认执行区间"), value: number.format(model.complete) },
              { label: t("已观测峰值并行"), value: model.complete ? number.format(model.peak) : "—" },
            ]} />
            <Badge>{t("已读取至事件 #{n}", { n: history.through })}</Badge>
          </div>
          {!model.rows.length && <Notice>{t("这次运行没有记录可定位的任务租约或交付时间点。")}</Notice>}
        </>}
        {model.rows.length > 0 && <>
          <p className="card-note">{t("并行数按有起止证据的任务执行区间计算。圆点表示只观测到时间点。")}</p>
          <div className="timeline-actions" role="group" aria-label={t("时间轴缩放")}>
            <button type="button" className="btn" aria-label={t("缩小")} disabled={zoom === 0}
              onClick={() => setZoom(zoom - 1)}>−</button>
            <span>{ZOOM[zoom]}×</span>
            <button type="button" className="btn" aria-label={t("放大")} disabled={zoom === ZOOM.length - 1}
              onClick={() => setZoom(zoom + 1)}>+</button>
          </div>
          <div className="timeline-scroll" tabIndex={0} role="region" aria-label={t("执行区间图")}>
            <div className="timeline-chart"
              style={{ "--timeline-zoom": ZOOM[zoom], "--timeline-divisions": ticks || 1 } as CSSProperties}>
              <div className="timeline-axis timeline-grid">
                <span>{t("从首条证据起")}</span>
                <div className="timeline-ticks">
                  {Array.from({ length: ticks + 1 }, (_, i) => {
                    const offset = ticks ? i * model.span / ticks : 0;
                    return <span key={i} data-edge={i === 0 ? "start" : i === ticks ? "end" : undefined}
                      style={{ "--timeline-tick": percent(offset) } as CSSProperties}>{duration(offset)}</span>;
                  })}
                </div>
              </div>
              {model.rows.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE).map(row => {
                const elapsed = (row.end?.us ?? row.start.us) - row.start.us;
                const title = row.task && row.attempt !== undefined
                  ? row.task + " · " + t("第 {n} 次尝试", { n: row.attempt }) : t(row.start.label);
                const timing = elapsed > 0 ? duration(elapsed)
                  : t(row.task && !row.end ? "结束时间未记录" : "时间点");
                return <button key={row.start.seq} type="button" className="timeline-row timeline-grid"
                  aria-pressed={selectedSeq === row.start.seq}
                  onClick={() => setSelectedSeq(selectedSeq === row.start.seq ? undefined : row.start.seq)}>
                  <span><strong>{title}</strong><small>{timing}</small></span>
                  <span className="timeline-track" aria-hidden="true">
                    <span className="timeline-mark" data-kind={elapsed > 0 ? "interval" : row.task && !row.end ? "open" : "point"}
                      style={{ "--timeline-start": percent(row.start.us - model.first),
                        "--timeline-width": percent(elapsed) } as CSSProperties} />
                  </span>
                </button>;
              })}
            </div>
          </div>
          {pages > 1 && <nav className="timeline-actions" aria-label={t("时间轴分页")}>
            <button type="button" className="btn" disabled={current === 0}
              onClick={() => setPage(current - 1)}>{t("较早记录")}</button>
            <span>{current + 1} / {pages}</span>
            <button type="button" className="btn" disabled={current === pages - 1}
              onClick={() => setPage(current + 1)}>{t("较新记录")}</button>
          </nav>}
          {selected && <section className="timeline-evidence" aria-label={t("时间轴证据")}>
            <strong>{selected.task ?? t(selected.start.label)}</strong>
            {selected.task && !selected.end && <p className="card-note">{t("结束时间未记录")}</p>}
            {[selected.start, selected.end].map(point => point && <div className="timeline-actions" key={point.seq}>
              <span>{t(point.label)}</span>
              <time dateTime={point.at} title={point.at}>{time.format(new Date(point.at))}</time>
              <button type="button" className="btn" onClick={() => onReplay(point.seq)}>
                {t("查看事件 {n}", { n: point.seq })}
              </button>
            </div>)}
            {canOpenTask && <button type="button" className="btn" onClick={() => {
              workbench.selectTask(task);
              document.getElementById("dock-title")?.focus();
            }}>{t("打开任务")}</button>}
          </section>}
        </>}
      </div>}
    </details>
  </section>;
}
