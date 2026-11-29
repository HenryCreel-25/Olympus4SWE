import { useState } from "react";
import { useT } from "../i18n";
import type { indexMilestones, MilestoneCategory } from "../lib/replayMilestones";

const PAGE_SIZE = 4;
type Groups = ReturnType<ReturnType<typeof indexMilestones>["categoriesAt"]>;

export function ReplayMilestoneOverview({ groups, selectedSeq, onEvent }: {
  groups: Groups; selectedSeq?: number; onEvent: (seq: number) => void;
}) {
  const t = useT();
  const [category, setCategory] = useState<MilestoneCategory>();
  const [page, setPage] = useState(0);
  const group = groups.find(g => g.category === category) ?? groups.find(g => g.count) ?? groups[0];
  const last = Math.max(0, Math.ceil(group.count / PAGE_SIZE) - 1);
  const current = Math.min(page, last);
  return <section className="milestone-overview" aria-labelledby="milestone-heading">
    <h3 id="milestone-heading">{t("关键节点总览")}</h3>
    <div role="group" aria-label={t("节点类别")} className="replay-row milestone-categories">
      {groups.map(g => <button type="button" className="btn" key={g.category}
        aria-pressed={group.category === g.category} onClick={() => { setCategory(g.category); setPage(0); }}>
        {t(g.category)} <span>{g.count}</span>
      </button>)}
    </div>
    {group.count ? <ul aria-label={t(group.category)}>
      {group.recent(current * PAGE_SIZE, PAGE_SIZE).map(stop =>
        <li key={stop.seq}><button className="btn" type="button"
          aria-current={selectedSeq === stop.seq ? "step" : undefined} onClick={() => onEvent(stop.seq)}>
          <code>#{stop.seq}</code> {t(stop.label)}
          {stop.target && <> · {stop.target}</>}{stop.actor && <> · {stop.actor}</>}
        </button></li>)}
    </ul> : <p>{t("截至此处还没有{category}记录。", { category: t(group.category) })}</p>}
    {last > 0 && <div className="replay-row">
      <button type="button" className="btn" disabled={current === 0} onClick={() => setPage(current - 1)}>{t("较新记录")}</button>
      <small>{current + 1} / {last + 1}</small>
      <button type="button" className="btn" disabled={current === last} onClick={() => setPage(current + 1)}>{t("较早记录")}</button>
    </div>}
  </section>;
}
