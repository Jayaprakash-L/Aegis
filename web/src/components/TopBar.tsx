import type { HealthResponse, TabId } from "../api";

interface TopBarProps {
  activeTab: TabId;
  onSelectTab: (tab: TabId) => void;
  health: HealthResponse | null;
  healthError: string | null;
}

const TABS: ReadonlyArray<{ id: TabId; label: string }> = [
  { id: "run", label: "Run" },
  { id: "inbox", label: "Inbox" },
  { id: "security", label: "Security Lab" },
  { id: "evals", label: "Evals" },
];

const FUTURE_LANES = [
  "Dependency-Bump",
  "Flaky-Test Quarantine",
  "On-Call Summariser",
] as const;

export function TopBar({ activeTab, onSelectTab, health, healthError }: TopBarProps) {
  const llmLabel = health ? (health.llm_mode === "groq" ? "LIVE" : health.llm_mode.toUpperCase()) : "UNKNOWN";
  const llmClass = health?.llm_mode === "groq" ? "badge-warn" : "badge-info";

  const writeLabel = health ? (health.write_enabled ? "LIVE-WRITE" : "DRY-RUN") : "UNKNOWN";
  const writeClass = health?.write_enabled ? "badge-danger" : "badge-ok";

  return (
    <header className="topbar">
      <div className="topbar-row">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            AE
          </span>
          <span>Aegis</span>
        </div>

        <nav className="nav-tabs" aria-label="Primary navigation">
          {TABS.map((tab) => (
            <button
              key={tab.id}
              type="button"
              className={`nav-tab${activeTab === tab.id ? " active" : ""}`}
              aria-current={activeTab === tab.id ? "page" : undefined}
              onClick={() => onSelectTab(tab.id)}
            >
              {tab.label}
            </button>
          ))}
        </nav>

        <div className="badges">
          {healthError ? (
            <span className="badge badge-danger" title={healthError}>
              API OFFLINE
            </span>
          ) : (
            <>
              <span className={`badge ${llmClass}`}>LLM: {llmLabel}</span>
              <span className={`badge ${writeClass}`}>WRITE: {writeLabel}</span>
            </>
          )}
        </div>
      </div>

      <div className="roadmap-strip" aria-label="Agent roadmap">
        <span className="roadmap-label">Roadmap</span>
        <span className="lane lane-live">CI-Fixer Agent (LIVE)</span>
        {FUTURE_LANES.map((lane) => (
          <span key={lane} className="lane lane-future">
            {lane}
          </span>
        ))}
      </div>
    </header>
  );
}
