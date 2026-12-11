import { useEffect, useState } from "react";
import { getHealth, type HealthResponse, type TabId } from "./api";
import { TopBar } from "./components/TopBar";
import { EvalsPage } from "./pages/EvalsPage";
import { InboxPage } from "./pages/InboxPage";
import { RunPage } from "./pages/RunPage";
import { SecurityLabPage } from "./pages/SecurityLabPage";

const FUTURE_LANES = [
  "Dependency-Bump",
  "Flaky-Test Quarantine",
  "On-Call Summariser",
] as const;

export function App() {
  const [activeTab, setActiveTab] = useState<TabId>("run");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    getHealth()
      .then((res) => {
        if (active) {
          setHealth(res);
          setHealthError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setHealthError(err instanceof Error ? err.message : String(err));
        }
      });
    return () => {
      active = false;
    };
  }, []);

  return (
    <div className="app-shell">
      <TopBar
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        health={health}
        healthError={healthError}
      />
      <main className="main-content">
        {activeTab === "run" ? <RunPage writeEnabled={health?.write_enabled ?? false} /> : null}
        {activeTab === "evals" ? <EvalsPage /> : null}
        {activeTab === "inbox" ? (
          <InboxPage writeEnabled={health?.write_enabled ?? false} />
        ) : null}
        {activeTab === "security" ? <SecurityLabPage /> : null}
      </main>
      <footer className="app-footer">
        <div className="roadmap-strip" aria-label="Agent roadmap">
          <span className="roadmap-label">Roadmap</span>
          <span className="lane lane-live">CI-Fixer Agent (Live)</span>
          {FUTURE_LANES.map((lane) => (
            <span key={lane} className="lane lane-future">
              {lane}
            </span>
          ))}
        </div>
      </footer>
    </div>
  );
}
