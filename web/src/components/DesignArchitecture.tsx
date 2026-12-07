import { useMemo, useState, type ReactNode } from "react";

import type { DesignSpec, RunProjection } from "../api/types";
import type { ArchitectureSelection } from "../graph/types";
import { useT } from "../i18n";
import { designStructure, formatSchemaFields } from "../lib/designStructure";
import { statusMeta, taskDisplayStatus } from "../lib/labels";
import { ArchitectureGraphHost } from "./GraphHost";
import { Badge, KeyValues, Notice, Row } from "./ui";
import "../styles/architecture.css";

export function DesignArchitecture({ design, projection, active, table, onTask, initialModuleId }: {
  design: DesignSpec; projection: RunProjection; active: boolean; table: ReactNode; onTask: (id: string) => void;
  initialModuleId?: string;
}) {
  const t = useT();
  const [graph, setGraph] = useState(true);
  const [showDependencies, setShowDependencies] = useState(true);
  const [selection, setSelection] = useState<ArchitectureSelection | undefined>(
    initialModuleId ? { kind: "module", id: initialModuleId } : undefined,
  );
  const structure = useMemo(() => designStructure(design), [design]);
  const module = selection?.kind === "module" ? structure.modules.get(selection.id) : undefined;
  const contract = selection?.kind === "interface" ? structure.contracts.get(selection.id) : undefined;
  const interfaces = module ? Array.from(structure.contracts.values()).filter(
    item => item.provider_module_id === module.id || item.consumer_module_ids?.includes(module.id),
  ) : [];
  const entities = (design.data_models || []).filter(entity => module
    ? entity.owner_module_id === module.id : contract?.data_entity_refs?.includes(entity.name));
  const reference = module?.id ?? contract?.id;
  const plan = projection.plan;
  const bound = Boolean(plan && design.design_id && design.content_hash && plan.design_id === design.design_id &&
    plan.design_hash === design.content_hash);
  const related = bound && reference ? projection.dag.nodes.filter(task =>
    task.design_refs?.includes(reference)) : [];
  const selected = selection ? selection.kind + ":" + selection.id : "";
  const list = (items: readonly string[] | undefined) => items?.length ? items.join(", ") : t("（无）");

  return <section className="design-architecture" aria-labelledby="architecture-structure-title">
    <header className="architecture-toolbar">
      <div>
        <h4 id="architecture-structure-title">{t("模块与接口")}</h4>
        <p>{t("{modules} 个模块 · {interfaces} 个接口", {
          modules: structure.modules.size, interfaces: structure.contracts.size,
        })}</p>
      </div>
      <div className="architecture-switch" role="group" aria-label={t("架构结构视图")}>
        <button type="button" className="btn" aria-pressed={!graph} onClick={() => setGraph(false)}>{t("架构表格")}</button>
        <button type="button" className="btn" aria-pressed={graph} onClick={() => setGraph(true)}>{t("模块依赖图")}</button>
      </div>
    </header>
    {!graph ? table : active && <div className="architecture-grid">
      <div className="architecture-canvas">
        {structure.edges.length > 0 && <label className="architecture-dependencies">
          <input type="checkbox" checked={showDependencies}
            onChange={event => setShowDependencies(event.currentTarget.checked)} />
          {t("显示依赖线")}
        </label>}
        {structure.nodes.length ? <ArchitectureGraphHost runId={projection.run_id} nodes={structure.nodes}
          edges={structure.edges} showDependencies={showDependencies} selection={selection} onSelect={setSelection} />
          : <Notice>{t("此规格尚未记录可绘制的模块。")}</Notice>}
      </div>
      <section className="architecture-details" aria-labelledby="architecture-detail-title">
        <header className="architecture-inspector-header">
          <h4 id="architecture-detail-title" tabIndex={-1}>{t("架构关系详情")}</h4>
          <label className="architecture-picker">
            {t("定位模块或接口")}
            <select className="field" value={selected} onChange={event => {
              const value = event.currentTarget.value;
              setSelection(value ? value.startsWith("module:")
                ? { kind: "module", id: value.slice(7) } : { kind: "interface", id: value.slice(10) } : undefined);
            }}>
              <option value="">{t("选择模块或接口")}</option>
              <optgroup label={t("模块")}>
                {structure.nodes.map(node => <option key={node.id} value={"module:" + node.id}>{node.id} · {node.name}</option>)}
              </optgroup>
              <optgroup label={t("接口契约")}>
                {Array.from(structure.contracts.keys(), id => <option key={id} value={"interface:" + id}>{id}</option>)}
              </optgroup>
            </select>
          </label>
        </header>
        {!module && !contract && <p className="architecture-empty">
          {t("点击图中的模块，或从上方选择接口，查看设计和任务。")}
        </p>}
        {module && <>
          <div className="architecture-inspector-section">
            <h5 className="architecture-selection">{module.name} <Badge>{module.id}</Badge></h5>
            <KeyValues>
              <Row label={t("职责")}>{module.responsibility}</Row>
              <Row label={t("关联需求")} mono>{list(module.requirement_refs)}</Row>
              <Row label={t("目标路径")} mono>{list(module.target_paths)}</Row>
            </KeyValues>
            {interfaces.length > 0 && <div className="architecture-links">
              {interfaces.map(item => <button type="button" className="btn" key={item.id}
                onClick={() => setSelection({ kind: "interface", id: item.id })}>{item.id}</button>)}
            </div>}
          </div>
        </>}
        {contract && <div className="architecture-inspector-section">
          <h5 className="architecture-selection"><code>{contract.id}</code> <Badge>{contract.protocol || "http_or_fn"}</Badge></h5>
          <div className="architecture-endpoints">
            <div><small>{t("提供模块")}</small><code>{contract.provider_module_id}</code></div>
            <span aria-hidden="true">→</span>
            <div><small>{t("调用模块")}</small>{contract.consumer_module_ids?.length
              ? <code>{list(contract.consumer_module_ids)}</code> : t("未记录内部调用模块")}</div>
          </div>
          <KeyValues>
            <Row label={t("接口签名")} mono>{contract.signature}</Row>
            <Row label={t("输入")} mono>{formatSchemaFields(contract.input_schema) || t("（无）")}</Row>
            <Row label={t("输出")} mono>{formatSchemaFields(contract.output_schema) || t("（无）")}</Row>
            <Row label={t("错误场景")}>{list(contract.error_cases)}</Row>
          </KeyValues>
        </div>}
        {(module || contract) && <>
          <div className="architecture-inspector-section">
            <h5>{t("数据模型")}</h5>
            {entities.length ? <ul className="spec-list">
              {entities.map(entity => <li key={entity.name}>
                <strong>{entity.name}</strong> <Badge>{entity.owner_module_id}</Badge>
                <div className="mono">{list(entity.fields)}</div>
                {entity.notes && <small>{entity.notes}</small>}
              </li>)}
            </ul> : <p className="card-note">{contract ? list(contract.data_entity_refs) : t("（无）")}</p>}
          </div>
          <div className="architecture-inspector-section">
            <h5>{t("关联任务")}</h5>
            {related.length ? <ul className="architecture-tasks">
              {related.map(task => {
                const status = statusMeta(taskDisplayStatus(task, projection), task.accepted_risk_reason);
                return <li key={task.task_id}>
                  <button type="button" className="btn architecture-task"
                    aria-label={t("打开任务 {id}", { id: task.task_id })} onClick={() => onTask(task.task_id)}>
                    <span className="architecture-task-title">
                      <code>{task.task_id}</code> <strong>{task.title}</strong>
                      <Badge variant={status.variant}>{status.glyph} {status.label}</Badge>
                      <span className="architecture-task-arrow" aria-hidden="true">→</span>
                    </span>
                    <small>{t("写入范围")} <code>{list(task.write_scope)}</code></small>
                  </button>
                </li>;
              })}
            </ul> : <p className="card-note">{t(bound ? "当前选择尚无明确关联的任务。" : "尚无绑定此设计版本的任务计划。")}</p>}
          </div>
        </>}
      </section>
    </div>}
  </section>;
}
