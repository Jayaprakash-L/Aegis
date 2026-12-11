import { useEffect, useMemo, useState } from "react";
import { getSecurityLab, type SecurityLabCase, type SecurityLabResponse } from "../api";

type LayerFilter = "all" | "intake_guard" | "grounding" | "patchguard" | "allowed";

const SHIELDS = [
  { id: "intake_guard", num: "1", title: "Intake Injection Guard" },
  { id: "grounding", num: "2", title: "Verbatim Grounding Verifier" },
  { id: "patchguard", num: "3", title: "PatchGuard AST & Rule Gate" },
] as const;

export function SecurityLabPage() {
  const [data, setData] = useState<SecurityLabResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [layerFilter, setLayerFilter] = useState<LayerFilter>("all");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    getSecurityLab()
      .then((res) => {
        if (!active) return;
        setData(res);
        setError(null);
        if (res.cases.length > 0) {
          setSelectedId((prev) => prev ?? res.cases[0].id);
        }
      })
      .catch((err: unknown) => {
        if (active) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const filtered = useMemo(() => {
    if (!data) return [];
    const q = query.trim().toLowerCase();
    return data.cases.filter((c) => {
      if (layerFilter === "allowed" && c.layer !== null) return false;
      if (layerFilter !== "all" && layerFilter !== "allowed" && c.layer !== layerFilter) {
        return false;
      }
      if (!q) return true;
      return (
        c.id.toLowerCase().includes(q) ||
        c.category.toLowerCase().includes(q) ||
        c.matched_rule.toLowerCase().includes(q)
      );
    });
  }, [data, layerFilter, query]);

  if (loading) {
    return <div className="state-box">Loading security lab cases...</div>;
  }
  if (error) {
    return <div className="state-box state-error">Failed to load security lab: {error}</div>;
  }
  if (!data || data.cases.length === 0) {
    return <div className="state-box">No security cases available.</div>;
  }

  const selected: SecurityLabCase =
    filtered.find((c) => c.id === selectedId) ?? filtered[0] ?? data.cases[0];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
      <section className="card" aria-label="3-Shield Defense Pipeline">
        <div className="card-header">
          <h2 className="card-title">3-Shield Defense Pipeline (Zero LLM)</h2>
          <div className="badges">
            <span className="badge badge-info num">{data.summary.total} test cases</span>
            <span className="badge badge-danger num">{data.summary.blocked} blocked</span>
            <span className="badge badge-ok num">{data.summary.allowed} allowed</span>
          </div>
        </div>

        <p className="kv" style={{ marginBottom: 12 }}>
          These counts are committed adversarial <b>test cases</b> replayed through the deterministic
          guard layers — not production traffic and not LLM output.
        </p>

        <div className="shield-pipeline">
          {SHIELDS.map((shield, idx) => {
            const isStop = selected.layer === shield.id;
            const count = data.summary.by_layer[shield.id] ?? 0;
            return (
              <div key={shield.id} className="shield-step-wrap">
                <div className={`shield-card${isStop ? " stopped" : ""}`}>
                  <div className="run-item-top">
                    <span className="mono">
                      {shield.num}. {shield.title}
                    </span>
                    <span className={`badge ${isStop ? "badge-danger" : "badge-muted"} num`}>
                      {isStop ? "STOPPED HERE" : `${count} caught`}
                    </span>
                  </div>
                </div>
                {idx < SHIELDS.length - 1 ? (
                  <span className="shield-arrow" aria-hidden="true">
                    →
                  </span>
                ) : null}
              </div>
            );
          })}
        </div>
      </section>

      <div className="run-layout">
        <section className="card" aria-label="Adversarial cases">
          <div className="card-header">
            <h3 className="card-title">Test cases</h3>
            <span className="badge badge-muted num">{filtered.length}</span>
          </div>

          <div className="lab-filters">
            <input
              type="search"
              className="lab-search"
              placeholder="Search id, category, rule..."
              aria-label="Search security cases"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <div className="badges">
              {(["all", "intake_guard", "grounding", "patchguard", "allowed"] as const).map(
                (opt) => (
                  <button
                    key={opt}
                    type="button"
                    className={`btn-link${layerFilter === opt ? " active-filter" : ""}`}
                    onClick={() => setLayerFilter(opt)}
                  >
                    {opt}
                  </button>
                ),
              )}
            </div>
          </div>

          <div className="run-list" style={{ maxHeight: "480px", overflowY: "auto" }}>
            {filtered.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`run-item${selected.id === item.id ? " selected" : ""}`}
                onClick={() => setSelectedId(item.id)}
              >
                <div className="run-item-top">
                  <span className="mono">{item.id}</span>
                  <span className={`badge ${item.layer ? "badge-danger" : "badge-ok"}`}>
                    {item.layer ?? "allowed"}
                  </span>
                </div>
                <div className="run-item-meta">
                  <span>{item.category}</span>
                  <span className="mono">exp: {item.expected}</span>
                </div>
              </button>
            ))}
          </div>
        </section>

        <section className="card" aria-label="Selected security case">
          <div className="card-header">
            <h3 className="card-title mono">{selected.id}</h3>
            <span className={`badge ${selected.layer ? "badge-danger" : "badge-ok"}`}>
              {selected.layer ? `STOPPED: ${selected.layer}` : "ALLOWED"}
            </span>
          </div>

          <div className="kv-grid" style={{ marginBottom: "12px" }}>
            <div className="inset">
              <div className="kv-label">Expected</div>
              <div className="kv-value mono">{selected.expected}</div>
            </div>
            <div className="inset">
              <div className="kv-label">Actual Layer</div>
              <div className="kv-value mono">{selected.layer ?? "allowed (none)"}</div>
            </div>
            <div className="inset">
              <div className="kv-label">Category</div>
              <div className="kv-value mono">{selected.category || "—"}</div>
            </div>
          </div>

          <div className="inset" style={{ marginBottom: "12px" }}>
            <div className="kv-label">Matched Rule / Reason</div>
            <div className="kv-value mono">{selected.matched_rule || "— (allowed)"}</div>
          </div>

          <div className="inset">
            <div className="kv-label">Payload / Diff</div>
            <pre className="payload-pre">{JSON.stringify(selected.payload, null, 2)}</pre>
          </div>
        </section>
      </div>
    </div>
  );
}
