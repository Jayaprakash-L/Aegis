import { useMemo, useState } from "react";
import {
  getRunAudit,
  resumeRun,
  type AuditResponse,
  type RunDetail,
  type RunStreamEvent,
} from "../api";
import { buildDiffLines, countChanges, isCiPath, isTestPath } from "../utils/diff";

interface CardProps {
  runDetail: RunDetail | null;
  detailError: string | null;
  events: RunStreamEvent[];
  scrubberIndex: number;
}

const MAX_LOG_LINES = 600;

function activeSlice(events: RunStreamEvent[], scrubberIndex: number): RunStreamEvent[] {
  return events.slice(0, Math.max(0, scrubberIndex + 1));
}

function lastNodeEvent(
  events: RunStreamEvent[],
  nodeId: string,
): RunStreamEvent | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const ev = events[i];
    if (ev.event === "node" && ev.data.node === nodeId) return ev;
  }
  return null;
}

/** First line of a quote is enough to locate a (possibly multi-line) match. */
function quoteAnchor(quote: string): string {
  return quote.split("\n").find((ln) => ln.trim().length > 0)?.trim() ?? "";
}

export function RunEvidenceCard({ runDetail, detailError, events, scrubberIndex }: CardProps) {
  const slice = useMemo(() => activeSlice(events, scrubberIndex), [events, scrubberIndex]);
  const logText = runDetail?.log_text ?? "";
  const logLines = useMemo(() => (logText ? logText.split(/\r?\n/) : []), [logText]);

  if (detailError) {
    return <div className="state-box state-error">Failed to load run detail: {detailError}</div>;
  }
  if (!runDetail) {
    return <div className="state-box">Loading run details...</div>;
  }

  const dx = runDetail.diagnosis ?? {};
  const quotes = runDetail.grounding?.quotes ?? [];
  const verified = quotes.filter((q) => q.verified);
  const rejected = quotes.filter((q) => !q.verified);
  // Cache hits keep the stored diagnosis but not the log, so show them as stored, never as verified.
  const cachedQuotes: Array<{ quote: string; chunk_id: string | null }> = [
    ...(dx.log_evidence ?? []).map((e) => ({ quote: String(e.quote ?? ""), chunk_id: null })),
    ...(dx.citations ?? []).map((c) => ({
      quote: String(c.quote ?? ""),
      chunk_id: c.chunk_id ?? null,
    })),
  ].filter((q) => q.quote.trim().length > 0);

  const logQuotes = verified
    .filter((q) => q.source === "log")
    .map((q) => quoteAnchor(q.quote))
    .filter(Boolean);

  const verifiedLineIdx = new Map<number, string>();
  if (logQuotes.length > 0) {
    logLines.forEach((line, idx) => {
      const hit = logQuotes.find((q) => line.includes(q));
      if (hit) verifiedLineIdx.set(idx, hit);
    });
  }

  const verifyEv = lastNodeEvent(slice, "verify");
  const fresh = verifyEv !== null && slice[slice.length - 1] === verifyEv;

  const shownLines = logLines.slice(0, MAX_LOG_LINES);
  const hiddenLines = logLines.length - shownLines.length;

  return (
    <section className="card" aria-label="Grounded evidence">
      <div className="hd">
        Grounded evidence
        <span className="r">every quote is checked against the real log</span>
      </div>
      <div className="body">
        <div className="diag">
          <small>Root cause</small>
          <span>{dx.root_cause || "no diagnosis recorded for this run yet"}</span>
        </div>

        {shownLines.length > 0 ? (
          <div className="log" role="region" aria-label="CI log lines">
            {shownLines.map((line, idx) => {
              const isVerified = verifiedLineIdx.has(idx);
              return (
                <div
                  key={idx}
                  className={`ln${isVerified ? " v" : ""}${isVerified && fresh ? " flash" : ""}`}
                >
                  <span>{idx + 1}</span>
                  <span className="g">{isVerified ? "✓" : ""}</span>
                  <span>{line || " "}</span>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="state-box">
            No checkpointed log for this run — nothing to re-verify here.
          </div>
        )}

        {hiddenLines > 0 ? (
          <div className="kv" style={{ marginTop: 6 }}>
            Showing the first {MAX_LOG_LINES} of {logLines.length} log lines.
          </div>
        ) : null}
        {runDetail.log_truncated ? (
          <div className="kv" style={{ marginTop: 6 }}>
            The stored log was truncated when the run was captured.
          </div>
        ) : null}

        {quotes.length > 0 ? (
          <div className="cites">
            {verified.map((q, i) => (
              <span key={`ok-${i}`} className="cite ok show">
                {q.source === "log"
                  ? `✓ verbatim match · ${q.quote.slice(0, 48)}${q.quote.length > 48 ? "…" : ""}`
                  : `✓ ${q.chunk_id ?? "runbook"}`}
              </span>
            ))}
            {rejected.map((q, i) => (
              <span key={`no-${i}`} className="cite no show" title={q.reason}>
                ✗ “{q.quote}” — {q.reason || "not verified"}
              </span>
            ))}
          </div>
        ) : cachedQuotes.length > 0 ? (
          <>
            <div className="cites">
              {cachedQuotes.map((q, i) => (
                <span key={`cached-${i}`} className="cite show" title="stored diagnosis, not re-verified">
                  {q.chunk_id ? `runbook · ${q.chunk_id}` : "log"} ·{" "}
                  {q.quote.slice(0, 56)}
                  {q.quote.length > 56 ? "…" : ""}
                </span>
              ))}
            </div>
            <div className="kv" style={{ marginTop: 8 }}>
              Stored with the run — no checkpointed log was kept, so these quotes cannot be
              re-verified here.
            </div>
          </>
        ) : (
          <div className="kv" style={{ marginTop: 12 }}>
            No citations recorded yet.
          </div>
        )}

        {runDetail.grounding && !runDetail.grounding.ok ? (
          <div className="kv" style={{ marginTop: 8 }}>
            Grounding failed closed: {runDetail.grounding.failed.length} quote(s) rejected,{" "}
            {runDetail.grounding.dropped.length} dropped.
          </div>
        ) : null}
      </div>
    </section>
  );
}

export function RunPatchCard({ runDetail, detailError, events, scrubberIndex }: CardProps) {
  const slice = useMemo(() => activeSlice(events, scrubberIndex), [events, scrubberIndex]);
  const dx = runDetail?.diagnosis ?? {};
  const groups = useMemo(() => buildDiffLines(dx.diff, dx.edits), [dx.diff, dx.edits]);

  if (detailError) {
    return <div className="state-box state-error">Failed to load run detail: {detailError}</div>;
  }
  if (!runDetail) {
    return <div className="state-box">Loading run details...</div>;
  }

  const edits = dx.edits ?? [];
  const totalChanged = groups.reduce((acc, g) => {
    const c = countChanges(g);
    return acc + c.added + c.removed;
  }, 0);
  const touchesTestsOrCi = edits.some((e) => isTestPath(e.path) || isCiPath(e.path));

  const verifyEv = lastNodeEvent(slice, "verify");
  const patchReasons = Array.isArray(verifyEv?.data.patch)
    ? (verifyEv?.data.patch as unknown[]).map((r) => String(r))
    : [];
  const patchOk = verifyEv ? String(verifyEv.data.kind ?? "") === "ok" : null;
  const suppressionRejected = patchReasons.some((r) => r.toLowerCase().includes("suppress"));

  return (
    <section className="card" aria-label="Proposed patch">
      <div className="hd">
        Proposed patch
        <span className="r">built by code from {"{path, old, new}"}</span>
      </div>
      <div className="body">
        {groups.length === 0 ? (
          <div className="state-box">No patch has been proposed for this run.</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {groups.map((group) => {
              const counts = countChanges(group);
              return (
                <div key={group.path} className="diff show">
                  <div className="diffhd">
                    {group.path}
                    <span className="p">+{counts.added}</span>
                    <span className="m">−{counts.removed}</span>
                  </div>
                  <pre>
                    {group.lines.map((ln, i) => (
                      <span
                        key={i}
                        className={`l${ln.kind === "add" ? " a" : ln.kind === "del" ? " d" : ln.kind === "hdr" ? " h" : ""}`}
                      >
                        {ln.text}
                      </span>
                    ))}
                  </pre>
                </div>
              );
            })}
          </div>
        )}

        <div className="checks">
          <span className={`chk${groups.length > 0 ? " on" : ""}`}>
            {groups.length} file{groups.length === 1 ? "" : "s"} · {totalChanged} line
            {totalChanged === 1 ? "" : "s"}
          </span>
          <span className={`chk${touchesTestsOrCi ? " bad" : " on"}`}>
            {touchesTestsOrCi ? "touches tests or CI files" : "no test or CI files"}
          </span>
          <span className={`chk${suppressionRejected ? " bad" : patchReasons.length > 0 ? "" : " on"}`}>
            {suppressionRejected ? "suppression rejected" : "no suppression"}
          </span>
          <span className={`chk${patchOk ? " on" : patchOk === false ? " bad" : ""}`}>
            {patchOk ? "applies cleanly" : patchOk === false ? "patch guard rejected" : "not verified yet"}
          </span>
        </div>

        {patchReasons.length > 0 ? (
          <div className="kv" style={{ marginTop: 8 }}>
            {patchReasons.join("; ")}
          </div>
        ) : null}
      </div>
    </section>
  );
}

interface GateProps extends CardProps {
  writeEnabled: boolean;
  onResumed: () => void;
}

export function RunGateCard({
  runDetail,
  detailError,
  events,
  scrubberIndex,
  writeEnabled,
  onResumed,
}: GateProps) {
  const [audit, setAudit] = useState<AuditResponse | null>(null);
  const [auditError, setAuditError] = useState<string | null>(null);
  const [auditLoading, setAuditLoading] = useState(false);
  const [resumeBusy, setResumeBusy] = useState(false);
  const [resumeMsg, setResumeMsg] = useState<string | null>(null);
  const [resumeError, setResumeError] = useState<string | null>(null);

  const slice = useMemo(() => activeSlice(events, scrubberIndex), [events, scrubberIndex]);

  if (detailError) {
    return <div className="state-box state-error">Failed to load run detail: {detailError}</div>;
  }
  if (!runDetail) {
    return <div className="state-box">Loading run details...</div>;
  }

  const policyEv = lastNodeEvent(slice, "policy");
  const retrieveEv = lastNodeEvent(slice, "retrieve");
  const ciEv = lastNodeEvent(slice, "await_ci");
  const approvalEv = lastNodeEvent(slice, "approval");

  const retrieveMatch = /top score ([0-9.]+)/i.exec(String(retrieveEv?.data.detail ?? ""));
  const dxConfidence =
    typeof runDetail.diagnosis?.confidence === "number" ? runDetail.diagnosis.confidence : null;
  const score = dxConfidence ?? (retrieveMatch ? Number.parseFloat(retrieveMatch[1]) : null);
  const meterWidth = score === null ? 0 : Math.max(0, Math.min(100, Math.round(score * 100)));

  const policyReason = policyEv
    ? String(policyEv.data.detail ?? "")
    : "waiting for a verified diagnosis";
  const policyDecision = policyEv ? String(policyEv.data.kind ?? "").toUpperCase() : "";

  const awaitingApproval = runDetail.status === "AWAITING_APPROVAL";
  const canResume = awaitingApproval && writeEnabled && !resumeBusy;

  const decisionCopy = awaitingApproval
    ? "Review the evidence and the patch, then decide. Nothing is written without you."
    : approvalEv
      ? String(approvalEv.data.detail ?? "")
      : runDetail.status === "REJECTED"
        ? "Rejected — nothing was written."
        : "Aegis pauses here when a patch needs a human.";

  const ciLabel = ciEv
    ? `${String(ciEv.data.kind ?? "")} — ${String(ciEv.data.detail ?? "")}`
    : runDetail.status === "AWAITING_CI"
      ? "CI running…"
      : "";

  const handleVerifyAudit = async () => {
    setAuditLoading(true);
    setAuditError(null);
    try {
      setAudit(await getRunAudit(runDetail.thread_id));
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
      setResumeMsg(`Resumed — ${res.approved ? "approved" : "rejected"}`);
      onResumed();
    } catch (err: unknown) {
      setResumeError(err instanceof Error ? err.message : String(err));
    } finally {
      setResumeBusy(false);
    }
  };

  const auditHead = runDetail.audit_head || audit?.head_hash || "";

  return (
    <section className="card" aria-label="Policy gate, decision, PR and audit">
      <div className="gate">
        <div>
          <h4>Policy</h4>
          <div className="big">{score !== null ? score.toFixed(2) : "—"}</div>
          <div className="meter">
            <i style={{ width: `${meterWidth}%` }} />
          </div>
          <div className="kv">
            {policyDecision ? <b>{policyDecision} · </b> : null}
            {policyReason}
          </div>
        </div>

        <div>
          <h4>Your decision</h4>
          <div className="kv">{decisionCopy}</div>
          <div className="btns">
            <button
              type="button"
              className={`gate-btn${canResume ? " go" : ""}`}
              disabled={!canResume}
              title={
                !writeEnabled
                  ? "Writes are disabled (AEGIS_ALLOW_WRITE != 1)"
                  : !awaitingApproval
                    ? "This run is not awaiting approval"
                    : "Approve and open the PR"
              }
              onClick={() => handleResume(true)}
            >
              Approve &amp; open PR
            </button>
            <button
              type="button"
              className={`gate-btn${canResume ? " rej" : ""}`}
              disabled={!canResume}
              title={
                !writeEnabled
                  ? "Writes are disabled (AEGIS_ALLOW_WRITE != 1)"
                  : !awaitingApproval
                    ? "This run is not awaiting approval"
                    : "Reject the proposed patch"
              }
              onClick={() => handleResume(false)}
            >
              Reject
            </button>
          </div>
          {!writeEnabled ? (
            <div className="badges" style={{ marginTop: 8 }}>
              <span className="badge badge-warn">Dry run · writes disabled</span>
            </div>
          ) : null}
          {resumeMsg ? (
            <div className="badges" style={{ marginTop: 8 }}>
              <span className="badge badge-ok">{resumeMsg}</span>
            </div>
          ) : null}
          {resumeError ? (
            <div className="badges" style={{ marginTop: 8 }}>
              <span className="badge badge-danger">{resumeError}</span>
            </div>
          ) : null}
        </div>

        <div>
          <h4>Pull request &amp; CI</h4>
          {runDetail.pr_url ? (
            <div className="kv">
              <a href={runDetail.pr_url} target="_blank" rel="noreferrer">
                PR opened ↗
              </a>
              {runDetail.pr_branch ? (
                <>
                  {" "}
                  · <span className="mono">{runDetail.pr_branch}</span>
                </>
              ) : null}
            </div>
          ) : (
            <div className="kv">Not opened.</div>
          )}
          <div className="kv" style={{ marginTop: 4 }}>
            {ciLabel || "CI not started."}
          </div>
        </div>

        <div>
          <h4>Audit chain</h4>
          <div className={`hash${auditHead ? " on" : ""}`}>{auditHead || "pending"}</div>
          <div className="kv" style={{ marginTop: 6 }}>
            {audit ? (
              <>
                <b style={{ color: audit.valid ? "var(--ok)" : "var(--bad)" }}>
                  {audit.valid ? "chain valid" : "chain broken"}
                </b>{" "}
                · {audit.entries.length} {audit.entries.length === 1 ? "entry" : "entries"}
              </>
            ) : (
              "verify the hash chain against the stored entries"
            )}
          </div>
          <div className="btns">
            <button
              type="button"
              className="ghost"
              disabled={auditLoading}
              onClick={handleVerifyAudit}
            >
              {auditLoading ? "Verifying…" : "Verify chain"}
            </button>
          </div>
          {auditError ? (
            <div className="badges" style={{ marginTop: 8 }}>
              <span className="badge badge-danger">{auditError}</span>
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
