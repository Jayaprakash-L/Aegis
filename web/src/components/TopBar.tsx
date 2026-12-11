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
  { id: "security", label: "Security lab" },
  { id: "evals", label: "Evals" },
];

export function TopBar({ activeTab, onSelectTab, health, healthError }: TopBarProps) {
  const llmLabel = health
    ? health.llm_mode === "groq" || health.llm_mode === "live"
      ? "LLM live"
      : `LLM ${health.llm_mode}`
    : "LLM unknown";
  const llmChipClass = health?.llm_mode === "groq" || health?.llm_mode === "live" ? "chip warn" : "chip";

  const writeLabel = health
    ? health.write_enabled
      ? "Writes: allow-listed repo only"
      : "Writes: dry-run"
    : "Writes: unknown";
  const writeChipClass = health?.write_enabled ? "chip warn" : "chip";

  return (
    <header className="topbar">
      <div className="brand">
        <div className="brand-logo" aria-hidden="true">
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="#06101f"
            strokeWidth="2.6"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z" />
            <path d="M8.5 12.5l2.5 2.5 4.5-5" />
          </svg>
        </div>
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

      <div className="topbar-chips">
        {healthError ? (
          <span className="chip bad" title={healthError}>
            <i />
            API offline
          </span>
        ) : (
          <>
            <span className={llmChipClass}>
              <i />
              {llmLabel}
            </span>
            <span className={writeChipClass}>
              <i />
              {writeLabel}
            </span>
          </>
        )}
      </div>
    </header>
  );
}
