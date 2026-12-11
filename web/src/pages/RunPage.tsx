import { useCallback, useEffect, useMemo, useState } from "react";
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
import { GraphCanvas, nodeDisplayName } from "../components/GraphCanvas";
import { RunEvidenceCard, RunGateCard, RunPatchCard } from "../components/RunInspector";

interface RunPageProps {
  writeEnabled: boolean;
}

/** Hard ceiling from AGENTS.md: retries count against 6 LLM calls per run. */
const LLM_BUDGET = 6;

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

function formatStatusLabel(status: string): string {
  if (!status) return "Unknown";
  return status
    .toLowerCase()
    .split("_")
    .map((w, idx) => (idx === 0 ? w.charAt(0).toUpperCase() + w.slice(1) : w))
    .join(" ");
}

function dotClass(status: string): string {
  const s = status.toUpperCase();
  if (s === "CACHE_HIT") return "cache";
  if (s === "VERIFIED" || s === "PR_OPENED") return "ok";
  if (s === "AWAITING_APPROVAL" || s === "AWAITING_CI" || s === "RUNNING") return "live";
  if (s === "BLOCKED" || s === "FAILED" || s === "LLM_UNAVAILABLE" || s === "REJECTED") return "bad";
  return "";
}

function pillFor(status: string): { label: string; cls: string } {
  const s = status.toUpperCase();
  if (s === "VERIFIED" || s === "PR_OPENED") return { label: "Verified by CI", cls: "pill ok" };
  if (s === "CACHE_HIT") return { label: "Cache hit · 0 LLM calls", cls: "pill ok" };
  if (s === "AWAITING_APPROVAL") return { label: "Waiting for you", cls: "pill warn" };
  if (s === "AWAITING_CI") return { label: "Waiting for CI", cls: "pill warn" };
  if (s === "RUNNING") return { label: "Detected", cls: "pill" };
  if (s === "BLOCKED" || s === "FAILED" || s === "LLM_UNAVAILABLE") {
    return { label: formatStatusLabel(status), cls: "pill bad" };
  }
  if (s === "REJECTED") return { label: "Rejected — nothing written", cls: "pill bad" };
  return { label: formatStatusLabel(status), cls: "pill" };
}

function incidentLine(run: RunSummary): string {
  const s = run.status.toUpperCase();
  if (s === "CACHE_HIT") return `Cache hit · 0 LLM calls · ${run.repo || "—"}`;
  if (s === "VERIFIED" || s === "PR_OPENED") {
    return `${formatStatusLabel(run.status)}${run.branch ? ` · ${run.branch}` : ""}`;
  }
  if (s === "AWAITING_APPROVAL") return `Awaiting approval · ${run.repo || "—"}`;
  if (s === "AWAITING_CI") return `Waiting for CI · ${run.repo || "—"}`;
  return `${formatStatusLabel(run.status)} · ${run.repo || "—"}`;
}

function parseTs(value: unknown): number | null {
  if (typeof value !== "string" || !value) return null;
  const ts = Date.parse(value);
  return Number.isNaN(ts) ? null : ts;
}

function formatClock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const mm = String(Math.floor(total / 60)).padStart(2, "0");
  const ss = String(total % 60).padStart(2, "0");
  return `${mm}:${ss}`;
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

  const [scrubberIndex, setScrubberIndex] = useState(0);
  const [followLive, setFollowLive] = useState(true);
  const [isPlaying, setIsPlaying] = useState(false);
  const [selectedNode, setSelectedNode] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  const [nowMs, setNowMs] = useState(() => Date.now());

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

  // Live incident feed via GET /feed SSE — auto-selects new incidents.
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
      // Offline feed: getRuns() already populated the list.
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

  useEffect(() => {
    if (!streamLoading) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [streamLoading]);

  const handleSelectNode = (nodeId: string) => {
    setSelectedNode((prev) => (prev === nodeId ? null : nodeId));
    const idx = events.findIndex((ev) => ev.event === "node" && ev.data.node === nodeId);
    if (idx >= 0) {
      setFollowLive(false);
      setIsPlaying(false);
      setScrubberIndex(idx);
    }
  };

  const selectedRun = runs.find((r) => r.id === selectedId) ?? null;
  const status = runDetail?.status || selectedRun?.status || "";
  const isCacheHit = status.toUpperCase() === "CACHE_HIT";
  const maxStep = Math.max(0, events.length - 1);

  const elapsedMs = useMemo(() => {
    const stamps = events
      .map((ev) => parseTs(ev.data.ts))
      .filter((v): v is number => v !== null);
    const start = stamps.length > 0 ? stamps[0] : parseTs(runDetail?.created_at);
    if (start === null) return null;
    const last = stamps.length > 0 ? stamps[stamps.length - 1] : parseTs(runDetail?.updated_at);
    const end = streamLoading ? Math.max(start, nowMs) : last ?? parseTs(runDetail?.updated_at) ?? start;
    return Math.max(0, end - start);
  }, [events, runDetail?.created_at, runDetail?.updated_at, streamLoading, nowMs]);

  const llmCalls = isCacheHit ? 0 : runDetail?.llm_calls ?? 0;
  const tokens = (runDetail?.prompt_tokens ?? 0) + (runDetail?.completion_tokens ?? 0);
  const pill = pillFor(status);

  const headline = runDetail?.diagnosis?.root_cause
    ? String(runDetail.diagnosis.root_cause)
    : selectedRun
      ? `CI run ${selectedRun.failure_id ?? selectedRun.id.slice(0, 12)} failed`
      : "Select an incident";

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
    selectedNodeEvents.length > 0 ? selectedNodeEvents[selectedNodeEvents.length - 1] : null;

  return (
    <div className="run-app">
      <aside className="run-aside" aria-label="Live incident feed">
        <h3>
          <span>Incidents</span>
          <span className="num">{runs.length}</span>
        </h3>
        {runsLoading ? (
          <div className="state-box">Loading incidents…</div>
        ) : runsError ? (
          <div className="state-box state-error">{runsError}</div>
        ) : runs.length === 0 ? (
          <div className="state-box">No incidents recorded yet.</div>
        ) : (
          runs.map((run) => (
            <button
              key={run.id}
              type="button"
              className={`inc${selectedId === run.id ? " sel" : ""}`}
              onClick={() => setSelectedId(run.id)}
            >
              <div className="r1">
                <span className={`dot ${dotClass(run.status)}`} aria-hidden="true" />
                <span className="mono">
                  {run.failure_id ? `run ${run.failure_id}` : run.id.slice(0, 12)}
                </span>
                <span className="t" title={run.created}>
                  {formatRelativeTime(run.created)}
                </span>
              </div>
              <div className="r2">{incidentLine(run)}</div>
            </button>
          ))
        )}
        <div className="note">
          Every value on this screen is read from <span className="mono">/feed</span>,{" "}
          <span className="mono">/runs</span>, <span className="mono">/runs/&#123;id&#125;/events</span>{" "}
          and <span className="mono">/graph</span>. Nothing is simulated.
        </div>
      </aside>

      <main className="run-main">
        <div className="hero">
          <div>
            <span className={pill.cls}>
              <span className="dot" style={{ background: "currentColor" }} aria-hidden="true" />
              {pill.label}
            </span>
            <h1>{headline}</h1>
            <div className="sub mono">
              {selectedRun?.repo || runDetail?.repo || "—"}
              {selectedRun?.failure_id || runDetail?.failure_id
                ? ` · run ${selectedRun?.failure_id ?? runDetail?.failure_id}`
                : ""}
              {runDetail?.pr_branch ? ` · ${runDetail.pr_branch}` : ""}
            </div>
            <p className="plain">
              Aegis watches your CI. When a build fails it <b>finds the cause</b>,{" "}
              <b>proves it from the log</b>, proposes the <b>smallest fix</b>, asks you, then{" "}
              <b>opens a PR</b> and checks that CI turns green. It never merges.
            </p>
          </div>
          <div className="stats">
            <div className="stat">
              <small>Elapsed</small>
              <strong>{elapsedMs === null ? "—" : formatClock(elapsedMs)}</strong>
            </div>
            <div className="stat">
              <small>LLM calls</small>
              <strong>
                {llmCalls}
                <span style={{ color: "var(--dim)", fontWeight: 400 }}>/{LLM_BUDGET}</span>
              </strong>
            </div>
            <div className="stat">
              <small>Tokens</small>
              <strong>{tokens.toLocaleString()}</strong>
            </div>
          </div>
        </div>

        <section className="card graph" aria-label="Execution graph and time-travel scrubber">
          <div className="hd">
            Execution graph
            <span className="r">
              <button
                type="button"
                className="ghost"
                disabled={events.length === 0}
                onClick={() => {
                  setSelectedNode(null);
                  setFollowLive(false);
                  setScrubberIndex(0);
                  setIsPlaying(events.length > 1);
                }}
              >
                ↻ Replay
              </button>
            </span>
          </div>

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

          {streamError ? <div className="state-box state-error">{streamError}</div> : null}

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
                  if (!isPlaying && scrubberIndex >= maxStep) setScrubberIndex(0);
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
                className={`btn-link${followLive ? " active-filter" : ""}`}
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

            <span className="num" style={{ fontSize: 12, color: "var(--mut)" }}>
              Step {events.length > 0 ? scrubberIndex + 1 : 0} / {events.length}
            </span>
          </div>

          {selectedNode ? (
            <div className="node-detail">
              <div className="hd">
                <span className="mono">{selectedNode}</span>
                <span className="r">
                  {nodeDisplayName(selectedNode)}
                  <button type="button" className="btn-link" onClick={() => setSelectedNode(null)}>
                    Clear
                  </button>
                </span>
              </div>
              {selectedNodeEvents.length === 0 ? (
                <div className="state-box">
                  No events for <span className="mono">{selectedNode}</span> up to this step.
                </div>
              ) : (
                <>
                  <div className="kv">
                    {latestNodeEvent ? (
                      <>
                        <b>{String(latestNodeEvent.data.kind ?? latestNodeEvent.event)}</b>{" "}
                        {String(latestNodeEvent.data.detail ?? "")}
                        {typeof latestNodeEvent.data.elapsed_ms === "number"
                          ? ` · ${Math.round(latestNodeEvent.data.elapsed_ms)} ms`
                          : ""}
                      </>
                    ) : null}
                  </div>
                  <div style={{ marginTop: 8 }}>
                    {selectedNodeEvents.map((ev, i) => (
                      <div key={i} className="inset" style={{ marginBottom: 6 }}>
                        <pre className="payload-pre" style={{ marginTop: 0 }}>
                          {JSON.stringify(ev.data, null, 2)}
                        </pre>
                      </div>
                    ))}
                  </div>
                </>
              )}
            </div>
          ) : null}
        </section>

        <div className="grid2">
          <RunEvidenceCard
            runDetail={runDetail}
            detailError={detailError}
            events={events}
            scrubberIndex={scrubberIndex}
          />
          <RunPatchCard
            runDetail={runDetail}
            detailError={detailError}
            events={events}
            scrubberIndex={scrubberIndex}
          />
        </div>

        <RunGateCard
          runDetail={runDetail}
          detailError={detailError}
          events={events}
          scrubberIndex={scrubberIndex}
          writeEnabled={writeEnabled}
          onResumed={() => setRefreshTick((t) => t + 1)}
        />
      </main>
    </div>
  );
}
