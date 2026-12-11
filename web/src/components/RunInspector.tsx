import { useRef, useState } from "react";
import {
  getRunAudit,
  resumeRun,
  type AuditResponse,
  type RunDetail,
  type RunStreamEvent,
} from "../api";
import { buildDiffLines, isTestPath } from "../utils/diff";

export type InspectorTab = "evidence" | "patch" | "policy";

interface RunInspectorProps {
  runDetail: RunDetail | null;
  detailError: string | null;
  events: RunStreamEvent[];
  scrubberIndex: number;
  writeEnabled: boolean;
  activeTab?: InspectorTab;
  onResumed: () => void;
}

export function RunInspector({
  runDetail,
  detailError,
  events,
  scrubberIndex,
  writeEnabled,
  activeTab,
  onResumed,
}: RunInspectorProps) {
  const [highlightedQuote, setHighlightedQuote] = useState<string | null>(null);
  const [audit, setAudit] = useState<AuditResponse | null>(null);
  const [auditError, setAuditError] = useState<string | null>(null);
  const [auditLoading, setAuditLoading] = useState(false);

  const [resumeBusy, setResumeBusy] = useState(false);
  const [resumeMsg, setResumeMsg] = useState<string | null>(null);
  const [resumeError, setResumeError] = useState<string | null>(null);

  const logLineRefs = useRef<Record<number, HTMLDivElement | null>>({});

  if (detailError) {
    return <div className="state-box state-error">Failed to load run detail: {detailError}</div>;
  }
  if (!runDetail) {
    return <div className="state-box">Loading run details...</div>;
  }

  const activeSlice = events.slice(0, Math.max(0, scrubberIndex + 1));
  const dx = runDetail.diagnosis ?? {};

  // Extract log text if emitted in trace, otherwise build from log_evidence quotes
  let rawLog = "";
  for (const ev of activeSlice) {
    if (ev.event === "node" && typeof ev.data.log === "string" && ev.data.log) {
      rawLog = ev.data.log;
    } else if (ev.event === "node" && typeof ev.data.output === "string" && ev.data.output) {
      rawLog = rawLog ? `${rawLog}\n${ev.data.output}` : ev.data.output;
    }
  }
  const logEvidenceQuotes = (dx.log_evidence ?? []).map((e) => e.quote).filter(Boolean);
  if (!rawLog && logEvidenceQuotes.length > 0) {
    rawLog = logEvidenceQuotes.join("\n");
  }
  const logLines = rawLog ? rawLog.split("\n") : [];

  // Extract grounding rejections (WEAK / FABRICATED) from verify events up to scrubberIndex
  const groundingRejections: Array<{ level: string; reason: string }> = [];
  for (const ev of activeSlice) {
    if (ev.event === "node" && ev.data.node === "verify") {
      const kind = String(ev.data.kind ?? "");
      if (kind.includes("fail") || kind === "grounding_fail") {
        groundingRejections.push({
          level: "FABRICATED",
          reason: String(ev.data.detail ?? "grounding verification failed"),
        });
      }
      if (Array.isArray(ev.data.dropped)) {
        for (const d of ev.data.dropped) {
          groundingRejections.push({ level: "WEAK", reason: String(d) });
        }
      }
      if (Array.isArray(ev.data.fabricated)) {
        for (const f of ev.data.fabricated) {
          groundingRejections.push({ level: "FABRICATED", reason: String(f) });
        }
      }
    }
  }

  // Extract policy, confidence, and CI status from events up to scrubberIndex
  let policyDecision = "";
  let policyReason = "";
  let ciStatus = runDetail.status === "AWAITING_CI" ? "AWAITING_CI" : "";
  let topScore: number | null = typeof dx.confidence === "number" ? dx.confidence : null;

  for (const ev of activeSlice) {
    if (ev.event === "node") {
      if (ev.data.node === "retrieve" && typeof ev.data.detail === "string") {
        const m = /top score ([0-9.]+)/i.exec(ev.data.detail);
        if (m && topScore === null) topScore = Number.parseFloat(m[1]);
      }
      if (ev.data.node === "policy") {
        policyDecision = String(ev.data.kind ?? "");
        policyReason = String(ev.data.detail ?? "");
      }
      if (ev.data.node === "await_ci") {
        ciStatus = `${String(ev.data.kind ?? "")}: ${String(ev.data.detail ?? "")}`.trim();
      }
    }
  }

  const citations = dx.citations ?? [];
  const totalQuotes = logEvidenceQuotes.length + citations.length;
  const quoteLabel = `${totalQuotes} ${totalQuotes === 1 ? "citation" : "citations"}`;
  const diffGroups = buildDiffLines(dx.diff, dx.edits);
  const modifiesTests = (dx.edits ?? []).some((e) => isTestPath(e.path));
  const awaitingApproval = runDetail.status === "AWAITING_APPROVAL";
  const canResume = awaitingApproval && writeEnabled && !resumeBusy;

  const showEvidence = !activeTab || activeTab === "evidence";
  const showPatch = !activeTab || activeTab === "patch";
  const showPolicy = !activeTab || activeTab === "policy";

  const scrollToQuote = (quote: string) => {
    setHighlightedQuote(quote);
    const qLower = quote.toLowerCase();
    const idx = logLines.findIndex((ln) => ln.toLowerCase().includes(qLower));
    if (idx >= 0 && logLineRefs.current[idx]) {
      logLineRefs.current[idx]?.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  };

  const handleVerifyAudit = async () => {
    setAuditLoading(true);
    setAuditError(null);
    try {
      const res = await getRunAudit(runDetail.thread_id);
      setAudit(res);
    } catch (err: unknown) {
      setAuditError(err instanceof Error ? err.message : String(err));
    } finally {
      setAuditLoading(false);
    }
  };

  const handleResume = async (approved: boolean) => {
    setResumeBusy(true);
    setResumeError(null);
    setResumeMsg(null);
    try {
      const res = await resumeRun(runDetail.thread_id, approved);
      setResumeMsg(`Resumed (${res.approved ? "approved" : "rejected"})`);
      onResumed();
    } catch (err: unknown) {
      setResumeError(err instanceof Error ? err.message : String(err));
    } finally {
      setResumeBusy(false);
    }
  };

  return (
    <div className="inspector-grid">
      {/* Evidence Panel */}
      {showEvidence ? (
      <section className="card" aria-label="Evidence panel">
        <div className="card-header">
          <h3 className="card-title">Evidence &amp; Grounding</h3>
          <span className="badge badge-info num">{quoteLabel}</span>
        </div>

        {dx.root_cause ? (
          <div className="inset" style={{ marginBottom: "12px" }}>
            <div className="kv-label">Root Cause</div>
            <div className="kv-value">{dx.root_cause}</div>
          </div>
        ) : null}

        {groundingRejections.length > 0 ? (
          <div style={{ display: "flex", flexDirection: "column", gap: "6px", marginBottom: "12px" }}>
            {groundingRejections.map((rej, i) => (
              <div key={i} className="inset rejection-item">
                <span className="badge badge-danger">{rej.level === "WEAK" ? "Weak" : "Fabricated"}</span>
                <span className="mono" style={{ fontSize: "12px" }}>
                  {rej.reason}
                </span>
              </div>
            ))}
          </div>
        ) : null}

        {totalQuotes > 0 ? (
          <div className="citation-list" style={{ marginBottom: "12px" }}>
            {logEvidenceQuotes.map((q, i) => (
              <button
                key={`le-${i}`}
                type="button"
                className="citation-chip"
                onClick={() => scrollToQuote(q)}
              >
                <span className="badge badge-ok">Log</span>
                <span className="mono">{q}</span>
              </button>
            ))}
            {citations.map((c, i) => (
              <button
                key={`cit-${i}`}
                type="button"
                className="citation-chip"
                onClick={() => scrollToQuote(c.quote)}
              >
                <span className="badge badge-info">{c.chunk_id ?? "Runbook"}</span>
                <span className="mono">{c.quote}</span>
              </button>
            ))}
          </div>
        ) : null}

        {logLines.length > 0 ? (
          <div className="log-box" role="region" aria-label="CI log lines">
            {logLines.map((line, idx) => {
              const lower = line.toLowerCase();
              const isVerified = logEvidenceQuotes.some((q) => q && lower.includes(q.toLowerCase()));
              const isFocused = Boolean(
                highlightedQuote && lower.includes(highlightedQuote.toLowerCase()),
              );
              return (
                <div
                  key={idx}
                  ref={(el) => {
                    logLineRefs.current[idx] = el;
                  }}
                  className={`log-line${isVerified ? " verified" : ""}${isFocused ? " focused" : ""}`}
                >
                  <span className="log-ln num">{idx + 1}</span>
                  <span className="mono">{line || " "}</span>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="state-box">No log lines captured for this run yet.</div>
        )}
      </section>
      ) : null}

      {/* Unified Diff Viewer */}
      {showPatch ? (
      <section className="card" aria-label="Unified diff viewer">
        <div className="card-header">
          <h3 className="card-title">Proposed Patch</h3>
          <div className="badges">
            {awaitingApproval ? (
              <span className="badge badge-warn">Requires approval</span>
            ) : null}
            {modifiesTests ? <span className="badge badge-danger">Modifies tests</span> : null}
          </div>
        </div>

        {diffGroups.length === 0 ? (
          <div className="state-box">No patch edits proposed for this run.</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
            {diffGroups.map((grp, gi) => (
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
            ))}
          </div>
        )}
      </section>
      ) : null}

      {/* Policy Gate & Actions Card */}
      {showPolicy ? (
      <section className="card" aria-label="Policy gate and actions">
        <div className="card-header">
          <h3 className="card-title">Policy Gate &amp; Actions</h3>
          <span className="badge badge-info">{runDetail.status}</span>
        </div>

        <div className="kv-grid" style={{ marginBottom: "12px" }}>
          <div className="inset">
            <div className="kv-label">Confidence / Score</div>
            <div className="kv-value num">{topScore !== null ? topScore.toFixed(4) : "—"}</div>
          </div>
          <div className="inset">
            <div className="kv-label">Policy Decision</div>
            <div className="kv-value">{policyDecision || runDetail.status || "—"}</div>
          </div>
          <div className="inset">
            <div className="kv-label">LLM Calls (Saved)</div>
            <div className="kv-value num">
              {runDetail.llm_calls} ({runDetail.saved_llm_calls})
            </div>
          </div>
          <div className="inset">
            <div className="kv-label">CI Status</div>
            <div className="kv-value">{ciStatus || "—"}</div>
          </div>
        </div>

        {policyReason ? (
          <div className="inset" style={{ marginBottom: "12px" }}>
            <div className="kv-label">Decision Reason</div>
            <div className="kv-value">{policyReason}</div>
          </div>
        ) : null}

        <div className="action-row" style={{ marginBottom: "12px" }}>
          <button
            type="button"
            className="btn btn-approve"
            disabled={!canResume}
            title={
              !writeEnabled
                ? "Disabled in dry-run mode (AEGIS_ALLOW_WRITE != 1)"
                : !awaitingApproval
                  ? "Run is not awaiting approval"
                  : "Approve and open PR"
            }
            onClick={() => handleResume(true)}
          >
            Approve
          </button>
          <button
            type="button"
            className="btn btn-reject"
            disabled={!canResume}
            title={
              !writeEnabled
                ? "Disabled in dry-run mode (AEGIS_ALLOW_WRITE != 1)"
                : !awaitingApproval
                  ? "Run is not awaiting approval"
                  : "Reject proposed patch"
            }
            onClick={() => handleResume(false)}
          >
            Reject
          </button>
          {!writeEnabled ? (
            <span className="badge badge-warn">
              Dry run · writes disabled
            </span>
          ) : null}
          {runDetail.pr_url ? (
            <a
              href={runDetail.pr_url}
              target="_blank"
              rel="noreferrer"
              className="btn-link"
            >
              Open PR ↗
            </a>
          ) : null}
        </div>

        {resumeMsg ? <div className="badge badge-ok">{resumeMsg}</div> : null}
        {resumeError ? <div className="badge badge-danger">{resumeError}</div> : null}

        <div className="inset" style={{ marginTop: "12px" }}>
          <div className="card-header" style={{ marginBottom: "4px" }}>
            <span className="kv-label">Audit Head Hash</span>
            <button
              type="button"
              className="btn-link"
              disabled={auditLoading}
              onClick={handleVerifyAudit}
            >
              {auditLoading ? "Verifying..." : "Verify chain"}
            </button>
          </div>
          <div className="mono break-anywhere" style={{ fontSize: "12px" }}>
            {runDetail.audit_head || audit?.head_hash || "—"}
          </div>
          {audit ? (
            <div style={{ marginTop: "8px", display: "flex", gap: "8px", alignItems: "center" }}>
              <span className={`badge ${audit.valid ? "badge-ok" : "badge-danger"}`}>
                {audit.valid ? "Chain valid" : "Chain broken"}
              </span>
              <span className="num" style={{ fontSize: "12px", color: "var(--text-secondary)" }}>
                {audit.entries.length} {audit.entries.length === 1 ? "entry" : "entries"}
              </span>
            </div>
          ) : null}
          {auditError ? <div className="badge badge-danger">{auditError}</div> : null}
        </div>
      </section>
      ) : null}
    </div>
  );
}
