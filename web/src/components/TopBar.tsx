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

export function TopBar({ activeTab, onSelectTab, health, healthError }: TopBarProps) {
  const llmLabel = health ? (health.llm_mode === "groq" ? "Live" : health.llm_mode) : "Unknown";
  const llmClass = health?.llm_mode === "groq" ? "badge-warn" : "badge-info";

  const writeLabel = health ? (health.write_enabled ? "Live write" : "Dry run") : "Unknown";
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
              API offline
            </span>
          ) : (
            <>
              <span className={`badge ${llmClass}`}>LLM: {llmLabel}</span>
              <span className={`badge ${writeClass}`}>Write: {writeLabel}</span>
            </>
          )}
        </div>
      </div>
    </header>
  );
}
