import { useCallback, useEffect, useRef, useState } from "react";
import {
  getGraph,
  getRunDetail,
  getRuns,
  streamRunEvents,
  type GraphResponse,
  type RunDetail,
  type RunStreamEvent,
  type RunSummary,
} from "../api";
import { GraphCanvas } from "../components/GraphCanvas";
import { RunInspector } from "../components/RunInspector";

interface RunPageProps {
  writeEnabled: boolean;
}

function statusBadgeClass(status: string): string {
  if (status === "VERIFIED" || status === "PR_OPENED" || status === "CACHE_HIT") return "badge-ok";
  if (status === "AWAITING_APPROVAL" || status === "AWAITING_CI" || status === "RUNNING") return "badge-warn";
  if (status === "BLOCKED" || status === "FAILED" || status === "LLM_UNAVAILABLE") return "badge-danger";
  return "badge-info";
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

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
      <section className="card" aria-label="Graph canvas and time-travel scrubber">
        <GraphCanvas
          graph={graph}
          graphError={graphError}
          events={events}
          scrubberIndex={scrubberIndex}
          isStreaming={streamLoading}
          isCacheHit={isCacheHit}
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

      <div className="run-layout">
        <section className="card" aria-label="Runs">
          <div className="card-header">
            <h2 className="card-title">Runs</h2>
            <span className="badge badge-muted num">{runs.length}</span>
          </div>
          {runsLoading ? (
            <div className="state-box">Loading runs...</div>
          ) : runsError ? (
            <div className="state-box state-error">{runsError}</div>
          ) : runs.length === 0 ? (
            <div className="state-box">No runs recorded yet.</div>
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
                    <span className="mono">{run.id}</span>
                    <span className={`badge ${statusBadgeClass(run.status)}`}>{run.status}</span>
                  </div>
                  <div className="run-item-meta">
                    <span>{run.repo}</span>
                    <span className="num">
                      {run.confidence !== null ? run.confidence.toFixed(2) : "—"}
                    </span>
                  </div>
                  <div className="run-item-meta">
                    <span className="mono">{run.branch || "—"}</span>
                    <span className="num">{run.created}</span>
                  </div>
                </button>
              ))}
            </div>
          )}
        </section>

        <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
          {selectedId ? (
            <RunInspector
              runDetail={runDetail}
              detailError={detailError}
              events={events}
              scrubberIndex={scrubberIndex}
              writeEnabled={writeEnabled}
              onResumed={() => setRefreshTick((t) => t + 1)}
            />
          ) : null}

          <section className="card" aria-label="Run timeline">
            <div className="card-header">
              <h2 className="card-title">
                Timeline {selectedId ? <span className="mono">({selectedId})</span> : null}
              </h2>
              {streamLoading ? <span className="badge badge-info">STREAMING</span> : null}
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
                    ev.event === "node" ? String(ev.data.node ?? "node") : ev.event.toUpperCase();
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
                          <span className="badge badge-info">{kind}</span>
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
        </div>
      </div>
    </div>
  );
}
