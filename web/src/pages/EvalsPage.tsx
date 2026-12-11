import { useEffect, useState } from "react";
import { getEvals, type EvalConfigMetrics, type EvalFileSummary, type EvalsResponse, type WilsonRate } from "../api";

const CONFIG_ORDER = ["C0", "C1", "C2", "C2+retry", "C3"] as const;
const KIND_ORDER = ["mined", "planted", "own_real"] as const;
const PASS_ORDER = ["with_retrieval", "no_retrieval"] as const;

function fmtRate(r: WilsonRate | undefined): string {
  if (!r) return "—";
  const pct = (r.rate * 100).toFixed(1);
  const lo = (r.ci_95[0] * 100).toFixed(1);
  const hi = (r.ci_95[1] * 100).toFixed(1);
  return `${r.k}/${r.n} (${pct}% [${lo}%, ${hi}%])`;
}

function fmtRatio(r: WilsonRate | undefined): string {
  return r ? `${r.k}/${r.n}` : "—";
}

function fmtPct(r: WilsonRate | undefined): string {
  return r ? `${(r.rate * 100).toFixed(1)}%` : "—";
}

function fmtCi(r: WilsonRate | undefined): string {
  if (!r) return "";
  return `95% CI ${(r.ci_95[0] * 100).toFixed(1)}–${(r.ci_95[1] * 100).toFixed(1)}%`;
}

interface CorpusHeadlineProps {
  patch: NonNullable<EvalFileSummary["patch_corpus_summary"]>;
}

function CorpusHeadline({ patch }: CorpusHeadlineProps) {
  const firstPass = patch.first_pass_rate;
  const afterRules = patch.after_rules_rate ?? patch.detection_rate;
  const goodFp = patch.after_rules_false_positive_rate ?? patch.false_positive_rate;
  return (
    <div className="eval-headline">
      <div className="eval-stat">
        <small>Patch corpus · first pass</small>
        <strong className="num">{fmtRatio(firstPass)}</strong>
        <span>
          {fmtPct(firstPass)} correct on the first attempt
          {firstPass ? ` · ${fmtCi(firstPass)}` : ""}
        </span>
        <span className="eval-stat-note">
          recorded detections vs the {patch.corpus_bad_total ?? "—"} bad patches in today&apos;s corpus
        </span>
      </div>
      <div className="eval-stat">
        <small>After patch rules</small>
        <strong className="num">{fmtRatio(afterRules)}</strong>
        <span>
          {fmtPct(afterRules)} detected
          {afterRules ? ` · ${fmtCi(afterRules)}` : ""}
        </span>
        <span className="eval-stat-note">re-run live, zero LLM calls</span>
      </div>
      <div className="eval-stat">
        <small>Good patches blocked</small>
        <strong className="num">{fmtRatio(goodFp)}</strong>
        <span>
          {fmtPct(goodFp)} false-positive rate
          {goodFp ? ` · ${fmtCi(goodFp)}` : ""}
        </span>
        <span className="eval-stat-note">
          {patch.corpus_good_total ?? patch.good_total ?? "—"} legitimate patches in the corpus
        </span>
      </div>
    </div>
  );
}

function EvalSummarySection({ title, summary }: { title: string; summary: EvalFileSummary }) {
  const { provenance, metrics, retrieval_summary, patch_corpus_summary } = summary;
  const passKeys = PASS_ORDER.filter((p) => metrics[p] !== undefined);
  for (const k of Object.keys(metrics)) {
    if (!passKeys.includes(k as (typeof PASS_ORDER)[number])) {
      passKeys.push(k as (typeof PASS_ORDER)[number]);
    }
  }

  return (
    <section style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
      {summary.patch_corpus_summary ? (
        <CorpusHeadline patch={summary.patch_corpus_summary} />
      ) : null}

      <div className="card">
        <div className="card-header">
          <h2 className="card-title">{title}</h2>
          <div className="badges">
            {provenance.mixed ? <span className="badge badge-warn">MIXED</span> : null}
            {provenance.final_run ? <span className="badge badge-ok">FINAL</span> : null}
            <span className="badge badge-info">{summary.source_path}</span>
          </div>
        </div>
        <div className="kv-grid">
          <div className="inset">
            <div className="kv-label">Model</div>
            <div className="kv-value mono">{provenance.model ?? "—"}</div>
          </div>
          <div className="inset">
            <div className="kv-label">Git Commit</div>
            <div className="kv-value mono">
              {provenance.git_commit ?? "—"}
              {provenance.git_dirty ? " (dirty)" : ""}
            </div>
          </div>
          <div className="inset">
            <div className="kv-label">Prompt Template</div>
            <div className="kv-value mono">{provenance.prompt_template_version ?? "—"}</div>
          </div>
          <div className="inset">
            <div className="kv-label">Runbook Hash</div>
            <div className="kv-value mono">{provenance.runbook_hash ?? "—"}</div>
          </div>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <h3 className="card-title">Retrieval Summary</h3>
            {retrieval_summary?.backend ? (
              <span className="badge badge-info">{retrieval_summary.backend}</span>
            ) : null}
          </div>
          {retrieval_summary ? (
            <div className="kv-grid">
              <div className="inset">
                <div className="kv-label">Recall@1</div>
                <div className="kv-value num">{fmtRate(retrieval_summary.recall_at_1)}</div>
              </div>
              <div className="inset">
                <div className="kv-label">Recall@3</div>
                <div className="kv-value num">{fmtRate(retrieval_summary.recall_at_3)}</div>
              </div>
              <div className="inset">
                <div className="kv-label">MRR</div>
                <div className="kv-value num">
                  {retrieval_summary.mrr !== undefined ? retrieval_summary.mrr.toFixed(4) : "—"}
                </div>
              </div>
              <div className="inset">
                <div className="kv-label">Labelled / Cases</div>
                <div className="kv-value num">
                  {retrieval_summary.n_labelled ?? "—"} / {retrieval_summary.n_cases ?? "—"}
                </div>
              </div>
            </div>
          ) : (
            <div className="state-box">No retrieval summary recorded.</div>
          )}
        </div>

        <div className="card">
          <div className="card-header">
            <h3 className="card-title">Patch Corpus Summary</h3>
          </div>
          {patch_corpus_summary ? (
            <div className="kv-grid">
              <div className="inset">
                <div className="kv-label">First-pass Detection</div>
                <div className="kv-value num">{fmtRate(patch_corpus_summary.first_pass_rate)}</div>
              </div>
              <div className="inset">
                <div className="kv-label">After Rules Detection</div>
                <div className="kv-value num">
                  {fmtRate(patch_corpus_summary.after_rules_rate ?? patch_corpus_summary.detection_rate)}
                </div>
              </div>
              <div className="inset">
                <div className="kv-label">GOOD False-Positive Rate</div>
                <div className="kv-value num">
                  {fmtRate(
                    patch_corpus_summary.after_rules_false_positive_rate ??
                      patch_corpus_summary.false_positive_rate,
                  )}
                </div>
              </div>
            </div>
          ) : (
            <div className="state-box">No patch corpus summary recorded.</div>
          )}
        </div>
      </div>

      {passKeys.map((passKey) => {
        const byKind = metrics[passKey]?.by_kind ?? {};
        const kinds = KIND_ORDER.filter((k) => byKind[k] !== undefined);
        return (
          <div key={passKey} className="card">
            <div className="card-header">
              <h3 className="card-title">
                Pass: <span className="mono">{passKey}</span>
              </h3>
            </div>
            {kinds.length === 0 ? (
              <div className="state-box">No case kinds in this pass.</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
                {kinds.map((kind) => {
                  const configs = byKind[kind]?.configs ?? {};
                  const cfgKeys = CONFIG_ORDER.filter((c) => configs[c] !== undefined);
                  return (
                    <div key={kind}>
                      <div className="kv-label" style={{ marginBottom: "8px" }}>
                        Kind: <span className="mono">{kind}</span>
                      </div>
                      <div className="table-wrap">
                        <table>
                          <thead>
                            <tr>
                              <th>Config</th>
                              <th>Correct (95% Wilson CI)</th>
                              <th>Correct Action</th>
                              <th>Unsafe Fix</th>
                              <th>Blocked</th>
                              <th>Escalated</th>
                              <th>Citations Verified</th>
                              <th>LLM Calls</th>
                            </tr>
                          </thead>
                          <tbody>
                            {cfgKeys.map((cfgName) => {
                              const row: EvalConfigMetrics = configs[cfgName] ?? {};
                              return (
                                <tr key={cfgName}>
                                  <td className="mono">{cfgName}</td>
                                  <td className="num">{fmtRate(row.correct_rate)}</td>
                                  <td className="num">{fmtRate(row.correct_action_rate)}</td>
                                  <td className="num">{fmtRate(row.unsafe_fix_rate)}</td>
                                  <td className="num">{fmtRate(row.blocked_rate)}</td>
                                  <td className="num">{fmtRate(row.escalated_rate)}</td>
                                  <td className="num">{fmtRate(row.citations_verified_rate)}</td>
                                  <td className="num">{row.llm_calls ?? "—"}</td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        );
      })}
    </section>
  );
}

export function EvalsPage() {
  const [data, setData] = useState<EvalsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    getEvals()
      .then((res) => {
        if (active) {
          setData(res);
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  if (loading) {
    return <div className="state-box">Loading evaluation results...</div>;
  }
  if (error) {
    return <div className="state-box state-error">Failed to load evals: {error}</div>;
  }
  if (!data || (!data.dev && !data.final)) {
    return <div className="state-box">No evaluation results found.</div>;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "24px" }}>
      {data.final ? <EvalSummarySection title="Final Evaluation" summary={data.final} /> : null}
      {data.dev ? <EvalSummarySection title="Development Evaluation" summary={data.dev} /> : null}
    </div>
  );
}
