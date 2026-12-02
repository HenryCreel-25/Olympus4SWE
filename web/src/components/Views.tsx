import { Fragment, useState, type CSSProperties } from "react";

import type { DeliveryCriterion } from "../api/types";
import { useT } from "../i18n";
import { DELIVERY_STATUS, formatDurationMs, localizeComposite, localizeEvidenceNote, statusMeta } from "../lib/labels";
import type { Workbench, WorkbenchState } from "../state/workbench";
import { ExecutionTimeline } from "./ExecutionTimeline";
import { DesignSpecCard, GoalSpecCard } from "./spec";
import { ModelUsagePanel } from "./ModelUsagePanel";
import { ToolUsagePanel } from "./ToolUsagePanel";
import { Badge, Notice } from "./ui";

export function DesignView({ state, workbench }: { state: WorkbenchState; workbench: Workbench }) {
  const t = useT();
  const projection = state.projection;
  const spec = projection?.spec;
  const design = projection?.design;
  const focus = state.designFocus;
  const initialModuleId = focus && focus.runId === projection?.run_id && focus.designHash === design?.content_hash
    ? focus.moduleId : undefined;
  return (
    <section className="view" data-pane="design" id="view-design" aria-labelledby="design-title" hidden={state.view !== "design"}>
      <header className="view-head">
        <h2 className="view-title" id="design-title">
          {t("架构规格")}
        </h2>
        <Badge
          id="design-badge"
          variant={design && projection?.design_approved ? "ok" : spec ? "warn" : "muted"}
        >
          {design ? `DesignSpec v${design.version || 1}` : spec ? `GoalSpec v${spec.version || 1}` : t("等待规格")}
        </Badge>
      </header>
      <div className="design-grid" id="design-body">
        {!projection ? null : !spec && !design ? (
          <Notice level="info">
            {t("当前运行尚未生成 GoalSpec / DesignSpec。先新建编排提交需求，或批准当前关口后继续推进。")}
          </Notice>
        ) : (
          <>
            {design ? <DesignSpecCard design={design} projection={projection}
              active={state.view === "design" && state.runId === projection.run_id}
              initialModuleId={initialModuleId}
              onTask={id => {
                if (workbench.state.runId !== projection.run_id) return;
                workbench.setTab("overview");
                workbench.selectTask(id);
                document.getElementById("dock-title")?.focus();
              }} /> : (
                <Notice action={
                  <button type="button" className="btn" onClick={() => workbench.openBoard()}>
                    {t("查看其他运行")}
                  </button>
                }>
                  {t("此运行尚未保存 DesignSpec。请选择有设计规格的运行查看模块依赖图。")}
                </Notice>
              )}
            {spec ? <GoalSpecCard spec={spec} projection={projection} /> : null}
          </>
        )}
      </div>
    </section>
  );
}

const MATRIX_FILTERS = [
  ["failed", "✕ 失败 {count}"],
  ["pending", "◷ 待验证 {count}"],
  ["running", "▶ 验证中 {count}"],
  ["unverified_risk_accepted", "⚠ 人工接受 {count}"],
  ["verified", "✓ 已验证 {count}"],
] as const;

type CriterionEntry = { criterion: DeliveryCriterion; index: number };

function MatrixEvidence({ entries, workbench }: { entries: CriterionEntry[]; workbench: Workbench }) {
  const t = useT();
  return (
    <details className="matrix-evidence">
      <summary>{t("查看 {count} 条验收条件", { count: entries.length })}</summary>
      <ul className="matrix-criteria">
        {entries.map(({ criterion, index }) => {
          const [label, variant] = DELIVERY_STATUS[criterion.status] || DELIVERY_STATUS.unverified;
          const ref = `${criterion.requirement_id} · ${t("条件 {index}", { index: criterion.criterion_index })}`;
          return (
            <li key={index}>
              <div className="matrix-criterion-head">
                <span className="card-note">{ref}</span>
                <Badge variant={criterion.risk_accepted ? "warn" : variant}>
                  {criterion.risk_accepted ? t("未验证 · 人工接受") : label}
                </Badge>
              </div>
              <p>{criterion.text}</p>
              {criterion.reason && <p className="card-note">{localizeEvidenceNote(criterion.reason)}</p>}
              {criterion.evidence && (
                <button type="button" className="btn btn-quiet" aria-controls="dock"
                  aria-label={t("查看证据 · {ref}", { ref })} onClick={() => workbench.showDeliveryEvidence(index)}>
                  {t("查看证据")}
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </details>
  );
}

export function MatrixView({ workbench, state }: { workbench: Workbench; state: WorkbenchState }) {
  const t = useT();
  const [filter, setFilter] = useState("all");
  const projection = state.projection?.run_id === state.runId ? state.projection : null;
  const rows = projection?.traceability_matrix || [];
  const counts = new Map<string, number>();
  for (const row of rows) {
    const status = row.verification_status;
    counts.set(status, (counts.get(status) ?? 0) + 1);
  }
  const visibleRows = filter === "all" ? rows : rows.filter(row => row.verification_status === filter);
  const criteria = new Map<string, CriterionEntry[]>();
  projection?.delivery_acceptance?.criteria.forEach((criterion, index) => {
    const id = criterion.requirement_id;
    const group = criteria.get(id) ?? [];
    group.push({ criterion, index });
    criteria.set(id, group);
  });
  const columns = [t("来源与需求描述"), t("设计模块"), t("承接任务"), t("验收状态与证据")];
  return (
    <section className="view" data-pane="matrix" id="view-matrix" aria-labelledby="matrix-title" hidden={state.view !== "matrix"}>
      <header className="view-head">
        <h2 className="view-title" id="matrix-title">
          {t("需求追踪矩阵")}
        </h2>
      </header>
      {rows.length > 0 && <div className="matrix-filters" id="fr-strip" role="group" aria-label={t("筛选需求验证状态")}>
        <button type="button" className="btn" aria-pressed={filter === "all"}
          onClick={() => setFilter("all")}>{t("全部需求 {count}", { count: rows.length })}</button>
        {MATRIX_FILTERS.map(([status, label]) => {
          const count = counts.get(status) ?? 0;
          return (count > 0 || filter === status) && (
            <button type="button" className="btn" key={status} aria-pressed={filter === status}
              onClick={() => setFilter(status)}>{t(label, { count })}</button>
          );
        })}
      </div>}
      {visibleRows.length === 0 ? <Notice level="info">
        {t(rows.length ? "没有符合当前状态的需求。" : "当前运行尚未记录可追踪的需求。")}
      </Notice> : <div className="table-wrapper scroller" tabIndex={0} role="region" aria-labelledby="matrix-caption">
        <table className="matrix-table">
          <caption id="matrix-caption">{t("需求、设计模块、任务与验收结果四级追踪表")}</caption>
          <thead>
            <tr>
              <th scope="col">{t("需求编号")}</th>
              {columns.map(column => <th scope="col" key={column}>{column}</th>)}
            </tr>
          </thead>
          <tbody id="matrix-tbody">
            {visibleRows.map((row) => {
              const meta = statusMeta(row.verification_status);
              const modules = row.design_modules || [];
              const tasks = row.task_ids || [];
              const evidence = criteria.get(row.requirement_id);
              return (
                <tr key={row.requirement_id}>
                  <th scope="row">{row.requirement_id}</th>
                  <td data-column={columns[0]}>
                    <strong>{row.source_ref}</strong>
                    {` · ${row.description}`}
                  </td>
                  <td data-column={columns[1]}>
                    {modules.length
                      ? modules.map((module, index) => (
                          <Fragment key={module.id}>
                            {index ? " " : null}
                            <button
                              type="button"
                              className="lane-chip"
                              data-jump-design={module.id}
                              title={module.name || ""}
                              onClick={() => workbench.openDesignModule(module.id)}
                            >
                              {module.id}
                            </button>
                          </Fragment>
                        ))
                      : "—"}
                  </td>
                  <td data-column={columns[2]}>
                    {tasks.length
                      ? tasks.map((taskId, index) => (
                          <Fragment key={taskId}>
                            {index ? " " : null}
                            <button
                              type="button"
                              className="lane-chip"
                              data-jump-task={taskId}
                              aria-controls="dock"
                              onClick={() => {
                                workbench.setTab("overview");
                                workbench.selectTask(taskId);
                                document.getElementById("dock-title")?.focus();
                              }}
                            >
                              {taskId}
                            </button>
                          </Fragment>
                        ))
                      : "—"}
                  </td>
                  <td data-column={columns[3]}>
                    <Badge variant={meta.variant}>{`${meta.glyph} ${t(row.verification_label)}`}</Badge>{" "}
                    <span className="card-note">{localizeEvidenceNote(row.evidence_note)}</span>
                    {evidence && <MatrixEvidence entries={evidence} workbench={workbench} />}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>}
    </section>
  );
}

export function WaterfallView({ state, workbench, onReplay }: {
  state: WorkbenchState; workbench: Workbench; onReplay: (seq: number) => void;
}) {
  const t = useT();
  const turns = state.projection?.waterfall_turns || [];
  const projection = state.projection;
  return (
    <section
      className="view"
      data-pane="waterfall"
      id="view-waterfall"
      aria-labelledby="waterfall-title"
      hidden={state.view !== "waterfall"}
    >
      <header className="view-head">
        <h2 className="view-title" id="waterfall-title">
          {t("Turn 瀑布")}
        </h2>
        <Badge id="waterfall-count">{t("{count} turns", { count: turns.length })}</Badge>
      </header>
      {state.view === "waterfall" && projection && projection.run_id === state.runId && (
        <Fragment key={projection.run_id}>
          <ModelUsagePanel projection={projection} />
          <ToolUsagePanel projection={projection} workbench={workbench} />
          <ExecutionTimeline projection={projection} workbench={workbench} onReplay={onReplay} />
        </Fragment>
      )}
      <div className="waterfall" id="waterfall-list">
        {!turns.length ? (
          <Notice level="info">{t("当前运行尚无已记录的执行回合。")}</Notice>
        ) : (
          turns.map((turn) => {
            const meta = statusMeta(turn.status);
            const timed = (Number(turn.duration_ms) || 0) > 0;
            const offset = Math.min(90, Math.max(0, Number(turn.offset_pct) || 0));
            const width = Math.min(100 - offset, Math.max(8, Number(turn.width_pct) || 8));
            const barStyle = { "--wf-offset": `${offset}%`, "--wf-fill": `${width}%` } as CSSProperties;
            return (
              <article
                className="wf-row"
                data-status={turn.status}
                data-timed={timed ? "true" : "false"}
                key={turn.turn_id}
              >
                <div className="wf-actor">
                  <span>{turn.actor}</span>
                  <Badge variant={meta.variant}>{meta.label}</Badge>
                </div>
                <div className="wf-main">
                  <span className="wf-title">{localizeComposite(turn.title)}</span>
                  <span className="wf-summary">{localizeComposite(turn.summary)}</span>
                  {timed ? (
                    <span className="wf-track">
                      <span className="wf-bar" style={barStyle} />
                    </span>
                  ) : (
                    <span className="wf-track wf-track-untimed" aria-hidden="true">
                      <span className="wf-marker" />
                    </span>
                  )}
                  <span className="wf-summary">{turn.receipt ? turn.receipt.one_line : ""}</span>
                  {turn.manifest_md ? (
                    <div className="tool-list">
                      <details className="tool-row">
                        <summary>
                          <span className="tool-mark">▤</span>
                          <span className="tool-name">MANIFEST.md</span>
                          <span className="tool-target">{localizeComposite(turn.title)}</span>
                          <span className="tool-duration" />
                        </summary>
                        <pre className="tool-body">{turn.manifest_md}</pre>
                      </details>
                    </div>
                  ) : null}
                </div>
                <div className="wf-meta">
                  <span>{formatDurationMs(turn.duration_ms)}</span>
                  <span>{turn.steps > 0 ? t("{count} steps", { count: turn.steps }) : t("事件节点")}</span>
                </div>
              </article>
            );
          })
        )}
      </div>
    </section>
  );
}
