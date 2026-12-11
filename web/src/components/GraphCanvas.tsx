import { useMemo } from "react";
import type { GraphResponse, RunStreamEvent } from "../api";

export type NodeVisualState = "pending" | "active" | "done" | "wait" | "bad";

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

/**
 * Reference geometry: 11 nodes in 5 stage groups, one horizontal spine,
 * a retry arc (verify -> diagnose) and a cache fast-path lane.
 */
const NODE_W = 92;
const NODE_GAP = 22;
const X0 = 14;
const ROW_Y = 92;
const NODE_H = 66;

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

const NODE_META: Record<string, { name: string; sub: string }> = {
  intake_guard: { name: "Intake", sub: "injection scan" },
  retrieve: { name: "Retrieve", sub: "runbook match" },
  gather_context: { name: "Context", sub: "prefetch files" },
  investigate: { name: "Investigate", sub: "read-only tools" },
  diagnose: { name: "Diagnose", sub: "root cause" },
  verify: { name: "Verify", sub: "grounding" },
  policy: { name: "Policy", sub: "risk score" },
  approval: { name: "Approval", sub: "human click" },
  open_pr: { name: "Open PR", sub: "branch + PR" },
  await_ci: { name: "Await CI", sub: "same SHA" },
  finalize: { name: "Finalize", sub: "audit log" },
};

const STAGE_GROUPS: ReadonlyArray<{ label: string; ids: readonly string[] }> = [
  { label: "Triage", ids: ["intake_guard", "retrieve"] },
  { label: "Investigator", ids: ["gather_context", "investigate", "diagnose"] },
  { label: "Verifier", ids: ["verify", "policy"] },
  { label: "Gate", ids: ["approval"] },
  { label: "Executor", ids: ["open_pr", "await_ci", "finalize"] },
];

const FAIL_KINDS = new Set([
  "block",
  "fail",
  "failed",
  "grounding_fail",
  "patch_fail",
  "rejected",
]);

function orderNodes(rawIds: string[]): string[] {
  const present = new Set(rawIds);
  const ordered: string[] = [];
  for (const id of PIPELINE_ORDER) {
    if (present.has(id)) ordered.push(id);
  }
  for (const id of rawIds) {
    if (!ordered.includes(id)) ordered.push(id);
  }
  return ordered;
}

function nodeCenterX(index: number): number {
  return X0 + index * (NODE_W + NODE_GAP) + NODE_W / 2;
}

function formatDuration(ms: number | null): string {
  if (ms === null || Number.isNaN(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

interface DerivedNode {
  state: NodeVisualState;
  durationMs: number | null;
}

interface DerivedGraph {
  nodes: Record<string, DerivedNode>;
  lastNode: string | null;
  transition: { from: string; to: string } | null;
  tickerNode: string | null;
  tickerDetail: string;
}

/**
 * Fold streamed node events into per-node visual state and durations.
 * Durations come from event `elapsed_ms` when the backend stamped it,
 * otherwise from the gap between consecutive event timestamps.
 */
function deriveGraph(
  nodeIds: string[],
  events: RunStreamEvent[],
  scrubberIndex: number,
  isStreaming: boolean,
  isCacheHit: boolean,
): DerivedGraph {
  const nodes: Record<string, DerivedNode> = {};
  for (const id of nodeIds) nodes[id] = { state: "pending", durationMs: null };

  const slice = events.slice(0, Math.max(0, scrubberIndex + 1));
  let prevNode: string | null = null;
  let lastNode: string | null = null;
  let tickerNode: string | null = null;
  let tickerDetail = "";
  let prevTs: number | null = null;

  for (const ev of slice) {
    const tsRaw = typeof ev.data.ts === "string" ? Date.parse(ev.data.ts) : NaN;
    const ts = Number.isNaN(tsRaw) ? null : tsRaw;

    if (ev.event === "node") {
      const nodeId = String(ev.data.node ?? "");
      if (!nodeId || !(nodeId in nodes)) continue;
      const kind = String(ev.data.kind ?? "").toLowerCase();

      const elapsed = typeof ev.data.elapsed_ms === "number" ? ev.data.elapsed_ms : null;
      const delta = prevTs !== null && ts !== null ? Math.max(0, ts - prevTs) : null;
      const measured = elapsed ?? delta;
      if (measured !== null) {
        const prior = nodes[nodeId].durationMs ?? 0;
        nodes[nodeId].durationMs = prior + measured;
      }

      nodes[nodeId].state = FAIL_KINDS.has(kind) ? "bad" : "done";
      prevNode = lastNode;
      lastNode = nodeId;
      tickerNode = nodeId;
      const detail = String(ev.data.detail ?? "").trim();
      tickerDetail = detail || kind;
    } else if (ev.event === "interrupt") {
      const kind = String(ev.data.kind ?? "");
      const target = kind === "approval" ? "approval" : kind === "await_ci" ? "await_ci" : null;
      if (target && target in nodes) {
        nodes[target].state = "wait";
        prevNode = lastNode;
        lastNode = target;
        tickerNode = target;
        tickerDetail =
          kind === "approval" ? "paused — nothing is written until a human decides" : "waiting for the repo's CI";
      }
    }

    if (ts !== null) prevTs = ts;
  }

  if (isCacheHit) {
    if (nodes.intake_guard?.state === "pending") nodes.intake_guard.state = "done";
    if (nodes.finalize?.state === "pending") nodes.finalize.state = "done";
    if (!tickerNode) {
      tickerNode = "finalize";
      tickerDetail = "same failure seen before — revalidated from cache, 0 LLM calls";
    }
  }

  const atTail = scrubberIndex >= events.length - 1;
  if (lastNode) {
    const live = isStreaming && atTail;
    const replaying = !atTail;
    if ((live || replaying) && nodes[lastNode].state === "done") {
      nodes[lastNode].state = "active";
    }
  }

  return {
    nodes,
    lastNode,
    transition: prevNode && lastNode && prevNode !== lastNode ? { from: prevNode, to: lastNode } : null,
    tickerNode,
    tickerDetail,
  };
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
  const nodeIds = useMemo(
    () => (graph ? orderNodes(graph.nodes.filter((n) => n.type === "node").map((n) => n.id)) : []),
    [graph],
  );
  const derived = useMemo(
    () => deriveGraph(nodeIds, events, scrubberIndex, isStreaming, isCacheHit),
    [nodeIds, events, scrubberIndex, isStreaming, isCacheHit],
  );

  if (graphError) {
    return (
      <div className="state-box state-error">Failed to load graph topology: {graphError}</div>
    );
  }
  if (!graph || nodeIds.length === 0) {
    return <div className="state-box">Loading LangGraph topology...</div>;
  }

  const indexOf = new Map(nodeIds.map((id, idx) => [id, idx]));
  const viewW = X0 * 2 + nodeIds.length * NODE_W + Math.max(0, nodeIds.length - 1) * NODE_GAP;
  const cacheLaneY = ROW_Y + NODE_H + 36;
  const retryArcY = ROW_Y - 40;

  const stageSpans = STAGE_GROUPS.map((group) => {
    const idxs = group.ids.map((id) => indexOf.get(id)).filter((n): n is number => n !== undefined);
    if (idxs.length === 0) return null;
    const from = Math.min(...idxs);
    const to = Math.max(...idxs);
    return {
      label: group.label,
      x1: X0 + from * (NODE_W + NODE_GAP),
      x2: X0 + to * (NODE_W + NODE_GAP) + NODE_W,
    };
  }).filter((g): g is { label: string; x1: number; x2: number } => g !== null);

  const verifyIdx = indexOf.get("verify");
  const diagnoseIdx = indexOf.get("diagnose");
  const firstIdx = 0;
  const lastIdx = nodeIds.length - 1;

  const tickerLabel = derived.tickerNode
    ? NODE_META[derived.tickerNode]?.name ?? derived.tickerNode
    : isCacheHit
      ? "cache"
      : "idle";

  return (
    <>
      <div className="graph-scroll">
        <svg
          className="graph"
          viewBox={`0 0 ${viewW} 232`}
          role="img"
          aria-label="Aegis execution graph: triage, investigation, verification, human gate and executor"
        >
          <defs>
            <marker
              id="arrow-muted"
              viewBox="0 0 8 8"
              refX="7"
              refY="4"
              markerWidth="7"
              markerHeight="7"
              orient="auto"
            >
              <path d="M0 0L8 4L0 8z" fill="#3a4a60" />
            </marker>
            <marker
              id="arrow-on"
              viewBox="0 0 8 8"
              refX="7"
              refY="4"
              markerWidth="7"
              markerHeight="7"
              orient="auto"
            >
              <path d="M0 0L8 4L0 8z" fill="#7aa2ff" />
            </marker>
            <marker
              id="arrow-done"
              viewBox="0 0 8 8"
              refX="7"
              refY="4"
              markerWidth="7"
              markerHeight="7"
              orient="auto"
            >
              <path d="M0 0L8 4L0 8z" fill="#3ecf8e" />
            </marker>
          </defs>

          {stageSpans.map((group) => (
            <g key={group.label}>
              <text className="gl" x={group.x1} y="22">
                {group.label}
              </text>
              <line className="glline" x1={group.x1} x2={group.x2} y1="30" y2="30" />
            </g>
          ))}

          {nodeIds.slice(0, -1).map((id, idx) => {
            const nextId = nodeIds[idx + 1];
            const x1 = X0 + idx * (NODE_W + NODE_GAP) + NODE_W + 1;
            const x2 = x1 + NODE_GAP - 3;
            const y = ROW_Y + NODE_H / 2;
            const fromState = derived.nodes[id].state;
            const toState = derived.nodes[nextId].state;
            const on =
              derived.transition !== null &&
              derived.transition.from === id &&
              derived.transition.to === nextId;
            const done =
              !on && fromState === "done" && (toState === "done" || toState === "active");
            const cls = on ? "edge on" : done ? "edge done" : "edge";
            const marker = on ? "url(#arrow-on)" : done ? "url(#arrow-done)" : "url(#arrow-muted)";
            return (
              <line
                key={`edge-${id}-${nextId}`}
                className={cls}
                x1={x1}
                x2={x2}
                y1={y}
                y2={y}
                markerEnd={marker}
              />
            );
          })}

          {verifyIdx !== undefined && diagnoseIdx !== undefined ? (
            <g>
              <path
                className="side"
                stroke="#f5a524"
                opacity=".45"
                d={`M${nodeCenterX(verifyIdx)} ${ROW_Y - 2} C ${nodeCenterX(verifyIdx)} ${
                  ROW_Y - 40
                }, ${nodeCenterX(diagnoseIdx)} ${ROW_Y - 40}, ${nodeCenterX(diagnoseIdx)} ${ROW_Y - 2}`}
              />
              <text
                className="sidelb"
                fill="#f5a524"
                opacity=".7"
                x={(nodeCenterX(verifyIdx) + nodeCenterX(diagnoseIdx)) / 2}
                y={retryArcY}
                textAnchor="middle"
              >
                retry · max 2
              </text>
            </g>
          ) : null}

          {firstIdx !== lastIdx ? (
            <g>
              <path
                className={`side${isCacheHit ? " cache-on" : ""}`}
                stroke="#8896a9"
                opacity={isCacheHit ? 1 : 0.5}
                d={`M${nodeCenterX(firstIdx)} ${ROW_Y + NODE_H + 2} V${cacheLaneY - 10} Q${
                  nodeCenterX(firstIdx)
                } ${cacheLaneY} ${nodeCenterX(firstIdx) + 10} ${cacheLaneY} H${
                  nodeCenterX(lastIdx) - 10
                } Q${nodeCenterX(lastIdx)} ${cacheLaneY} ${nodeCenterX(lastIdx)} ${
                  cacheLaneY - 10
                } V${ROW_Y + NODE_H + 2}`}
              />
              <text
                className="sidelb"
                fill="#8896a9"
                opacity={isCacheHit ? 1 : 0.8}
                x={(nodeCenterX(firstIdx) + nodeCenterX(lastIdx)) / 2}
                y={cacheLaneY + 17}
                textAnchor="middle"
              >
                {isCacheHit
                  ? "cache hit — revalidated in place · 0 LLM calls"
                  : "same failure seen before → cache hit → 0 LLM calls"}
              </text>
            </g>
          ) : null}

          {nodeIds.map((id, idx) => {
            const x = X0 + idx * (NODE_W + NODE_GAP);
            const meta = NODE_META[id] ?? { name: id, sub: "" };
            const node = derived.nodes[id];
            const cls = `node ${node.state}${selectedNode === id ? " selected" : ""}`;
            return (
              <g
                key={id}
                className={cls}
                role="button"
                tabIndex={0}
                aria-label={`${meta.name} (${id}) — ${node.state}`}
                onClick={() => onSelectNode(id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelectNode(id);
                  }
                }}
              >
                <rect className="ring" x={x} y={ROW_Y} width={NODE_W} height={NODE_H} rx="11" />
                <rect className="box" x={x} y={ROW_Y} width={NODE_W} height={NODE_H} rx="11" />
                <text className="nm" x={x + 12} y={ROW_Y + 26}>
                  {meta.name}
                </text>
                <text className="sb" x={x + 12} y={ROW_Y + 42}>
                  {meta.sub}
                </text>
                <text className="du" x={x + 12} y={ROW_Y + 58}>
                  {formatDuration(node.durationMs)}
                </text>
                <g className="ic ok" transform={`translate(${x + NODE_W - 23},${ROW_Y + NODE_H - 21})`}>
                  <circle cx="7" cy="7" r="7" fill="rgba(62,207,142,.18)" />
                  <path
                    d="M3.8 7.2l2.2 2.2 4.2-4.4"
                    stroke="#3ecf8e"
                    strokeWidth="1.6"
                    fill="none"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </g>
                <g className="ic pause" transform={`translate(${x + NODE_W - 23},${ROW_Y + NODE_H - 21})`}>
                  <circle cx="7" cy="7" r="7" fill="rgba(245,165,36,.2)" />
                  <path
                    d="M5.2 4.6v4.8M8.8 4.6v4.8"
                    stroke="#f5a524"
                    strokeWidth="1.7"
                    strokeLinecap="round"
                  />
                </g>
                <g className="ic err" transform={`translate(${x + NODE_W - 23},${ROW_Y + NODE_H - 21})`}>
                  <circle cx="7" cy="7" r="7" fill="rgba(240,97,109,.2)" />
                  <path
                    d="M4.6 4.6l4.8 4.8M9.4 4.6l-4.8 4.8"
                    stroke="#f0616d"
                    strokeWidth="1.7"
                    strokeLinecap="round"
                  />
                </g>
              </g>
            );
          })}
        </svg>
      </div>

      <div className="ticker">
        <b>{tickerLabel}</b>
        <span>
          {derived.tickerDetail ||
            (isStreaming ? "waiting for the next node event" : "no events recorded for this run")}
        </span>
        {isStreaming ? <span className="caret" aria-hidden="true" /> : null}
      </div>
    </>
  );
}

export function nodeDisplayName(nodeId: string): string {
  return NODE_META[nodeId]?.name ?? nodeId;
}
