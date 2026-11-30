import { useMemo, useState } from "react";

import type { RunProjection } from "../api/types";
import { useRunEventHistory } from "../api/useRunEventHistory";
import { useI18n } from "../i18n";
import { summarizeTools, toolCompletion } from "../lib/toolUsage";
import type { Workbench } from "../state/workbench";
import { Badge, DataTable, Notice, StatCells } from "./ui";
import "../styles/tool-usage.css";

const fields = [
  ["actor", "筛选 Agent", "全部执行者"],
  ["task", "筛选任务", "全部任务"],
] as const;
type Filter = typeof fields[number][0];

export function ToolUsagePanel({ projection, workbench }: { projection: RunProjection; workbench: Workbench }) {
  const { locale, t } = useI18n();
  const [open, setOpen] = useState(false);
  const [filters, setFilters] = useState<Partial<Record<Filter, string>>>({});
  const { history, failed, loading, retry } = useRunEventHistory(
    projection.run_id, projection.latest_event_seq, open, toolCompletion,
  );
  const options = useMemo(() => fields.map(([field]) =>
    [...new Set(history?.rows.map(row => row[field] ?? "") ?? [])].sort()), [history]);
  const { totals, rows } = useMemo(() => summarizeTools((history?.rows ?? []).filter(row =>
    fields.every(([field]) => filters[field] === undefined || filters[field] === (row[field] ?? "")))),
  [filters, history]);
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 });
  const ratio = (value: number, count: number) => `${number.format(value)} / ${number.format(count)}`;
  const rate = (ok: number, known: number) => known > 0
    ? `${percent.format(ok / known)} · ${ratio(ok, known)}` : "—";
  const duration = (ms: number) => ms >= 1000 ? `${number.format(ms / 1000)} s` : `${number.format(ms)} ms`;

  return <section className="card tool-usage" aria-labelledby="tool-usage-title">
    <h3 className="card-title" id="tool-usage-title">{t("工具调用统计")}</h3>
    <details onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{t("查看工具统计")}</summary>
      {open && <div className="tool-usage-body">
        {loading && <p role="status">{t("正在读取完整历史…")}</p>}
        {failed && <div role="alert">
          {t("未能读取完整历史。")} <button type="button" className="btn" onClick={retry}>{t("重试")}</button>
        </div>}
        {history && <div className="tool-usage-tools">
          {history.rows.length > 0 && fields.map(([field, label, all], index) => <label key={field}>
            {t(label)}
            <select className="field" onChange={event => {
              const value = event.currentTarget.value;
              setFilters(previous => ({ ...previous, [field]: value ? value.slice(1) : undefined }));
            }} value={filters[field] === undefined ? "" : "@" + filters[field]}>
              <option value="">{t(all)}</option>
              {options[index].map(value => <option key={value} value={"@" + value}>
                {value || t(field === "task" ? "未归属任务" : "来源未显示")}
              </option>)}
            </select>
          </label>)}
          <Badge>{t("已读取至事件 #{n}", { n: history.through })}</Badge>
        </div>}
        {history && !rows.length && <Notice>{t(history.rows.length
          ? "当前筛选没有工具完成记录。" : "这次运行没有记录工具完成事件。")}</Notice>}
        {rows.length > 0 && <>
          <div className="tool-usage-stats"><StatCells items={[
            { label: t("调用记录"), value: number.format(totals.count) },
            { label: t("成功率（已知结果）"), value: rate(totals.ok, totals.count - totals.unknown) },
            { label: t("有耗时记录"), value: ratio(totals.timed, totals.count) },
          ]} /></div>
          <DataTable label={t("按工具汇总")} className="matrix-table tool-usage-table" columns={[
            t("工具名称"), t("调用记录"), t("成功率（已知结果）"), t("工具错误"), t("工具拒绝"), t("结果未知"),
            t("累计耗时"), t("最近一条证据"),
          ]} rows={rows.map(row => ({
            key: row.tool ?? "",
            cells: [row.tool || t("工具名称未显示"), number.format(row.count), rate(row.ok, row.count - row.unknown),
              number.format(row.error), number.format(row.denied), number.format(row.unknown),
              row.timed ? <>{duration(row.totalMs)} <small>{t("（{n} 条计时）", { n: row.timed })}</small></> : "—",
              <button type="button" className="btn" aria-label={t("查看事件 {n}", { n: row.latestSeq })}
                onClick={() => workbench.openOracleTab(projection.run_id, { view: "events", eventSeq: row.latestSeq })}>
                #{row.latestSeq} ↗
              </button>,
            ],
          }))} />
          <p className="card-note">{t("按记录的累计耗时排序。拒绝计入已知结果，无法确认的耗时留空。")}</p>
        </>}
      </div>}
    </details>
  </section>;
}
