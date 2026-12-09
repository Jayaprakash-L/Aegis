import { useEffect, useState } from "react";
import { getRuns, streamRunEvents, type RunStreamEvent, type RunSummary } from "../api";

function statusBadgeClass(status: string): string {
  if (status === "VERIFIED" || status === "PR_OPENED" || status === "CACHE_HIT") return "badge-ok";
  if (status === "AWAITING_APPROVAL" || status === "AWAITING_CI" || status === "RUNNING") return "badge-warn";
  if (status === "BLOCKED" || status === "FAILED" || status === "LLM_UNAVAILABLE") return "badge-danger";
  return "badge-info";
}

export function RunPage() {
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [runsLoading, setRunsLoading] = useState(true);
  const [runsError, setRunsError] = useState<string | null>(null);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [events, setEvents] = useState<RunStreamEvent[]>([]);
  const [streamLoading, setStreamLoading] = useState(false);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});

  useEffect(() => {
    let active = true;
    setRunsLoading(true);
    getRuns()
      .then((res) => {
        if (!active) return;
        setRuns(res.runs);
        setRunsError(null);
        if (res.runs.length > 0) {
          setSelectedId((prev) => prev ?? res.runs[0].id);
        }
      })
      .catch((err: unknown) => {
        if (active) setRunsError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (active) setRunsLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    const ctrl = new AbortController();
    setEvents([]);
    setExpanded({});
    setStreamError(null);
    setStreamLoading(true);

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
  }, [selectedId]);

  return (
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

              return (
                <div key={idx} className="timeline-node">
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
  );
}
