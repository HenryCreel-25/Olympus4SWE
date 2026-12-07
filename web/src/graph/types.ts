/**
 * Public JSON contract between the vanilla Ariadne console (host) and the Graph Island.
 *
 * The host owns domain wording (status labels, localisation); the island owns geometry,
 * routing and visual channels. Nothing here references Olympus backend internals.
 */

export type DagTone = "ok" | "live" | "bad" | "warn" | "muted" | "planned";

export type EdgeTone = "default" | "critical" | "blocked" | "running";

export interface DagPill {
  text: string;
  tone?: "warn" | "live" | "muted";
}

export interface DagNodeView {
  /** Stable task identifier; rendered as `data-task-id`. */
  id: string;
  /** Wave index from the projection; cards of one wave share a column. */
  layer: number;
  /** Raw display status; rendered as `data-status`. */
  status: string;
  /** Semantic surface/border tone of the card. */
  tone: DagTone;
  /** Row 2 (`role · kind`, or a retry note). */
  meta: string;
  /** Row 3 status capsule text, glyph included (`✓ 已验收`). */
  statusText: string;
  /** Optional row 1 badge (`×2`, `⚠ 风险`, `重试中`). */
  pill?: DagPill | null;
  /** Accessible name of the card. */
  ariaLabel: string;
  /** Native tooltip (task title). */
  title?: string;
  /** Extra stable hooks kept from the SVG renderer. */
  issue?: string;
  risk?: boolean;
}

export interface DagEdgeView {
  source: string;
  target: string;
  critical?: boolean;
  blocked?: boolean;
  running?: boolean;
}

export interface DagGraphProps {
  runId: string;
  nodes: DagNodeView[];
  edges: DagEdgeView[];
  selectedId?: string | null;
  onSelect?: (id: string) => void;
  emptyMessage?: string;
  ariaLabel?: string;
}

export type ArchitectureSelection = { kind: "module" | "interface"; id: string };

export interface ArchitectureGraphProps {
  runId: string;
  nodes: { id: string; name: string; requirements: string[] }[];
  edges: { id: string; source: string; target: string; contracts: string[] }[];
  showDependencies: boolean;
  selection?: ArchitectureSelection;
  onSelect: (selection: ArchitectureSelection) => void;
}

export interface GraphIslandHandle<P> {
  update(props: P): void;
  fitView(): void;
  destroy(): void;
}

export interface AriadneGraphAPI {
  readonly version: string;
  mountDag(container: HTMLElement, initialProps: DagGraphProps): GraphIslandHandle<DagGraphProps>;
}
