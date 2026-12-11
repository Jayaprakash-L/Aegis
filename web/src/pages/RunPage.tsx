import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getGraph,
  getRunDetail,
  getRuns,
  streamFeedEvents,
  streamRunEvents,
  type GraphResponse,
  type RunDetail,
  type RunStreamEvent,
  type RunSummary,
} from "../api";
import { GraphCanvas } from "../components/GraphCanvas";
import { RunInspector, type InspectorTab } from "../components/RunInspector";

interface RunPageProps {
  writeEnabled: boolean;
}

type CenterTab = InspectorTab | "timeline";

function statusDotClass(status: string): string {
  const s = status.toUpperCase();
  if (s === "VERIFIED" || s === "PR_OPENED" || s === "CACHE_HIT") return "dot-ok";
  if (s === "AWAITING_APPROVAL" || s === "AWAITING_CI" || s === "RUNNING") return "dot-warn";
  if (s === "BLOCKED" || s === "FAILED" || s === "LLM_UNAVAILABLE") return "dot-danger";
  return "dot-pending";
}

function statusBadgeClass(status: string): string {
  const s = status.toUpperCase();
  if (s === "VERIFIED" || s === "PR_OPENED" || s === "CACHE_HIT") return "badge-ok";
  if (s === "AWAITING_APPROVAL" || s === "AWAITING_CI" || s === "RUNNING") return "badge-warn";
  if (s === "BLOCKED" || s === "FAILED" || s === "LLM_UNAVAILABLE") return "badge-danger";
  return "badge-muted";
}

function formatStatusLabel(status: string): string {
  if (!status) return "Unknown";
  return status
    .toLowerCase()
    .split("_")
    .map((w, idx) => (idx === 0 ? w.charAt(0).toUpperCase() + w.slice(1) : w))
    .join(" ");
}

function formatRelativeTime(iso: string): string {
  if (!iso) return "—";
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return iso;
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 10) return "just now";
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.floor(diffHr / 24);
  return `${diffDay}d ago`;
}

export function RunPage({ writeEnabled }: RunPageProps) {
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [runsLoading, setRunsLoading] = useState(true);
  const [runsError, setRunsError] = useState<string | null>(null);

  const [graph, setGraph] = useState<GraphResponse | null>(null);
  const [graphError, setGraphError] = useState<string | null>(null);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [runDetail, setRunDetail] = useState<RunDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);

  const [events, setEvents] = useState<RunStreamEvent[]>([]);
  const [streamLoading, setStreamLoading] = useState(false);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});

  const [centerTab, setCenterTab] = useState<CenterTab>("evidence");
  const [scrubberIndex, setScrubberIndex] = useState(0);
  const [followLive, setFollowLive] = useState(true);
  const [isPlaying, setIsPlaying] = useState(false);
  const [selectedNode, setSelectedNode] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  const eventRefs = useRef<Record<number, HTMLDivElement | null>>({});

  useEffect(() => {
    let active = true;
    getGraph()
      .then((res) => {
        if (active) {
          setGraph(res);
          setGraphError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) setGraphError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      active = false;
    };
  }, []);

  const loadRuns = useCallback(() => {
    setRunsLoading(true);
    getRuns()
      .then((res) => {
        setRuns(res.runs);
        setRunsError(null);
        if (res.runs.length > 0) {
          setSelectedId((prev) => prev ?? res.runs[0].id);
        }
      })
      .catch((err: unknown) => {
        setRunsError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        setRunsLoading(false);
      });
  }, []);

  useEffect(() => {
    loadRuns();
  }, [loadRuns, refreshTick]);

  // Live incident feed via GET /feed SSE — auto-selects new incidents
  useEffect(() => {
    const ctrl = new AbortController();
    streamFeedEvents(
      (ev) => {
        if (ev.event === "run_created") {
          const tid = String(ev.data.thread_id ?? ev.data.id ?? "");
          if (!tid) return;
          const newRun: RunSummary = {
            id: tid,
            failure_id: typeof ev.data.failure_id === "string" ? ev.data.failure_id : undefined,
            status: String(ev.data.status ?? "RUNNING"),
            repo: String(ev.data.repo ?? ""),
            branch: String(ev.data.branch ?? ""),
            created: String(ev.data.created_at ?? new Date().toISOString()),
            confidence: typeof ev.data.confidence === "number" ? ev.data.confidence : null,
            awaiting_approval: String(ev.data.status ?? "") === "AWAITING_APPROVAL",
          };
          setRuns((prev) => [newRun, ...prev.filter((r) => r.id !== tid)]);
          setSelectedId(tid);
        } else if (ev.event === "done") {
          const tid = String(ev.data.thread_id ?? "");
          const st = String(ev.data.status ?? "");
          if (tid && st) {
            setRuns((prev) =>
              prev.map((r) =>
                r.id === tid
                  ? { ...r, status: st, awaiting_approval: st === "AWAITING_APPROVAL" }
                  : r,
              ),
            );
          }
        }
      },
      ctrl.signal,
    ).catch(() => {
      // Ignore abort / offline feed errors; initial getRuns() already populated list
    });
    return () => {
      ctrl.abort();
    };
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    let active = true;
    setRunDetail(null);
    setDetailError(null);
    getRunDetail(selectedId)
      .then((res) => {
        if (active) setRunDetail(res);
      })
      .catch((err: unknown) => {
        if (active) setDetailError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      active = false;
    };
  }, [selectedId, refreshTick]);

  useEffect(() => {
    if (!selectedId) return;
    const ctrl = new AbortController();
    setEvents([]);
    setExpanded({});
    setStreamError(null);
    setStreamLoading(true);
    setScrubberIndex(0);
    setFollowLive(true);
    setIsPlaying(false);
    setSelectedNode(null);

    streamRunEvents(
      selectedId,
      (ev) => {
        setEvents((prev) => [...prev, ev]);
      },
      ctrl.signal,
    )
      .catch((err: unknown) => {
        if (!ctrl.signal.aborted) {
          setStreamError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setStreamLoading(false);
      });

    return () => {
      ctrl.abort();
    };
  }, [selectedId, refreshTick]);

  useEffect(() => {
    if (followLive && events.length > 0) {
      setScrubberIndex(events.length - 1);
    }
  }, [events.length, followLive]);

  useEffect(() => {
    if (!isPlaying || events.length === 0) return;
    const timer = window.setInterval(() => {
      setScrubberIndex((prev) => {
        if (prev >= events.length - 1) {
          setIsPlaying(false);
          return prev;
        }
        return prev + 1;
      });
    }, 650);
    return () => {
      window.clearInterval(timer);
    };
  }, [isPlaying, events.length]);

  const handleSelectNode = (nodeId: string) => {
    setSelectedNode(nodeId);
    const idx = events.findIndex((ev) => ev.event === "node" && ev.data.node === nodeId);
    if (idx >= 0) {
      setFollowLive(false);
      setIsPlaying(false);
      setScrubberIndex(idx);
      eventRefs.current[idx]?.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  };

  const selectedRun = runs.find((r) => r.id === selectedId) ?? null;
  const isCacheHit =
    selectedRun?.status === "CACHE_HIT" || runDetail?.status === "CACHE_HIT";
  const maxStep = Math.max(0, events.length - 1);

  const selectedNodeEvents = useMemo(() => {
    if (!selectedNode) return [];
    const slice = events.slice(0, Math.max(0, scrubberIndex + 1));
    return slice.filter(
      (ev) =>
        (ev.event === "node" && ev.data.node === selectedNode) ||
        (ev.event === "interrupt" && ev.data.kind === selectedNode),
    );
  }, [events, scrubberIndex, selectedNode]);

  const latestNodeEvent =
    selectedNodeEvents.length > 0
      ? selectedNodeEvents[selectedNodeEvents.length - 1]
      : null;

  return (
    <div className="run-layout-3">
      {/* Zone 1: Left ~280px Live Incident Feed */}
      <aside className="card feed-sidebar" aria-label="Live incident feed">
        <div className="card-header">
          <h2 className="card-title">Incidents</h2>
          <span className="badge badge-muted num">{runs.length}</span>
        </div>
        {runsLoading ? (
          <div className="state-box">Loading incidents...</div>
        ) : runsError ? (
          <div className="state-box state-error">{runsError}</div>
        ) : runs.length === 0 ? (
          <div className="state-box">No incidents recorded yet.</div>
        ) : (
          <div className="run-list">
            {runs.map((run) => (
              <button
                key={run.id}
                type="button"
                className={`run-item${selectedId === run.id ? " selected" : ""}`}
                onClick={() => setSelectedId(run.id)}
              >
                <div className="run-item-top">
                  <span className="run-id-wrap">
                    <span className={`status-dot ${statusDotClass(run.status)}`} aria-hidden="true" />
                    <span className="mono">{run.id.slice(0, 12)}</span>
                  </span>
                  <span className="num rel-time" title={run.created}>
                    {formatRelativeTime(run.created)}
                  </span>
                </div>
                <div className="run-item-meta">
                  <span className="repo-name">{run.repo || "—"}</span>
                  <span className={`badge ${statusBadgeClass(run.status)}`}>
                    {formatStatusLabel(run.status)}
                  </span>
                </div>
                <div className="run-item-meta">
                  <span className="mono">{run.branch || "—"}</span>
                  <span className="num">
                    {run.confidence !== null ? run.confidence.toFixed(2) : "—"}
                  </span>
                </div>
              </button>
            ))}
          </div>
        )}
      </aside>

      {/* Zone 2: Center Graph Hero + Tabs */}
      <div className="center-stage">
        <section className="card" aria-label="Graph canvas and time-travel scrubber">
          <GraphCanvas
            graph={graph}
            graphError={graphError}
            events={events}
            scrubberIndex={scrubberIndex}
            isStreaming={streamLoading}
            isCacheHit={isCacheHit}
            llmCalls={runDetail?.llm_calls ?? 0}
            startedAt={runDetail?.created_at ?? selectedRun?.created}
            selectedNode={selectedNode}
            onSelectNode={handleSelectNode}
          />

          <div className="scrubber-bar" role="region" aria-label="Time-travel scrubber">
            <div className="scrubber-controls">
              <button
                type="button"
                className="btn-link"
                disabled={events.length === 0 || scrubberIndex <= 0}
                onClick={() => {
                  setFollowLive(false);
                  setIsPlaying(false);
                  setScrubberIndex((i) => Math.max(0, i - 1));
                }}
              >
                Prev
              </button>
              <button
                type="button"
                className="btn-link"
                disabled={events.length <= 1}
                onClick={() => {
                  setFollowLive(false);
                  if (!isPlaying && scrubberIndex >= maxStep) {
                    setScrubberIndex(0);
                  }
                  setIsPlaying((p) => !p);
                }}
              >
                {isPlaying ? "Pause" : "Play"}
              </button>
              <button
                type="button"
                className="btn-link"
                disabled={events.length === 0 || scrubberIndex >= maxStep}
                onClick={() => {
                  setFollowLive(false);
                  setIsPlaying(false);
                  setScrubberIndex((i) => Math.min(maxStep, i + 1));
                }}
              >
                Next
              </button>
              <button
                type="button"
                className={`btn-link${followLive ? " active-live" : ""}`}
                disabled={events.length === 0}
                onClick={() => {
                  setIsPlaying(false);
                  setFollowLive(true);
                  setScrubberIndex(maxStep);
                }}
              >
                Live
              </button>
            </div>

            <input
              type="range"
              className="scrubber-range"
              aria-label="Event step scrubber"
              min={0}
              max={maxStep}
              value={Math.min(scrubberIndex, maxStep)}
              disabled={events.length === 0}
              onChange={(e) => {
                setFollowLive(false);
                setIsPlaying(false);
                setScrubberIndex(Number(e.target.value));
              }}
            />

            <span className="num" style={{ fontSize: "12px", color: "var(--text-secondary)" }}>
              Step {events.length > 0 ? scrubberIndex + 1 : 0} / {events.length}
            </span>
          </div>
        </section>

        {/* Center Tabs: Evidence, Patch, Policy, Timeline */}
        <div className="center-tabs" role="tablist" aria-label="Run inspection views">
          {(
            [
              { id: "evidence", label: "Evidence" },
              { id: "patch", label: "Patch" },
              { id: "policy", label: "Policy" },
              { id: "timeline", label: "Timeline" },
            ] as const
          ).map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={centerTab === tab.id}
              className={`center-tab${centerTab === tab.id ? " active" : ""}`}
              onClick={() => setCenterTab(tab.id)}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {centerTab !== "timeline" ? (
          selectedId ? (
            <RunInspector
              runDetail={runDetail}
              detailError={detailError}
              events={events}
              scrubberIndex={scrubberIndex}
              writeEnabled={writeEnabled}
              activeTab={centerTab}
              onResumed={() => setRefreshTick((t) => t + 1)}
            />
          ) : (
            <div className="state-box">Select an incident to inspect its details.</div>
          )
        ) : (
          <section className="card" aria-label="Run timeline">
            <div className="card-header">
              <h2 className="card-title">
                Timeline {selectedId ? <span className="mono">({selectedId.slice(0, 12)})</span> : null}
              </h2>
              {streamLoading ? <span className="badge badge-info">Streaming</span> : null}
            </div>
            {!selectedId ? (
              <div className="state-box">Select a run to inspect its node events.</div>
            ) : streamError ? (
              <div className="state-box state-error">{streamError}</div>
            ) : events.length === 0 && !streamLoading ? (
              <div className="state-box">No events recorded for this run.</div>
            ) : (
              <div className="timeline">
                {events.map((ev, idx) => {
                  const nodeName =
                    ev.event === "node" ? String(ev.data.node ?? "node") : ev.event;
                  const kind = typeof ev.data.kind === "string" ? ev.data.kind : ev.event;
                  const detail =
                    typeof ev.data.detail === "string"
                      ? ev.data.detail
                      : typeof ev.data.status === "string"
                        ? `status=${ev.data.status}`
                        : "";
                  const isOpen = Boolean(expanded[idx]);
                  const isCurrent = idx === scrubberIndex;
                  const isFuture = idx > scrubberIndex;

                  return (
                    <div
                      key={idx}
                      ref={(el) => {
                        eventRefs.current[idx] = el;
                      }}
                      className={`timeline-node${isCurrent ? " current" : ""}${isFuture ? " future" : ""}`}
                    >
                      <div className="timeline-head">
                        <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                          <span className="num" style={{ color: "var(--text-muted)" }}>
                            #{idx + 1}
                          </span>
                          <span className="mono">{nodeName}</span>
                          <span className="badge badge-muted">{kind}</span>
                        </div>
                        <button
                          type="button"
                          className="btn-link"
                          aria-expanded={isOpen}
                          onClick={() => setExpanded((prev) => ({ ...prev, [idx]: !prev[idx] }))}
                        >
                          {isOpen ? "Hide payload" : "Payload"}
                        </button>
                      </div>
                      {detail ? <div className="timeline-detail">{detail}</div> : null}
                      {isOpen ? (
                        <pre className="payload-pre">{JSON.stringify(ev.data, null, 2)}</pre>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        )}
      </div>

      {/* Zone 3: Right Inspector Drawer for Selected Node */}
      <aside className="card node-drawer" aria-label="Node inspector drawer">
        <div className="card-header">
          <h2 className="card-title">Node Inspector</h2>
          {selectedNode ? (
            <button
              type="button"
              className="btn-link"
              onClick={() => setSelectedNode(null)}
            >
              Clear
            </button>
          ) : null}
        </div>

        {!selectedNode ? (
          <div className="state-box">
            Click any node in the graph to inspect its inputs, outputs, and event payload.
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
            <div className="inset">
              <div className="kv-label">Selected Node</div>
              <div className="kv-value mono">{selectedNode}</div>
            </div>

            {selectedNodeEvents.length === 0 ? (
              <div className="state-box">
                No events recorded for <span className="mono">{selectedNode}</span> up to this step.
              </div>
            ) : (
              <>
                {latestNodeEvent ? (
                  <div className="inset">
                    <div className="kv-label">Latest Output</div>
                    <div className="kv-value">
                      {typeof latestNodeEvent.data.detail === "string" && latestNodeEvent.data.detail
                        ? latestNodeEvent.data.detail
                        : String(latestNodeEvent.data.kind ?? latestNodeEvent.event)}
                    </div>
                  </div>
                ) : null}

                {selectedNodeEvents.map((ev, i) => (
                  <div key={i} className="inset">
                    <div className="card-header" style={{ marginBottom: "6px" }}>
                      <span className="badge badge-info">
                        {String(ev.data.kind ?? ev.event)}
                      </span>
                      {typeof ev.data.elapsed_ms === "number" ? (
                        <span className="num" style={{ fontSize: "12px", color: "var(--text-secondary)" }}>
                          {Math.round(ev.data.elapsed_ms)}ms
                        </span>
                      ) : null}
                    </div>
                    <pre className="payload-pre" style={{ marginTop: 0 }}>
                      {JSON.stringify(ev.data, null, 2)}
                    </pre>
                  </div>
                ))}
              </>
            )}
          </div>
        )}
      </aside>
    </div>
  );
}
