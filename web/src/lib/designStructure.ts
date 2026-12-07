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
  const dependencies = new Map<string, ArchitectureGraphProps["edges"][number]>();
  for (const contract of contracts.values()) {
    const source = contract.provider_module_id;
    if (!modules.has(source)) continue;
    for (const target of new Set(contract.consumer_module_ids || [])) {
      if (!modules.has(target)) continue;
      const id = JSON.stringify([source, target]);
      const dependency = dependencies.get(id) ?? { id, source, target, contracts: [] };
      dependency.contracts.push(contract.id);
      dependencies.set(id, dependency);
    }
  }
  const nodes = Array.from(modules.values(), module => ({
    id: module.id, name: module.name, requirements: module.requirement_refs || [],
  }));
  return { modules, contracts, edges: Array.from(dependencies.values()), nodes };
}
