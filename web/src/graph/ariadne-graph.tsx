import "@xyflow/react/dist/base.css";
import "../styles/graph.css";

import { useRef } from "react";
import { ReactFlowProvider } from "@xyflow/react";

import { DagGraph } from "./dag/DagGraph";
import { ArchitectureGraph } from "./design/ArchitectureGraph";
import { registerGraphHarness } from "./harness";
import type { IslandController } from "./island";
import type { ArchitectureGraphProps, DagGraphProps } from "./types";

export type * from "./types";

function useController(): IslandController {
  return useRef<IslandController>({ fit: null }).current;
}

export function DagGraphView(props: DagGraphProps) {
  const controller = useController();
  return (
    <ReactFlowProvider>
      <DagGraph {...props} controller={controller} />
    </ReactFlowProvider>
  );
}

export function ArchitectureGraphView(props: ArchitectureGraphProps) {
  const controller = useController();
  return <ReactFlowProvider><ArchitectureGraph {...props} controller={controller} /></ReactFlowProvider>;
}

registerGraphHarness();
