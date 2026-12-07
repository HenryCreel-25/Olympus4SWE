import { useMemo } from "react";
import { Handle, Position, type EdgeTypes, type Node, type NodeProps, type NodeTypes } from "@xyflow/react";

import { useT } from "../../i18n";
import { GraphCanvas, frameHeight, useMarkerPrefix } from "../canvas/GraphCanvas";
import { useGraphIsland } from "../canvas/useGraphIsland";
import { OrthogonalEdge, type OrthogonalEdgeType } from "../edges/OrthogonalEdge";
import type { IslandController } from "../island";
import { CARD_W, cardHeights, layeredGeometry, runElk, type Geometry, type LayoutMode } from "../layout/shared";
import type { ArchitectureGraphProps } from "../types";

type Structure = Pick<ArchitectureGraphProps, "nodes" | "edges">;
type Layout = Geometry & { signature: string; mode: LayoutMode };
type ModuleNode = Node<{
  label: string;
  requirements: string[];
  active: boolean;
  relation?: "related" | "dim";
  select: () => void;
}, "module">;

async function layoutArchitecture({ nodes, edges }: Structure, signature: string): Promise<Layout> {
  const heights = cardHeights(nodes, edges);
  try {
    const geometry = await runElk({
      id: "architecture",
      layoutOptions: {
        "elk.algorithm": "layered",
        "elk.direction": "RIGHT",
        "elk.edgeRouting": "ORTHOGONAL",
        "elk.layered.spacing.nodeNodeBetweenLayers": "120",
        "elk.layered.spacing.edgeEdgeBetweenLayers": "36",
        "elk.spacing.nodeNode": "32",
        "elk.randomSeed": "1",
      },
      children: nodes.map(node => ({ id: node.id, width: CARD_W, height: heights.get(node.id) })),
      edges: edges.map(edge => ({ id: edge.id, sources: [edge.source], targets: [edge.target] })),
    }, nodes.length, edges.length, 0, heights);
    return { ...geometry, signature, mode: "elk" };
  } catch {
    return { ...layeredGeometry(nodes.map((node, layer) => ({ id: node.id, layer: layer % 2 })), edges,
      { layerGap: 120, rowGap: 42, top: 0 }), signature, mode: "fallback" };
  }
}

function ModuleCard({ id, data }: NodeProps<ModuleNode>) {
  return <div className="ag-design-node">
    <Handle type="target" position={Position.Left} className="ag-handle" />
    <button type="button" className="ag-card ag-design-module nodrag nopan" data-module-id={id}
      aria-pressed={data.active} data-lineage={data.relation}
      aria-label={id + " " + data.label} title={data.label} onClick={data.select}>
      <span className="ag-card-id">{id}</span>
      <strong className="ag-design-module-name">{data.label}</strong>
      {data.requirements.length > 0 && <span className="ag-card-meta" title={data.requirements.join(" · ")}>
        {data.requirements.join(" · ")}
      </span>}
    </button>
    <Handle type="source" position={Position.Right} className="ag-handle" />
  </div>;
}

const moduleTypes: NodeTypes = { module: ModuleCard };
const dependencyTypes: EdgeTypes = { orthogonal: OrthogonalEdge };

export function ArchitectureGraph({ runId, nodes, edges, showDependencies, selection, onSelect, controller }:
  ArchitectureGraphProps & { controller: IslandController }) {
  const t = useT();
  const prefix = useMarkerPrefix();
  const signature = useMemo(() => JSON.stringify([
    runId, nodes.map(node => node.id), edges.map(edge => edge.id),
  ]), [runId, nodes, edges]);
  const { current } = useGraphIsland({ nodes, edges }, signature, layoutArchitecture);
  const related = new Set(selection?.kind === "module" ? [selection.id] : []);
  const relatedEdges = new Set<string>();
  for (const edge of edges) {
    if (selection?.kind === "interface" ? edge.contracts.includes(selection.id)
      : edge.source === selection?.id || edge.target === selection?.id) {
      relatedEdges.add(edge.id);
      related.add(edge.source);
      related.add(edge.target);
    }
  }
  const moduleNodes: ModuleNode[] = current ? nodes.map(node => ({
    id: node.id, type: "module", position: current.positions.get(node.id) ?? { x: 0, y: 0 },
    width: CARD_W, height: current.heights.get(node.id),
    data: {
      label: node.name, requirements: node.requirements,
      active: selection?.kind === "module" && selection.id === node.id,
      relation: related.size ? (related.has(node.id) ? "related" : "dim") : undefined,
      select: () => onSelect({ kind: "module", id: node.id }),
    },
  })) : [];
  const dependencyEdges: OrthogonalEdgeType[] = current && showDependencies ? edges.map(edge => {
    const focused = relatedEdges.has(edge.id);
    const tone = focused ? "critical" : "default";
    return {
      id: edge.id, source: edge.source, target: edge.target, type: "orthogonal", zIndex: focused ? 1 : 0,
      data: {
        points: current.routes.get(edge.id) ?? [],
        tone, markerId: prefix + "-" + tone,
        lineage: relatedEdges.size > 0 && !focused ? "dim" : undefined,
      },
    };
  }) : [];
  return <GraphCanvas graph="architecture" layout={current}
    height={frameHeight(current?.height ?? 0, 280, 480)} minFitZoom={0.56}
    ariaLabel={t("模块与接口关系图")} nodes={moduleNodes} edges={dependencyEdges}
    nodeTypes={moduleTypes} edgeTypes={dependencyTypes} markerPrefix={prefix} controller={controller} />;
}
