import { useEffect, useState } from "react";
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
  llmCalls?: number;
  maxLlmCalls?: number;
  startedAt?: string;
  selectedNode: string | null;
  onSelectNode: (nodeId: string) => void;
}

const PIPELINE_ORDER = [
  "intake_guard",
  "retrieve",
  "gather_context",
  "investigate",
  "diagnose",
  "verify",
  "policy",
  "approval",
  "open_pr",
  "await_ci",
  "finalize",
] as const;

const NODE_ROLES: Record<string, string> = {
  intake_guard: "Triage",
  retrieve: "Triage",
  gather_context: "Investigator",
  investigate: "Investigator",
  diagnose: "Investigator",
  verify: "Verifier",
  policy: "Policy",
  approval: "Gatekeeper",
  open_pr: "Executor",
  await_ci: "Verifier",
  finalize: "Executor",
};

const NODE_W = 112;
const NODE_H = 62;
const NODE_GAP = 14;
const PAD_X = 18;
const ROW_Y = 52;
const EARLY_BUS_Y = 140;
const CACHE_LANE_Y = 166;
const RETRY_ARC_Y = 22;

function orderNodes(rawIds: string[]): string[] {
  const set = new Set(rawIds);
  const ordered: string[] = [];
  for (const id of PIPELINE_ORDER) {
    if (set.has(id)) ordered.push(id);
  }
  for (const id of rawIds) {
    if (!ordered.includes(id)) ordered.push(id);
  }
  return ordered;
}

function deriveNodeStates(
  nodeIds: string[],
  events: RunStreamEvent[],
  scrubberIndex: number,
  isStreaming: boolean,
  isCacheHit: boolean,
): {
  states: Record<string, NodeVisualState>;
  elapsedByNode: Record<string, number | null>;
  activeEdge: { source: string; target: string } | null;
  activeNodeId: string | null;
  activeDetail: string;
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
  let lastDetail = "";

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

      if (
        kind === "block" ||
        kind === "fail" ||
        kind === "grounding_fail" ||
        kind === "patch_fail" ||
        kind === "rejected"
      ) {
        states[nId] = "blocked";
      } else {
        states[nId] = "completed";
      }
      if (typeof ev.data.detail === "string" && ev.data.detail.trim()) {
        lastDetail = ev.data.detail.trim();
      } else if (typeof ev.data.tool === "string" && ev.data.tool.trim()) {
        lastDetail = ev.data.tool.trim();
      } else {
        lastDetail = kind;
      }
      prevNode = lastNode;
      lastNode = nId;
    } else if (ev.event === "interrupt") {
      const kind = String(ev.data.kind ?? "");
      if (kind === "approval" && "approval" in states) {
        states.approval = "awaiting_approval";
        lastDetail = "Awaiting human approval";
        prevNode = lastNode;
        lastNode = "approval";
      } else if (kind === "await_ci" && "await_ci" in states) {
        states.await_ci = "awaiting_approval";
        lastDetail = "Waiting for CI checks";
        prevNode = lastNode;
        lastNode = "await_ci";
      }
    }
  }

  if (isCacheHit) {
    if ("intake_guard" in states && states.intake_guard === "pending") {
      states.intake_guard = "completed";
    }
    if ("finalize" in states && states.finalize === "pending") {
      states.finalize = "completed";
    }
    if (!lastNode) {
      lastDetail = "Cache hit · 0 LLM calls";
    }
  }

  if (
    lastNode &&
    isStreaming &&
    scrubberIndex === events.length - 1 &&
    states[lastNode] === "completed"
  ) {
    states[lastNode] = "active";
  } else if (
    lastNode &&
    scrubberIndex >= 0 &&
    scrubberIndex < events.length - 1 &&
    states[lastNode] !== "blocked"
  ) {
    states[lastNode] = "active";
  }

  const activeEdge =
    isCacheHit && !prevNode
      ? { source: "intake_guard", target: "finalize" }
      : prevNode && lastNode && prevNode !== lastNode
        ? { source: prevNode, target: lastNode }
        : null;

  return {
    states,
    elapsedByNode,
    activeEdge,
    activeNodeId: lastNode,
    activeDetail: lastDetail,
  };
}

function buildHorizontalLayout(nodeIds: string[]): {
  layout: Record<string, NodeLayout>;
  totalWidth: number;
} {
  const layout: Record<string, NodeLayout> = {};
  nodeIds.forEach((id, idx) => {
    layout[id] = {
      id,
      x: PAD_X + idx * (NODE_W + NODE_GAP),
      y: ROW_Y,
      w: NODE_W,
      h: NODE_H,
    };
  });
  const totalWidth = Math.max(
    900,
    PAD_X * 2 + nodeIds.length * NODE_W + Math.max(0, nodeIds.length - 1) * NODE_GAP,
  );
  return { layout, totalWidth };
}

function statusIcon(st: NodeVisualState): string {
  if (st === "completed") return "✓";
  if (st === "active") return "●";
  if (st === "awaiting_approval") return "⏸";
  if (st === "blocked") return "✕";
  return "○";
}

function formatDuration(ms: number | null): string {
  if (ms === null || Number.isNaN(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function formatElapsedSeconds(sec: number): string {
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}m ${s}s`;
}

export function GraphCanvas({
  graph,
  graphError,
  events,
  scrubberIndex,
  isStreaming,
  isCacheHit,
  llmCalls = 0,
  maxLlmCalls = 6,
  startedAt,
  selectedNode,
  onSelectNode,
}: GraphCanvasProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (!isStreaming) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, [isStreaming]);

  if (graphError) {
    return (
      <div className="state-box state-error">
        Failed to load graph topology: {graphError}
      </div>
    );
  }
  if (!graph) {
    return <div className="state-box">Loading LangGraph topology...</div>;
  }

  const rawVisible = graph.nodes.filter((n) => n.type === "node").map((n) => n.id);
  const visibleNodes = orderNodes(rawVisible);
  const { layout, totalWidth } = buildHorizontalLayout(visibleNodes);
  const { states, elapsedByNode, activeEdge, activeNodeId, activeDetail } =
    deriveNodeStates(visibleNodes, events, scrubberIndex, isStreaming, isCacheHit);

  // Sum recorded node durations, or live elapsed from startedAt when streaming
  const summedMs = Object.values(elapsedByNode).reduce<number>(
    (acc, v) => acc + (typeof v === "number" ? v : 0),
    0,
  );
  let elapsedDisplay = summedMs > 0 ? formatDuration(summedMs) : "—";
  if (isStreaming && startedAt) {
    const parsed = Date.parse(startedAt);
    if (!Number.isNaN(parsed)) {
      elapsedDisplay = formatElapsedSeconds(Math.max(0, (nowMs - parsed) / 1000));
    }
  }

  const visibleEdges = graph.edges.filter(
    (e) => e.source in layout && e.target in layout,
  );
  const finalizePos = layout.finalize;
  const intakePos = layout.intake_guard;

  const isEdgeActive = (srcId: string, dstId: string) =>
    activeEdge !== null && activeEdge.source === srcId && activeEdge.target === dstId;

  const activeNodePos = activeNodeId ? layout[activeNodeId] : null;
  const svgHeight = 204;

  return (
    <div className="graph-wrap">
      <div className="graph-legend">
        <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
          <span className="kv-label">Execution Graph</span>
          <span className="graph-stat num">
            Elapsed {elapsedDisplay}
          </span>
          <span className="graph-stat num">
            {isCacheHit
              ? "LLM calls 0 (cached)"
              : `LLM calls ${llmCalls}/${maxLlmCalls}`}
          </span>
        </div>

        <div className="graph-key">
          {isCacheHit ? (
            <span className="badge badge-ok">Cache hit fast path</span>
          ) : null}
          <span className="key-item"><i className="key-dot dot-pending" />Pending</span>
          <span className="key-item"><i className="key-dot dot-active" />Active</span>
          <span className="key-item"><i className="key-dot dot-ok" />Completed</span>
          <span className="key-item"><i className="key-dot dot-warn" />Approval</span>
          <span className="key-item"><i className="key-dot dot-danger" />Blocked</span>
        </div>
      </div>

      <div className="graph-scroll">
        <svg
          className="graph-svg"
          viewBox={`0 0 ${totalWidth} ${svgHeight}`}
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
              id="arrow-cache"
              viewBox="0 0 10 10"
              refX="8"
              refY="5"
              markerWidth="6"
              markerHeight="6"
              orient="auto-start-reverse"
            >
              <path d="M 0 1 L 10 5 L 0 9 z" fill="#3fb950" />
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

          {/* Main horizontal spine connectors */}
          {visibleNodes.slice(0, -1).map((id, idx) => {
            const nextId = visibleNodes[idx + 1];
            const src = layout[id];
            const dst = layout[nextId];
            const x1 = src.x + src.w;
            const y1 = src.y + src.h / 2;
            const x2 = dst.x;
            const y2 = dst.y + dst.h / 2;
            const active = isEdgeActive(id, nextId);
            return (
              <g key={`main-${id}-${nextId}`}>
                <path
                  d={`M ${x1} ${y1} L ${x2} ${y2}`}
                  fill="none"
                  className={`graph-edge${active ? " active-beam" : ""}`}
                  markerEnd={active ? "url(#arrow-active)" : "url(#arrow-muted)"}
                />
                {active ? (
                  <circle r="3.5" fill="#58a6ff">
                    <animateMotion
                      dur="0.8s"
                      repeatCount="indefinite"
                      path={`M ${x1} ${y1} L ${x2} ${y2}`}
                    />
                  </circle>
                ) : null}
              </g>
            );
          })}

          {/* Single retry arc above verify -> diagnose */}
          {layout.verify && layout.diagnose ? (() => {
            const v = layout.verify;
            const dPos = layout.diagnose;
            const x1 = v.x + v.w / 2;
            const y1 = v.y;
            const x2 = dPos.x + dPos.w / 2;
            const y2 = dPos.y;
            const active = isEdgeActive("verify", "diagnose");
            const pathD = `M ${x1} ${y1} L ${x1} ${RETRY_ARC_Y} L ${x2} ${RETRY_ARC_Y} L ${x2} ${y2}`;
            return (
              <g>
                <path
                  d={pathD}
                  fill="none"
                  className={`graph-edge retry-arc${active ? " active-beam" : ""}`}
                  markerEnd={active ? "url(#arrow-active)" : "url(#arrow-retry)"}
                />
                <text
                  x={(x1 + x2) / 2}
                  y={RETRY_ARC_Y - 6}
                  className="graph-arc-label"
                  textAnchor="middle"
                >
                  retry (verify → diagnose)
                </text>
              </g>
            );
          })() : null}

          {/* Early-exit orthogonal bus line to finalize */}
          {finalizePos ? (() => {
            const busTargetX = finalizePos.x + finalizePos.w / 2 - 14;
            const earlySources = visibleEdges
              .filter(
                (e) =>
                  e.target === "finalize" &&
                  e.source !== "await_ci" &&
                  e.source !== "intake_guard" &&
                  e.source in layout,
              )
              .map((e) => e.source);
            const uniqueSources = Array.from(new Set(earlySources));
            if (uniqueSources.length === 0) return null;

            const minX = Math.min(
              ...uniqueSources.map((s) => layout[s].x + layout[s].w / 2),
            );
            const anyEarlyActive = uniqueSources.some((s) =>
              isEdgeActive(s, "finalize"),
            );

            return (
              <g>
                {uniqueSources.map((s) => {
                  const pos = layout[s];
                  const sx = pos.x + pos.w / 2;
                  const sy = pos.y + pos.h;
                  const active = isEdgeActive(s, "finalize");
                  return (
                    <path
                      key={`early-drop-${s}`}
                      d={`M ${sx} ${sy} L ${sx} ${EARLY_BUS_Y}`}
                      fill="none"
                      className={`graph-edge conditional${active ? " active-beam" : ""}`}
                    />
                  );
                })}
                <path
                  d={`M ${minX} ${EARLY_BUS_Y} L ${busTargetX} ${EARLY_BUS_Y} L ${busTargetX} ${finalizePos.y + finalizePos.h}`}
                  fill="none"
                  className={`graph-edge conditional${anyEarlyActive ? " active-beam" : ""}`}
                  markerEnd={
                    anyEarlyActive ? "url(#arrow-active)" : "url(#arrow-muted)"
                  }
                />
                <text
                  x={(minX + busTargetX) / 2}
                  y={EARLY_BUS_Y - 5}
                  className="graph-bus-label"
                  textAnchor="middle"
                >
                  early exit bus
                </text>
              </g>
            );
          })() : null}

          {/* CACHE_HIT fast-path lower lane: intake_guard -> finalize */}
          {intakePos && finalizePos ? (() => {
            const x1 = intakePos.x + intakePos.w / 2;
            const y1 = intakePos.y + intakePos.h;
            const x2 = finalizePos.x + finalizePos.w / 2 + 14;
            const y2 = finalizePos.y + finalizePos.h;
            const pathD = `M ${x1} ${y1} L ${x1} ${CACHE_LANE_Y} L ${x2} ${CACHE_LANE_Y} L ${x2} ${y2}`;
            return (
              <g>
                <path
                  d={pathD}
                  fill="none"
                  className={`graph-edge${isCacheHit ? " cache-fast-path" : " conditional"}`}
                  markerEnd={isCacheHit ? "url(#arrow-cache)" : "url(#arrow-muted)"}
                />
                <text
                  x={(x1 + x2) / 2}
                  y={CACHE_LANE_Y + 14}
                  className={`graph-bus-label${isCacheHit ? " cache-active-label" : ""}`}
                  textAnchor="middle"
                >
                  {isCacheHit
                    ? "CACHE_HIT fast path · 0 LLM calls"
                    : "cache_hit fast path"}
                </text>
              </g>
            );
          })() : null}

          {/* Node cards */}
          {visibleNodes.map((id) => {
            const pos = layout[id];
            const st = states[id];
            const isSelected = selectedNode === id;
            const role = NODE_ROLES[id] ?? "Node";
            const dur = formatDuration(elapsedByNode[id]);
            return (
              <g
                key={id}
                className={`graph-node state-${st}${isSelected ? " selected" : ""}`}
                transform={`translate(${pos.x}, ${pos.y})`}
                role="button"
                tabIndex={0}
                aria-label={`Node ${id} (${role}), state ${st}`}
                onClick={() => onSelectNode(id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelectNode(id);
                  }
                }}
              >
                <rect
                  width={pos.w}
                  height={pos.h}
                  rx={6}
                  ry={6}
                  className="graph-node-rect"
                />
                <text x={8} y={15} className="graph-node-role">
                  {role}
                </text>
                <text x={pos.w - 8} y={15} textAnchor="end" className={`graph-node-icon state-${st}`}>
                  {statusIcon(st)}
                </text>
                <text x={8} y={34} className="graph-node-title">
                  {id}
                </text>
                <text x={8} y={51} className="graph-node-sub num">
                  {dur}
                </text>
              </g>
            );
          })}

          {/* Live status line under active node */}
          {activeNodePos && activeDetail ? (
            <text
              x={activeNodePos.x + activeNodePos.w / 2}
              y={activeNodePos.y + activeNodePos.h + 15}
              textAnchor="middle"
              className="graph-active-status mono"
            >
              {activeDetail.length > 42
                ? `${activeDetail.slice(0, 39)}...`
                : activeDetail}
            </text>
          ) : null}
        </svg>
      </div>
    </div>
  );
}
