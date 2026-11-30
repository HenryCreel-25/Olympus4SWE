import { useMemo, useState } from "react";

import type { RunProjection } from "../api/types";
import { useRunEventHistory } from "../api/useRunEventHistory";
import { useI18n } from "../i18n";
import { eventEvidence } from "../lib/eventEvidence";
import { eventLink } from "../lib/eventLink";
import type { Workbench } from "../state/workbench";
import { Badge, Notice } from "./ui";
import "../styles/event-browser.css";

const PAGE_SIZE = 12;
const filters = [
  ["task_id", "筛选任务", "全部任务"],
  ["actor", "筛选 Agent", "全部 Agent"],
  ["stage", "筛选阶段", "全部阶段"],
  ["event_type", "筛选事件类型", "全部类型"],
] as const;
type Filter = typeof filters[number][0];

export function EventBrowser({ projection, workbench, onReplay, initialSeq }: {
  projection: RunProjection; workbench: Workbench; onReplay: (seq: number) => void; initialSeq?: number;
}) {
  const { locale, t } = useI18n();
  const { history, failed, loading, retry } = useRunEventHistory(
    projection.run_id, projection.latest_event_seq, true, eventEvidence,
  );
  const [all, setAll] = useState(initialSeq !== undefined);
  const [search, setSearch] = useState(initialSeq === undefined ? "" : `#${initialSeq}`);
  const [selected, setSelected] = useState<Partial<Record<Filter, string>>>({});
  const [page, setPage] = useState(0);
  const rows = useMemo(() => history?.rows ?? projection.events
    .filter(event => event.run_id === projection.run_id && event.event_seq <= projection.latest_event_seq)
    .map(eventEvidence).reverse(), [history, projection.events, projection.latest_event_seq, projection.run_id]);
  const options = useMemo(() => filters.map(([field]) => {
    const values = rows.map(({ record }) => record[field]).filter(value => value !== undefined);
    return [...new Set(values)].sort((a, b) => a.localeCompare(b, locale));
  }), [rows, locale]);
  const query = search.trim().toLocaleLowerCase(locale);
  const exactSeq = /^#?\d+$/.test(query) ? Number(query.replace(/^#/, "")) : undefined;
  const visible = useMemo(() => rows.filter(({ record, keyEvent, label, category }) => {
    if ((!all && !keyEvent) || filters.some(([field]) => selected[field] && selected[field] !== record[field])) return false;
    if (exactSeq !== undefined) return record.event_seq === exactSeq;
    return !query || [record.event_type, record.stage, record.actor, record.task_id, record.tool, record.summary,
      label ? t(label) : "", category ? t(category) : ""].some(value => value?.toLocaleLowerCase(locale).includes(query));
  }), [all, exactSeq, locale, query, rows, selected, t]);
  const last = Math.max(0, Math.ceil(visible.length / PAGE_SIZE) - 1);
  const current = Math.min(page, last);
  const dateFormat = new Intl.DateTimeFormat(locale, { dateStyle: "short", timeStyle: "medium" });
  const taskIds = new Set(projection.dag.nodes.map(node => node.task_id));

  async function copy(text: string, kind: "evidence" | "link") {
    try {
      await navigator.clipboard.writeText(text);
      workbench.toast(t(kind === "link" ? "已复制事件链接" : "已复制事件证据"));
    } catch {
      workbench.toast(t(kind === "link" ? "无法复制事件链接" : "无法复制事件证据"));
    }
  }

  return <section id="view-events" className="view event-browser" aria-labelledby="events-title">
    <header className="view-head">
      <h2 className="view-title" id="events-title">{t("运行事件")}</h2>
      {history && <Badge>{t("已读取至事件 #{n}", { n: history.through })}</Badge>}
    </header>
    <div className="event-browser-tools">
      <div className="event-browser-search">
        <input className="field" type="search" aria-label={t("搜索运行事件")}
          placeholder={t("搜索事件号、任务、Agent 或关键词")} value={search} maxLength={180}
          onChange={e => { setSearch(e.target.value); if (e.target.value.trim()) setAll(true); setPage(0); }} />
        <div className="event-browser-scope" role="group" aria-label={t("事件范围")}>
          <button type="button" className="btn" aria-pressed={!all}
            onClick={() => { setAll(false); setPage(0); }}>{t("关键事件")}</button>
          <button type="button" className="btn" aria-pressed={all}
            onClick={() => { setAll(true); setPage(0); }}>{t("全部事件")}</button>
        </div>
      </div>
      <div className="event-browser-filters">
        {filters.map(([field, label, placeholder], index) => <label key={field}>
          {t(label)}
          <select className="field" value={selected[field] ?? ""} onChange={e => {
            const value = e.target.value;
            setSelected({ ...selected, [field]: value });
            if (field === "event_type" && value) setAll(true);
            setPage(0);
          }}>
            <option value="">{t(placeholder)}</option>
            {options[index].map(value => <option value={value} key={value}>{value}</option>)}
          </select>
        </label>)}
      </div>
    </div>
    {loading && <p className="card-note" role="status">{t("正在读取完整历史…")}</p>}
    {failed && <div className="event-browser-warning" role="alert">
      <span>{t("未能读取完整历史。")}</span><button type="button" className="btn" onClick={retry}>{t("重试")}</button>
    </div>}
    {!history && rows.length > 0 && <Notice level="info">{t("暂时显示快照中的最近 {n} 条事件。", { n: rows.length })}</Notice>}
    <p className="event-browser-count" role="status">{t("匹配 {found} 条 · 已读取 {total} 条", { found: visible.length, total: rows.length })}</p>
    {!visible.length && !loading && <Notice level="info">{t("当前已读取的记录中没有匹配事件。")}</Notice>}
    {visible.length > 0 && <ol className="event-browser-list" aria-label={t("运行事件")}>
      {visible.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE).map(({ record, label, category }) => {
        const evidence = JSON.stringify(record, null, 2);
        const link = eventLink(projection.run_id, record.event_seq);
        const taskId = record.task_id;
        const metadata = [record.actor, taskId, record.stage, record.tool].filter(Boolean).join(" · ");
        return <li key={record.event_seq}>
          <details open={record.event_seq === initialSeq || undefined}>
            <summary>
              <code>#{record.event_seq}</code>
              <span className="event-browser-main"><strong>{label ? t(label) : record.event_type ?? t("事件类型未显示")}</strong>
                {metadata && <small>{metadata}</small>}
              </span>
              {category && <Badge variant={category === "故障" ? "warn" : "muted"}>{t(category)}</Badge>}
              {record.created_at && <time dateTime={record.created_at}>{dateFormat.format(new Date(record.created_at))}</time>}
            </summary>
            <div className="event-browser-detail">
              {record.summary && <p>{record.summary}</p>}
              <pre tabIndex={0} aria-label={t("事件证据")}>{evidence}</pre>
              <div className="event-browser-actions">
                {taskId && taskIds.has(taskId) && <button type="button" className="btn"
                  onClick={() => { workbench.selectTask(taskId); document.getElementById("dock-title")?.focus(); }}>
                  {t("打开任务")}
                </button>}
                <button type="button" className="btn" onClick={() => onReplay(record.event_seq)}>{t("在复盘中查看")}</button>
                <button type="button" className="btn" onClick={() => void copy(evidence, "evidence")}>{t("复制事件证据")}</button>
                {link && <button type="button" className="btn"
                  onClick={() => void copy(link, "link")}>{t("复制事件链接")}</button>}
              </div>
            </div>
          </details>
        </li>;
      })}
    </ol>}
    {last > 0 && <nav className="event-browser-pages" aria-label={t("事件分页")}>
      <button type="button" className="btn" disabled={current === 0} onClick={() => setPage(current - 1)}>{t("较新记录")}</button>
      <span>{current + 1} / {last + 1}</span>
      <button type="button" className="btn" disabled={current === last} onClick={() => setPage(current + 1)}>{t("较早记录")}</button>
    </nav>}
  </section>;
}
