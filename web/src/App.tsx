import { useEffect, useState } from "react";
import { getHealth, type HealthResponse, type TabId } from "./api";
import { TopBar } from "./components/TopBar";
import { EvalsPage } from "./pages/EvalsPage";
import { InboxPage } from "./pages/InboxPage";
import { RunPage } from "./pages/RunPage";
import { SecurityLabPage } from "./pages/SecurityLabPage";

const FUTURE_LANES = [
  "Dependency bumps",
  "Flaky-test quarantine",
  "On-call summaries",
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
        {activeTab === "run" ? (
          <RunPage writeEnabled={health?.write_enabled ?? false} />
        ) : (
          <div className="page-pad">
            {activeTab === "evals" ? <EvalsPage /> : null}
            {activeTab === "inbox" ? (
              <InboxPage writeEnabled={health?.write_enabled ?? false} />
            ) : null}
            {activeTab === "security" ? <SecurityLabPage /> : null}
          </div>
        )}
      </main>
      <footer className="foot" aria-label="Agent roadmap">
        <span>Roadmap</span>
        <span className="rm live">CI fixer · live</span>
        {FUTURE_LANES.map((lane) => (
          <span key={lane} className="rm">
            {lane}
          </span>
        ))}
      </footer>
    </div>
  );
}
