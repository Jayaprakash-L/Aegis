import { useCallback, useEffect, useState } from "react";
import { getRunDetail, getRuns, resumeRun, type RunDetail, type RunSummary } from "../api";
import { buildDiffLines, isTestPath } from "../utils/diff";

interface InboxPageProps {
  writeEnabled: boolean;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    target.isContentEditable
  );
}

export function InboxPage({ writeEnabled }: InboxPageProps) {
  const [queue, setQueue] = useState<RunSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);

  const fetchQueue = useCallback(() => {
    setLoading(true);
    getRuns()
      .then((res) => {
        const pending = res.runs.filter(
          (r) => r.awaiting_approval || r.status === "AWAITING_APPROVAL",
        );
        setQueue(pending);
        setError(null);
        setSelectedId((prev) => {
          if (prev && pending.some((r) => r.id === prev)) return prev;
          return pending[0]?.id ?? null;
        });
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        setLoading(false);
      });
  }, []);

  useEffect(() => {
    fetchQueue();
  }, [fetchQueue]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetailError(null);
    getRunDetail(selectedId)
      .then((res) => {
        if (active) setDetail(res);
      })
      .catch((err: unknown) => {
        if (active) setDetailError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      active = false;
    };
  }, [selectedId]);

  const handleDecision = useCallback(
    async (approved: boolean) => {
      if (!selectedId || !writeEnabled || busy) return;
      setBusy(true);
      setActionErr(null);
      setActionMsg(null);
      try {
        await resumeRun(selectedId, approved);
        setActionMsg(`${selectedId}: ${approved ? "approved" : "rejected"}`);
        fetchQueue();
      } catch (err: unknown) {
        setActionErr(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
    },
    [selectedId, writeEnabled, busy, fetchQueue],
  );

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isEditableTarget(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "j" && queue.length > 0) {
        e.preventDefault();
        const idx = queue.findIndex((r) => r.id === selectedId);
        const nextIdx = idx < 0 ? 0 : Math.min(queue.length - 1, idx + 1);
        setSelectedId(queue[nextIdx].id);
      } else if (e.key === "k" && queue.length > 0) {
        e.preventDefault();
        const idx = queue.findIndex((r) => r.id === selectedId);
        const prevIdx = idx <= 0 ? 0 : idx - 1;
        setSelectedId(queue[prevIdx].id);
      } else if (e.key === "a" && writeEnabled && selectedId) {
        e.preventDefault();
        void handleDecision(true);
      } else if (e.key === "r" && writeEnabled && selectedId) {
        e.preventDefault();
        void handleDecision(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [queue, selectedId, writeEnabled, handleDecision]);

  if (loading) {
    return <div className="state-box">Loading approval queue...</div>;
  }
  if (error) {
    return <div className="state-box state-error">Failed to load inbox: {error}</div>;
  }
  if (queue.length === 0) {
    return (
      <div className="state-box">
        No runs awaiting human approval.
        {actionMsg ? <div className="badge badge-ok" style={{ marginLeft: "8px" }}>{actionMsg}</div> : null}
      </div>
    );
  }

  const selectedSummary = queue.find((r) => r.id === selectedId) ?? queue[0];
  const dx = detail?.diagnosis ?? {};
  const diffGroups = buildDiffLines(dx.diff, dx.edits);
  const modifiesTests = (dx.edits ?? []).some((e) => isTestPath(e.path));

  return (
    <div className="run-layout">
      <section className="card" aria-label="Approval queue">
        <div className="card-header">
          <h2 className="card-title">Approval Queue</h2>
          <span className="badge badge-warn num">{queue.length}</span>
        </div>
        <div className="kv-label" style={{ marginBottom: "8px" }}>
          Keys: <span className="mono">j/k</span> navigate · <span className="mono">a</span> approve ·{" "}
          <span className="mono">r</span> reject
        </div>
        <div className="run-list">
          {queue.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`run-item${selectedSummary.id === item.id ? " selected" : ""}`}
              onClick={() => setSelectedId(item.id)}
            >
              <div className="run-item-top">
                <span className="mono">{item.id}</span>
                <span className="badge badge-warn">APPROVAL</span>
              </div>
              <div className="run-item-meta">
                <span>{item.repo}</span>
                <span className="num">
                  {item.confidence !== null ? item.confidence.toFixed(2) : "—"}
                </span>
              </div>
              <div className="run-item-meta">
                <span className="mono">{item.branch || "—"}</span>
                <span className="num">{item.created}</span>
              </div>
            </button>
          ))}
        </div>
      </section>

      <section className="card" aria-label="Approval detail">
        <div className="card-header">
          <h2 className="card-title">
            Review <span className="mono">{selectedSummary.id}</span>
          </h2>
          <div className="badges">
            <span className="badge badge-warn">requires_human_approval</span>
            {modifiesTests ? <span className="badge badge-danger">modifies tests</span> : null}
          </div>
        </div>

        <div className="kv-grid" style={{ marginBottom: "12px" }}>
          <div className="inset">
            <div className="kv-label">Repo</div>
            <div className="kv-value mono">{selectedSummary.repo}</div>
          </div>
          <div className="inset">
            <div className="kv-label">Branch</div>
            <div className="kv-value mono">{detail?.pr_branch || selectedSummary.branch || "—"}</div>
          </div>
          <div className="inset">
            <div className="kv-label">Confidence</div>
            <div className="kv-value num">
              {selectedSummary.confidence !== null ? selectedSummary.confidence.toFixed(4) : "—"}
            </div>
          </div>
        </div>

        {detailError ? (
          <div className="state-box state-error">Failed to load detail: {detailError}</div>
        ) : !detail ? (
          <div className="state-box">Loading diff preview...</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
            {dx.root_cause ? (
              <div className="inset">
                <div className="kv-label">Root Cause</div>
                <div className="kv-value">{dx.root_cause}</div>
              </div>
            ) : null}

            {diffGroups.length === 0 ? (
              <div className="state-box">No patch edits attached to this run.</div>
            ) : (
              diffGroups.map((grp, gi) => (
                <div key={gi} className="diff-file">
                  <div className="diff-file-hdr mono">{grp.path}</div>
                  <div className="diff-lines">
                    {grp.lines.map((ln, li) => (
                      <div key={li} className={`diff-line diff-${ln.kind} mono`}>
                        {ln.text}
                      </div>
                    ))}
                  </div>
                </div>
              ))
            )}
          </div>
        )}

        <div className="action-row" style={{ marginTop: "16px" }}>
          <button
            type="button"
            className="btn btn-approve"
            disabled={!writeEnabled || busy}
            title={
              !writeEnabled
                ? "Disabled in DRY-RUN mode (AEGIS_ALLOW_WRITE != 1)"
                : "Approve and open PR (a)"
            }
            onClick={() => void handleDecision(true)}
          >
            Approve (a)
          </button>
          <button
            type="button"
            className="btn btn-reject"
            disabled={!writeEnabled || busy}
            title={
              !writeEnabled
                ? "Disabled in DRY-RUN mode (AEGIS_ALLOW_WRITE != 1)"
                : "Reject proposed patch (r)"
            }
            onClick={() => void handleDecision(false)}
          >
            Reject (r)
          </button>
          {!writeEnabled ? (
            <span className="badge badge-warn">
              DRY-RUN: writes disabled (set AEGIS_ALLOW_WRITE=1 to enable resume)
            </span>
          ) : null}
          {actionMsg ? <span className="badge badge-ok">{actionMsg}</span> : null}
          {actionErr ? <span className="badge badge-danger">{actionErr}</span> : null}
        </div>
      </section>
    </div>
  );
}
