import type { DesignSpec } from "../api/types";
import type { ArchitectureGraphProps } from "../graph/types";

type SchemaField = NonNullable<NonNullable<DesignSpec["interfaces"]>[number]["input_schema"]>[number];

export function formatSchemaFields(fields: SchemaField[] | undefined): string {
  return (fields || []).map(field =>
    field.name + ": " + field.type_expr + (field.required === false ? "?" : "") +
    (field.constraints ? " (" + field.constraints + ")" : ""),
  ).join(", ");
}

export function designStructure(design: DesignSpec) {
  const modules = new Map((design.modules || []).map(module => [module.id, module]));
  const contracts = new Map((design.interfaces || []).map(contract => [contract.id, contract]));
  const edges: ArchitectureGraphProps["edges"] = [];
  for (const contract of contracts.values()) {
    if (!modules.has(contract.provider_module_id)) continue;
    for (const consumer of new Set(contract.consumer_module_ids || [])) {
      if (!modules.has(consumer)) continue;
      edges.push({ id: JSON.stringify([contract.id, contract.provider_module_id, consumer]),
        source: contract.provider_module_id, target: consumer, contract: contract.id });
    }
  }
  const nodes = Array.from(modules.values(), module => ({
    id: module.id, name: module.name, requirements: module.requirement_refs || [],
  }));
  return { modules, contracts, edges, nodes };
}
