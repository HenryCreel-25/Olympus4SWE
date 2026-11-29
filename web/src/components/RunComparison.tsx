import { useCallback, useEffect, useRef, useState, type CSSProperties } from "react";

import { fetchRunEvents, fetchSnapshot, requireEventPrefix } from "../api/client";
import type { RunProjection, RunSummary } from "../api/types";
import { useI18n } from "../i18n";
import { formatDurationMs, statusMeta, WORKFLOW_LABELS, WORKSPACE_MODE_LABELS } from "../lib/labels";
import { comparisonHistory, isTerminalRun, type ComparisonHistory, type RunEvidence } from "../lib/runComparison";
import { NativeDialog } from "./Dialogs";
import { Badge } from "./ui";
import "../styles/run-comparison.css";

const rows = [
  "运行耗时", "已结算调用", "总 Token", "缓存命中率", "已启动的任务重试", "逃生舱拦截", "已通过的交付标准",
] as const;

type ComparisonColumn = {
  phase: "loading" | "ready" | "unavailable";
  snapshot?: RunProjection;
  history?: ComparisonHistory;
  capturedAt?: number;
};
type Cell = { value: string; note?: string; evidence?: RunEvidence };
const usage: RunEvidence = { view: "waterfall" };

function elapsedLabel(ms: number) {
  if (ms < 60_000) return ms === 0 ? "0 ms" : formatDurationMs(ms);
  const minutes = Math.floor(ms / 60_000);
  const hours = Math.floor(minutes / 60);
  return hours ? `${hours} h ${minutes % 60} min` : `${minutes} min ${Math.floor(ms / 1000) % 60} s`;
}

export function RunComparison({ runs, onClose, onEvidence }: {
  runs: readonly RunSummary[];
  onClose: () => void;
  onEvidence: (runId: string, evidence: RunEvidence) => void;
}) {
  const { locale, t } = useI18n();
  const [columns, setColumns] = useState(() => new Map<string, ComparisonColumn>());
  const pending = useRef(new Map<string, AbortController>());
  const load = useCallback(async (runId: string) => {
    pending.current.get(runId)?.abort();
    const controller = new AbortController();
    const requests = pending.current;
    requests.set(runId, controller);
    const put = (column: ComparisonColumn) => {
      if (!controller.signal.aborted) setColumns(previous => new Map(previous).set(runId, column));
    };
    let snapshot: RunProjection | undefined;
    let capturedAt: number | undefined;
    put({ phase: "loading" });
    try {
      snapshot = await fetchSnapshot(runId, controller.signal);
      if (controller.signal.aborted) return;
      capturedAt = Date.now();
      put({ phase: "loading", snapshot, capturedAt });
      const events = await fetchRunEvents(runId, controller.signal);
      const prefix = requireEventPrefix(events, runId, snapshot.latest_event_seq);
      put({ phase: "ready", snapshot, capturedAt, history: comparisonHistory(prefix, snapshot) });
    } catch {
      put({ phase: "unavailable", snapshot, capturedAt });
    } finally {
      if (requests.get(runId) === controller) requests.delete(runId);
    }
  }, []);

  useEffect(() => {
    const requests = pending.current;
    for (const run of runs) void load(run.run_id);
    return () => {
      for (const controller of requests.values()) controller.abort();
      requests.clear();
    };
  }, [load, runs]);

  const number = new Intl.NumberFormat(locale);
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 });

  function metricCells(column: ComparisonColumn | undefined): (Cell | undefined)[] {
    if (!column?.snapshot) return [];
    const { snapshot } = column;
    const { budget, delivery_acceptance: delivery } = snapshot;
    const history = column.history;
    const terminal = isTerminalRun(snapshot.status);
    const end = terminal ? history?.elapsedEnd?.at : column.capturedAt;
    const elapsed = end === undefined ? NaN : end - Date.parse(snapshot.created_at);
    const elapsedCell: Cell | undefined = elapsed >= 0 ? {
      value: elapsedLabel(elapsed),
      note: terminal ? undefined : t("截至快照"),
      evidence: { view: "events", seq: terminal ? history?.elapsedEnd?.seq : undefined },
    } : undefined;
    const countEvents = (event?: ComparisonHistory["retry"]): Cell | undefined => event && {
      value: number.format(event.count),
      evidence: event.lastSeq ? { view: "events", seq: event.lastSeq } : undefined,
    };
    const counts = delivery?.counts;
    const total = counts ? counts.passed + counts.failed + counts.unverified : 0;
    return [
      elapsedCell,
      { value: number.format(budget.calls_used), evidence: usage,
        note: budget.unknown_outcome_calls ? t("{count} 次结果未知", { count: budget.unknown_outcome_calls }) : undefined },
      { value: number.format(budget.total_tokens), evidence: usage },
      budget.input_tokens + budget.cache_read_tokens > 0 ? {
        value: percent.format(budget.cache_hit_rate), evidence: usage,
      } : undefined,
      countEvents(history?.retry),
      countEvents(history?.rejection),
      counts && total > 0 ? {
        value: `${number.format(counts.passed)} / ${number.format(total)} · ${percent.format(counts.passed / total)}`,
        note: counts.unverified ? t("{count} 项未验证", { count: counts.unverified }) : undefined,
        evidence: history?.deliverySeq ? { view: "events", seq: history.deliverySeq } : { view: "delivery" },
      } : undefined,
    ];
  }

  const data = runs.map(run => ({ run, column: columns.get(run.run_id), cells: metricCells(columns.get(run.run_id)) }));
  return <NativeDialog id="run-compare-dialog" labelledBy="run-compare-title" onClose={onClose} autoOpen>
    <header className="compare-head">
      <div>
        <h2 id="run-compare-title" className="dialog-title">{t("运行对比")}</h2>
        <p className="dialog-desc">{t("耗时包含等待。比较效率前，请核对工作流、需求范围和完成状态。")}</p>
      </div>
      <form method="dialog"><button type="submit" className="btn">{t("返回看板")}</button></form>
    </header>
    <div className="compare-scroll scroller" tabIndex={0} role="region" aria-label={t("运行指标对照")}>
      <table className="compare-table" aria-label={t("运行指标对照")}
        style={{ "--compare-columns-min": `${10 * runs.length}rem` } as CSSProperties}>
        <colgroup>
          <col className="compare-row-axis" />
          {runs.map(run => <col key={run.run_id} />)}
        </colgroup>
        <thead><tr>
          <th scope="col">{t("指标")}</th>
          {data.map(({ run, column }) => {
            const workflow = column?.snapshot?.workflow_name || run.workflow_name;
            const mode = column?.snapshot?.mode || run.mode;
            const status = statusMeta(column?.snapshot?.status || run.status);
            return <th key={run.run_id} scope="col" data-compare-run={run.run_id}>
              <strong className="compare-run-title">{run.title}</strong>
              <span className="compare-run-meta">
                {WORKFLOW_LABELS[workflow] || workflow} · {WORKSPACE_MODE_LABELS[run.workspace_mode] || run.workspace_mode}
                {" · "}{mode === "simulation" ? t("模拟运行") : mode === "execution" ? t("执行运行") : mode}
              </span>
              <Badge variant={status.variant}>{status.glyph} {status.label}</Badge>
              {!column || column.phase === "loading"
                ? <small role="status">{t("正在读取运行证据…")}</small>
                : column.phase === "unavailable"
                  ? <span className="compare-column-error" role="alert">
                    {t(column.snapshot ? "事件历史无法读取" : "运行快照无法读取")}
                    <button type="button" className="btn" onClick={() => void load(run.run_id)}
                      aria-label={t("重试读取 {title}", { title: run.title })}>{t("重试")}</button>
                  </span>
                  : <small>{t("已读取至事件 #{n}", { n: column.snapshot?.latest_event_seq ?? 0 })}</small>}
            </th>;
          })}
        </tr></thead>
        <tbody>{rows.map((label, row) => <tr key={label}>
          <th scope="row">{t(label)}</th>
          {data.map(({ run, cells }) => {
            const cell = cells[row];
            const evidence = cell?.evidence;
            return <td key={run.run_id} data-compare-run={run.run_id}>
              {cell && evidence ? <button type="button" className="compare-value"
                aria-label={t("查看 {title} 的{metric}证据", { title: run.title, metric: t(label) })}
                onClick={() => onEvidence(run.run_id, evidence)}>
                {cell.value} <span aria-hidden="true">↗</span>
              </button> : <span className={cell ? "compare-value" : "compare-empty"}>{cell?.value ?? "—"}</span>}
              {cell?.note && <small>{cell.note}</small>}
            </td>;
          })}
        </tr>)}</tbody>
      </table>
    </div>
    <p className="compare-legend">{t("— 表示当前无可用数据。交付按已通过标准数除以全部标准数计算。")}</p>
  </NativeDialog>;
}
