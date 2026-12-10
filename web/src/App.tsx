import { useEffect, useState } from "react";
import { getHealth, type HealthResponse, type TabId } from "./api";
import { TopBar } from "./components/TopBar";
import { EvalsPage } from "./pages/EvalsPage";
import { RunPage } from "./pages/RunPage";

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
          <div className="state-box">Inbox (approvals) — scheduled for next step.</div>
        ) : null}
        {activeTab === "security" ? (
          <div className="state-box">Security Lab — scheduled for next step.</div>
        ) : null}
      </main>
    </div>
  );
}
