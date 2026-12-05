import { Fragment } from "react";

import { localized, useT } from "../i18n";
import type { Workbench, WorkbenchState } from "../state/workbench";
import { statusMeta, VIEWS, type View } from "../lib/labels";
import { Badge, StatCells } from "./ui";

const VIEW_LABELS: Record<View, string> = localized({
  topology: "工作流",
  design: "架构规格",
  matrix: "追踪矩阵",
  waterfall: "执行瀑布",
  events: "事件浏览",
});

const STAGE_GLYPHS: Record<string, string> = { done: "✓", active: "▶", blocked: "✕", skipped: "—" };

/**
 * The backend ships these stage labels as Chinese literals
 * (`projection._build_stage_pipeline`). Map by the stable stage id so the English
 * locale reads in English, and fall back to whatever the backend sent.
 */
const STAGE_LABEL_SOURCES: Record<string, string> = {
  align: "要求",
  design: "设计",
  plan: "分解",
  execute: "执行",
  verify: "验收",
};

export function StageHeader({ workbench, state, onReplay }: {
  workbench: Workbench; state: WorkbenchState; onReplay: () => void;
}) {
  const t = useT();
  const projection = state.projection;
  const runMeta = projection ? statusMeta(projection.status) : null;
  const budgetHold = projection?.hitl_banner?.kind === "budget_exhausted";
  const connection = workbench.connectionText();
  const progress = projection?.progress;
  const paused = projection?.status === "paused";
  const hasTasks = Boolean(projection?.dag.nodes.length);
  const showPause = Boolean(projection && hasTasks && (projection.status === "running" || paused));
  const canReopen = Boolean(projection && projection.status === "completed");
  const hasFailedDeliveryCriteria = (projection?.delivery_acceptance?.counts.failed ?? 0) > 0;
  const stages = projection?.stage_pipeline || [];
  return (
    <header className="stage-head">
      <div className="stage-title-row">
        <div className="stage-title-group">
          <h1 className="stage-title" id="run-title">
            {projection?.title || t("Ariadne 研发编排控制台")}
          </h1>
          <span className="badge" data-variant={runMeta?.variant || "muted"} id="run-kicker">
            {budgetHold ? `◷ ${t("预算暂停")}`
              : runMeta ? `${runMeta.glyph} ${runMeta.label}` : t("准备就绪")}
          </span>
          {hasFailedDeliveryCriteria && (
            <Badge variant="bad" id="run-delivery-outcome">{t("✕ 交付未通过")}</Badge>
          )}
          <span className="badge" data-variant="warn" id="run-connection" role="status" hidden={!connection}>
            {connection}
          </span>
        </div>
        <nav className="view-switcher" aria-label={t("视图切换")}>
          {VIEWS.map((view) => (
            <a
              key={view}
              className="rail-link"
              href={`#${view}`}
              data-view={view}
              aria-current={state.view === view ? "page" : undefined}
              onClick={(event) => {
                event.preventDefault();
                workbench.setView(view);
              }}
            >
              <span className="rail-label">{VIEW_LABELS[view]}</span>
            </a>
          ))}
        </nav>
        <div className="stage-actions">
          {projection && projection.run_id === state.runId && (
            <button className="btn" type="button" onClick={onReplay}>{t("故障复盘")}</button>
          )}
          <button
            type="button"
            className="btn"
            id="btn-reopen-run"
            hidden={!canReopen}
            onClick={() => workbench.openReopenRun()}
          >
            {t("追加工单")}
          </button>
          <button
            type="button"
            className="btn"
            id="btn-dock-open"
            hidden={state.dockOpen}
            onClick={() => workbench.setDockOpen(true, true)}
          >
            {t("检查器")}
          </button>
          <button
            type="button"
            className={paused ? "btn btn-primary" : "btn btn-danger"}
            id="btn-toggle-pause"
            hidden={!showPause}
            disabled={workbench.recoveryPending()}
            onClick={() => void workbench.togglePause()}
          >
            {paused ? t("恢复运行") : t("暂停调度")}
          </button>
        </div>
      </div>
      <div className="stage-bar-row">
        <nav className="stage-pipeline" id="stage-pipeline" aria-label={t("阶段进度")}>
          {stages.map((stage, index) => {
            const source = stage.id ? STAGE_LABEL_SOURCES[stage.id] : undefined;
            const label = source ? t(source) : stage.label;
            return (
              <Fragment key={stage.id || index}>
                <span className="stage-step" data-status={stage.status}>
                  {`${STAGE_GLYPHS[stage.status] || "◷"} ${label}`}
                </span>
                {index < stages.length - 1 ? <span className="stage-step-arrow">→</span> : null}
              </Fragment>
            );
          })}
        </nav>
        <div className="stat-band" id="stat-band" aria-label={t("运行指标")}>
          {progress && progress.total_tasks > 0 ? (
            <StatCells
              items={[
                {
                  label: t("已验收任务"),
                  value: `${progress.verified_tasks} / ${progress.total_tasks} · ${Math.floor(
                    (progress.verified_tasks * 100) / progress.total_tasks,
                  )}%`,
                },
              ]}
            />
          ) : null}
        </div>
      </div>
    </header>
  );
}
