import type { RunProjection, TaskPlan } from "../api/types";
import { useT } from "../i18n";
import { Badge } from "./ui";

function boundSpec(plan: TaskPlan, projection?: RunProjection | null) {
  const spec = projection?.spec;
  if (!spec?.content_hash || !projection?.spec_approved) return undefined;
  if (plan.spec_hash) {
    return plan.spec_id === spec.spec_id && plan.spec_hash === spec.content_hash ? spec : undefined;
  }
  const design = projection.design;
  if (projection.design_approved && plan.design_hash &&
      design?.content_hash === plan.design_hash && design.design_id === plan.design_id &&
      design.spec_id === spec.spec_id && design.spec_hash === spec.content_hash) return spec;
}

export function PlanDeliveryReview({ plan, projection, onLocate }: {
  plan: TaskPlan;
  projection?: RunProjection | null;
  onLocate: (ref: string, baseline: boolean) => void;
}) {
  const t = useT();
  const spec = boundSpec(plan, projection);
  const checks = plan.delivery_checks ?? [];
  const checksByRequirement = new Map<string, Map<number, number[]>>();
  for (const [position, check] of checks.entries()) {
    const byCriterion = checksByRequirement.get(check.requirement_id) ?? new Map<number, number[]>();
    const positions = byCriterion.get(check.criterion_index) ?? [];
    positions.push(position);
    byCriterion.set(check.criterion_index, positions);
    checksByRequirement.set(check.requirement_id, byCriterion);
  }
  const rows = (spec?.requirements ?? []).flatMap((requirement) =>
    (requirement.acceptance_criteria ?? []).map((text, position) => ({
      id: requirement.id,
      index: position + 1,
      text,
      checks: checksByRequirement.get(requirement.id)?.get(position + 1) ?? [],
    })),
  );
  const matching = new Set(rows.flatMap((row) => row.checks));
  const unmatched = checks.map((_, position) => position).filter((position) => !matching.has(position));
  const missing = rows.filter((row) => !row.checks.length).length;
  if (!rows.length && !checks.length) return null;

  const commandButton = (position: number) => (
    <button
      key={position}
      type="button"
      className="approval-ref"
      onClick={() => onLocate(`/delivery_checks/${position}/command`, false)}
    >
      {t("查看检查命令")}
    </button>
  );

  return (
    <details className="approval-delivery-review">
      <summary>
        {t("核对交付检查")}{" "}
        <Badge>{t("{count} 条命令", { count: checks.length })}</Badge>{" "}
        {missing ? <Badge variant="muted">{t("{count} 条条件无计划命令", { count: missing })}</Badge> : null}
        {unmatched.length ? (
          <Badge variant="warn">{t("{count} 条命令待核对引用", { count: unmatched.length })}</Badge>
        ) : null}
      </summary>
      <p>
        {t("对照已批准的条件，核对命令的初始状态、操作顺序和预期结果。发现不一致时，可在下方要求修订并注明条件编号。")}
      </p>
      {!spec ? <p>{t("当前快照无法定位该计划绑定的已批准需求版本。")}</p> : null}
      <ul className="spec-list">
        {rows.map((row) => (
          <li key={JSON.stringify([row.id, row.index])}>
            <strong>{`${row.id}#${row.index}`}</strong>{" "}
            {row.text}
            <div>
              {row.checks.length
                ? row.checks.map(commandButton)
                : <small>{t("计划未配置此条件的命令")}</small>}
            </div>
          </li>
        ))}
        {unmatched.map((position) => {
          const check = checks[position];
          return (
            <li key={position}>
              <strong>{`${check.requirement_id}#${check.criterion_index}`}</strong>{" "}
              {t("无法从绑定的需求定位条件")}{" "}
              {commandButton(position)}
            </li>
          );
        })}
      </ul>
    </details>
  );
}
