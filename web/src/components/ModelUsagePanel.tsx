import { useEffect, useRef, useState, type CSSProperties } from "react";

import { fetchRunEvents } from "../api/client";
import type { RunEvent, RunProjection } from "../api/types";
import { useI18n } from "../i18n";
import { publicId } from "../lib/evidenceId";
import { DataTable, StatCells } from "./ui";
import "../styles/model-usage.css";

const tokenFields = [
  ["input_tokens", "输入"],
  ["output_tokens", "输出"],
  ["cache_read_tokens", "缓存读取"],
  ["cache_write_tokens", "缓存写入"],
  ["reasoning_tokens", "推理"],
] as const;
const PAGE_SIZE = 8;

function settlement(event: RunEvent) {
  const payload = event.payload ?? {};
  const actor = event.actor.split(":").every(publicId) ? event.actor : "";
  const amounts = tokenFields.map(([key]) => {
    const value = payload[key];
    return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
  });
  return { seq: event.event_seq, actor, amounts, unknown: payload.unknown === true };
}

type UsageHistory = { through: number; rows: ReturnType<typeof settlement>[] };

export function ModelUsagePanel({ projection }: { projection: RunProjection }) {
  const { locale, t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const { budget, run_id: runId, latest_event_seq: latestSeq } = projection;
  const number = new Intl.NumberFormat(locale);
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 2 });
  const components = tokenFields.slice(0, 4);
  const hitRate = budget.input_tokens + budget.cache_read_tokens > 0
    ? percent.format(budget.cache_hit_rate) : t("暂无输入记录");
  const withLimit = (used: number, limit?: number | null) => limit == null
    ? number.format(used) : `${number.format(used)} / ${number.format(limit)}`;

  return <section className="card model-usage" aria-labelledby="model-usage-title">
    <div className="card-head"><h3 id="model-usage-title" className="card-title">{t("模型用量")}</h3></div>
    <div className="model-usage-stats">
      <StatCells items={[
        { label: t("已结算调用"), value: withLimit(budget.calls_used, budget.max_calls) },
        { label: t("总 Token"), value: withLimit(budget.total_tokens, budget.max_tokens) },
        { label: t("缓存命中率"), value: hitRate },
        { label: t("预留调用"), value: number.format(budget.calls_reserved) },
        { label: t("结果未知的调用"), value: number.format(budget.unknown_outcome_calls) },
      ]} />
    </div>
    <div className="model-usage-distribution" role="group" aria-label={t("Token 分布")}>
      {budget.total_tokens > 0 && <div className="model-token-track" aria-hidden="true">
        {components.map(([key]) => <span key={key} data-token={key}
          style={{ "--token-width": `${budget[key] / budget.total_tokens * 100}%` } as CSSProperties} />)}
      </div>}
      <dl className="model-token-legend">
        {components.map(([key, label]) => <div key={key}>
          <dt><span data-token={key} aria-hidden="true" />{t(label)}</dt><dd>{number.format(budget[key])}</dd>
        </div>)}
        <div><dt>{t("推理（输出明细）")}</dt><dd>{number.format(budget.reasoning_tokens)}</dd></div>
      </dl>
    </div>
    <details className="model-usage-evidence" onToggle={e => setExpanded(e.currentTarget.open)}>
      <summary>{t("调用结算记录")}</summary>
      <SettlementEvidence runId={runId} latestSeq={latestSeq} callsUsed={budget.calls_used} expanded={expanded} />
    </details>
  </section>;
}

function SettlementEvidence({ runId, latestSeq, callsUsed, expanded }: {
  runId: string; latestSeq: number; callsUsed: number; expanded: boolean;
}) {
  const { locale, t } = useI18n();
  const [history, setHistory] = useState<UsageHistory | null>(null);
  const [failedAt, setFailedAt] = useState<number | null>(null);
  const [actor, setActor] = useState<string>();
  const [page, setPage] = useState(0);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => {
    pending.current?.abort();
    pending.current = null;
  }, [expanded, runId]);
  useEffect(() => {
    if (!expanded || pending.current || failedAt === latestSeq || (history && history.through >= latestSeq)) return;
    const controller = new AbortController();
    const after = history?.through ?? 0;
    // Let the current read finish if a newer snapshot arrives. Continue from its verified cursor.
    pending.current = controller;
    fetchRunEvents(runId, controller.signal, after).then(events => {
      if (controller.signal.aborted) return;
      const prefix = events.filter(event => event.event_seq <= latestSeq);
      if (prefix.length !== latestSeq - after || prefix.some((event, offset) =>
        event.run_id !== runId || event.event_seq !== after + offset + 1)) throw new Error("Incomplete event history");
      const added = prefix.filter(event => event.event_type === "budget.settled").map(settlement);
      pending.current = null;
      setHistory({ through: latestSeq, rows: [...added.reverse(), ...(history?.rows ?? [])] });
    }).catch(() => {
      if (controller.signal.aborted) return;
      pending.current = null;
      setFailedAt(latestSeq);
    });
  }, [expanded, failedAt, history, latestSeq, runId]);

  if (!expanded) return null;
  const number = new Intl.NumberFormat(locale);
  const rows = history?.rows ?? [];
  const actors = [...new Set(rows.map(row => row.actor))].sort();
  const filtered = actor === undefined ? rows : rows.filter(row => row.actor === actor);
  const last = Math.max(0, Math.ceil(filtered.length / PAGE_SIZE) - 1);
  const current = Math.min(page, last);

  return <div className="model-settlements">
    {failedAt === latestSeq ? <p role="alert">{t("未能读取调用记录。")}{" "}
      <button type="button" className="btn" onClick={() => setFailedAt(null)}>{t("重试")}</button>
    </p> : (history?.through ?? -1) < latestSeq && <p role="status">{t("正在读取调用记录…")}</p>}
    {history && <p className="card-note">{t("已读取至事件 {n}，核对 {count} / {used} 条结算", {
      n: history.through, count: rows.length, used: callsUsed,
    })}</p>}
    {history && !rows.length && <p>{t("这次运行暂无调用结算记录。")}</p>}
    {rows.length > 0 && <>
      {actors.length > 1 && <label className="model-actor-filter">{t("执行者")}{" "}
        <select className="field" value={actor === undefined ? "all" : `actor:${actor}`}
          onChange={e => { setActor(e.target.value === "all" ? undefined : e.target.value.slice(6)); setPage(0); }}>
          <option value="all">{t("全部执行者")}</option>
          {actors.map(value => <option key={value} value={`actor:${value}`}>{value || t("来源未显示")}</option>)}
        </select>
      </label>}
      <DataTable className="model-settlement-table" label={t("调用结算记录")} columns={[
        t("事件序号"), t("执行者"), ...tokenFields.map(([, label]) => t(label)), t("调用结果"),
      ]} rows={filtered.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE).map(row => ({
        key: String(row.seq), cells: [
          `#${row.seq}`, row.actor || t("来源未显示"),
          ...row.amounts.map(value => value === null ? "—" : number.format(value)),
          t(row.unknown ? "结果未知" : "已结算"),
        ],
      }))} />
      {last > 0 && <div className="model-usage-pages">
        <button type="button" className="btn" disabled={current === 0} onClick={() => setPage(current - 1)}>{t("较新记录")}</button>
        <span>{current + 1} / {last + 1}</span>
        <button type="button" className="btn" disabled={current === last} onClick={() => setPage(current + 1)}>{t("较早记录")}</button>
      </div>}
    </>}
  </div>;
}
