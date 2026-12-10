import type { GraphResponse, RunStreamEvent } from "../api";

export type NodeVisualState =
  | "pending"
  | "active"
  | "completed"
  | "awaiting_approval"
  | "blocked";

interface NodeLayout {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

interface GraphCanvasProps {
  graph: GraphResponse | null;
  graphError: string | null;
  events: RunStreamEvent[];
  scrubberIndex: number;
  isStreaming: boolean;
  isCacheHit: boolean;
  selectedNode: string | null;
  onSelectNode: (nodeId: string) => void;
}

const NODE_W = 148;
const NODE_H = 52;

function deriveNodeStates(
  nodeIds: string[],
  events: RunStreamEvent[],
  scrubberIndex: number,
  isStreaming: boolean,
): {
  states: Record<string, NodeVisualState>;
  elapsedByNode: Record<string, number | null>;
  activeEdge: { source: string; target: string } | null;
} {
  const states: Record<string, NodeVisualState> = {};
  const elapsedByNode: Record<string, number | null> = {};
  for (const id of nodeIds) {
    states[id] = "pending";
    elapsedByNode[id] = null;
  }

  const slice = events.slice(0, Math.max(0, scrubberIndex + 1));
  let prevNode: string | null = null;
  let lastNode: string | null = null;

  for (let i = 0; i < slice.length; i += 1) {
    const ev = slice[i];
    if (ev.event === "node") {
      const nId = String(ev.data.node ?? "");
      const kind = String(ev.data.kind ?? "");
      if (!nId || !(nId in states)) continue;

      if (typeof ev.data.elapsed_ms === "number") {
        elapsedByNode[nId] = ev.data.elapsed_ms;
      } else if (typeof ev.data.latency_ms === "number") {
        elapsedByNode[nId] = ev.data.latency_ms;
      }

      if (kind === "block" || kind === "fail" || kind === "grounding_fail" || kind === "patch_fail" || kind === "rejected") {
        states[nId] = "blocked";
      } else {
        states[nId] = "completed";
      }
      prevNode = lastNode;
      lastNode = nId;
    } else if (ev.event === "interrupt") {
      const kind = String(ev.data.kind ?? "");
      if (kind === "approval" && "approval" in states) {
        states.approval = "awaiting_approval";
        prevNode = lastNode;
        lastNode = "approval";
      }
    }
  }

  if (lastNode && isStreaming && scrubberIndex === events.length - 1 && states[lastNode] === "completed") {
    states[lastNode] = "active";
  } else if (lastNode && scrubberIndex >= 0 && scrubberIndex < events.length - 1 && states[lastNode] !== "blocked") {
    states[lastNode] = "active";
  }

  const activeEdge = prevNode && lastNode && prevNode !== lastNode ? { source: prevNode, target: lastNode } : null;
  return { states, elapsedByNode, activeEdge };
}

function buildTwoRowLayout(nodeIds: string[]): Record<string, NodeLayout> {
  const layout: Record<string, NodeLayout> = {};
  const split = Math.ceil(nodeIds.length / 2);
  const top = nodeIds.slice(0, split);
  const bottom = nodeIds.slice(split);

  const padX = 24;
  const colStepTop = top.length > 1 ? (1080 - padX * 2 - NODE_W) / (top.length - 1) : 0;
  top.forEach((id, idx) => {
    layout[id] = {
      id,
      x: Math.round(padX + idx * colStepTop),
      y: 38,
      w: NODE_W,
      h: NODE_H,
    };
  });

  const colStepBot = bottom.length > 1 ? (1080 - padX * 2 - NODE_W) / (bottom.length - 1) : 0;
  bottom.forEach((id, idx) => {
    layout[id] = {
      id,
      x: Math.round(padX + idx * colStepBot),
      y: 168,
      w: NODE_W,
      h: NODE_H,
    };
  });

  return layout;
}

function stateBadgeText(st: NodeVisualState, elapsedMs: number | null): string {
  if (st === "completed") return elapsedMs !== null ? `✓ ${Math.round(elapsedMs)}ms` : "✓ ok";
  if (st === "active") return "● active";
  if (st === "awaiting_approval") return "⏸ approval";
  if (st === "blocked") return "🛡 blocked";
  return "pending";
}

export function GraphCanvas({
  graph,
  graphError,
  events,
  scrubberIndex,
  isStreaming,
  isCacheHit,
  selectedNode,
  onSelectNode,
}: GraphCanvasProps) {
  if (graphError) {
    return <div className="state-box state-error">Failed to load graph topology: {graphError}</div>;
  }
  if (!graph) {
    return <div className="state-box">Loading LangGraph topology...</div>;
  }

  const visibleNodes = graph.nodes.filter((n) => n.type === "node").map((n) => n.id);
  const layout = buildTwoRowLayout(visibleNodes);
  const { states, elapsedByNode, activeEdge } = deriveNodeStates(
    visibleNodes,
    events,
    scrubberIndex,
    isStreaming,
  );

  const visibleEdges = graph.edges.filter((e) => e.source in layout && e.target in layout);

  return (
    <div className="graph-wrap">
      <div className="graph-legend">
        <span className="kv-label">LangGraph Topology ({visibleNodes.length} nodes)</span>
        <div className="badges">
          {isCacheHit ? (
            <span className="badge badge-ok">CACHE_HIT FAST PATH · 0 LLM CALLS</span>
          ) : null}
          <span className="badge badge-muted">pending</span>
          <span className="badge badge-info">active</span>
          <span className="badge badge-ok">completed</span>
          <span className="badge badge-warn">awaiting_approval</span>
          <span className="badge badge-danger">blocked</span>
        </div>
      </div>

      <svg
        className="graph-svg"
        viewBox="0 0 1080 260"
        role="img"
        aria-label="Aegis LangGraph execution topology"
      >
        <defs>
          <marker
            id="arrow-muted"
            viewBox="0 0 10 10"
            refX="8"
            refY="5"
            markerWidth="6"
            markerHeight="6"
            orient="auto-start-reverse"
          >
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#3a4356" />
          </marker>
          <marker
            id="arrow-active"
            viewBox="0 0 10 10"
            refX="8"
            refY="5"
            markerWidth="6"
            markerHeight="6"
            orient="auto-start-reverse"
          >
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#58a6ff" />
          </marker>
          <marker
            id="arrow-retry"
            viewBox="0 0 10 10"
            refX="8"
            refY="5"
            markerWidth="6"
            markerHeight="6"
            orient="auto-start-reverse"
          >
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#d29922" />
          </marker>
        </defs>

        {visibleEdges.map((edge, idx) => {
          const src = layout[edge.source];
          const dst = layout[edge.target];
          const x1 = src.x + src.w / 2;
          const y1 = src.y + src.h / 2;
          const x2 = dst.x + dst.w / 2;
          const y2 = dst.y + dst.h / 2;

          const isRetryArc = edge.source === "verify" && edge.target === "diagnose";
          const isActive =
            activeEdge !== null &&
            activeEdge.source === edge.source &&
            activeEdge.target === edge.target;

          let d = `M ${x1} ${y1} L ${x2} ${y2}`;
          if (isRetryArc) {
            const midX = (x1 + x2) / 2;
            const arcY = Math.min(y1, y2) - 42;
            d = `M ${x1} ${y1} Q ${midX} ${arcY} ${x2} ${y2}`;
          } else if (Math.abs(src.y - dst.y) < 10 && Math.abs(src.x - dst.x) > 220) {
            const midX = (x1 + x2) / 2;
            const arcY = src.y < 100 ? y1 - 28 : y1 + 36;
            d = `M ${x1} ${y1} Q ${midX} ${arcY} ${x2} ${y2}`;
          }

          return (
            <g key={`${edge.source}-${edge.target}-${idx}`}>
              <path
                d={d}
                fill="none"
                className={`graph-edge${edge.conditional ? " conditional" : ""}${isRetryArc ? " retry-arc" : ""}${isActive ? " active-beam" : ""}`}
                markerEnd={
                  isActive
                    ? "url(#arrow-active)"
                    : isRetryArc
                      ? "url(#arrow-retry)"
                      : "url(#arrow-muted)"
                }
              />
              {isRetryArc ? (
                <text x={(x1 + x2) / 2} y={Math.min(y1, y2) - 24} className="graph-arc-label" textAnchor="middle">
                  retry loop
                </text>
              ) : null}
            </g>
          );
        })}

        {visibleNodes.map((id) => {
          const pos = layout[id];
          const st = states[id];
          const isSelected = selectedNode === id;
          return (
            <g
              key={id}
              className={`graph-node state-${st}${isSelected ? " selected" : ""}`}
              transform={`translate(${pos.x}, ${pos.y})`}
              role="button"
              tabIndex={0}
              aria-label={`Node ${id}, state ${st}`}
              onClick={() => onSelectNode(id)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onSelectNode(id);
                }
              }}
            >
              <rect width={pos.w} height={pos.h} rx={6} ry={6} className="graph-node-rect" />
              <text x={10} y={21} className="graph-node-title">
                {id}
              </text>
              <text x={10} y={40} className="graph-node-sub">
                {stateBadgeText(st, elapsedByNode[id])}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
