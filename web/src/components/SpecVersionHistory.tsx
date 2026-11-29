import { useMemo, useState } from "react";

import { useT } from "../i18n";
import { versionDecisionLabels, versionLabels, type SpecVersionHistory as VersionHistory,
  type SavedVersion, type VersionApproval } from "../lib/specVersions";

const PAGE_SIZE = 6;

export function SpecVersionHistory({ history, through, onEvent }: {
  history: VersionHistory; through: number; onEvent: (seq: number) => void;
}) {
  const t = useT();
  const [page, setPage] = useState(0);
  const entries = useMemo(() => [...history.versions, ...history.unlinked_approvals]
    .sort((a, b) => b.event_seq - a.event_seq), [history]);
  const pages = Math.ceil(entries.length / PAGE_SIZE);
  const current = Math.min(page, Math.max(0, pages - 1));

  const jump = (seq: number, label: string) => <button type="button" className="btn"
    onClick={() => onEvent(seq)}>{label} · #{seq}</button>;
  const context = (record: SavedVersion | VersionApproval) => <small className="version-context">
    {record.actor && <span>{record.actor}</span>}
    {record.created_at && <time dateTime={record.created_at}>{record.created_at}</time>}
  </small>;
  const decision = (approval: VersionApproval) => <div className="version-source replay-row" key={approval.event_seq}>
    {jump(approval.event_seq, t(versionDecisionLabels[approval.decision]))}{context(approval)}
  </div>;

  return <section className="version-history" aria-label={t("规格版本追溯")}>
    <details>
      <summary>{t("规格版本追溯")} · {entries.length}</summary>
      <p className="card-note">{t("版本记录截至事件 #{n}", { n: through })}</p>
      {!entries.length && <p>{t("此时尚无规格版本或相关审批记录。")}</p>}
      {entries.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE).map(record => {
        const approval = "decision" in record;
        const label = t(versionLabels[record.target]);
        const version = approval ? t("保存记录未匹配")
          : record.version === undefined ? t("版本号未记录") : "v" + record.version;
        return <article key={record.event_seq} className="version-card" aria-label={label + " · " + version}>
          <div className="replay-row">
            <strong>{label}</strong><span className="badge" data-variant={approval ? "warn" : "muted"}>{version}</span>
            {record.artifact_id && <code>{record.artifact_id}</code>}
          </div>
          {record.content_hash ? <code className="version-fingerprint">{record.content_hash}</code>
            : <small className="card-note">{t("内容指纹未记录")}</small>}
          {approval ? decision(record) : <>
            <div className="version-source replay-row">
              {jump(record.event_seq, t("查看保存事件"))}{context(record)}
            </div>
            {!record.approvals.length && <small className="card-note">{t("尚无匹配的审批决定")}</small>}
            {record.approvals.length > 0 && decision(record.approvals.at(-1)!)}
            {record.approvals.length > 1 && <details>
              <summary>{t("更早的审批决定（{n}）", { n: record.approvals.length - 1 })}</summary>
              {record.approvals.slice(0, -1).reverse().map(decision)}
            </details>}
          </>}
        </article>;
      })}
      {pages > 1 && <nav className="replay-row" aria-label={t("版本记录分页")}>
        <button type="button" className="btn" disabled={current === 0}
          onClick={() => setPage(current - 1)}>{t("较新记录")}</button>
        <span>{current + 1} / {pages}</span>
        <button type="button" className="btn" disabled={current === pages - 1}
          onClick={() => setPage(current + 1)}>{t("较早记录")}</button>
      </nav>}
    </details>
  </section>;
}
