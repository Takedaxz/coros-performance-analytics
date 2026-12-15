"use client";

import { useEffect, useState } from "react";

interface ZeppStatus {
  provider: "direct" | "zeppbridge" | "terra";
  configured: boolean;
  connected: boolean;
  pending: boolean;
  last_sync_at: string | null;
}

export default function ZeppConnectionRow({ apiBase }: { apiBase: string }) {
  const [status, setStatus] = useState<ZeppStatus>();
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error: boolean }>();

  useEffect(() => {
    const controller = new AbortController();
    fetch(`${apiBase}/api/zepp/status`, { signal: controller.signal })
      .then((response) => {
        if (!response.ok) throw new Error("Could not load Zepp status.");
        return response.json();
      })
      .then(setStatus)
      .catch(() => {
        if (!controller.signal.aborted) {
          setFeedback({ text: "Could not load Zepp status.", error: true });
        }
      });
    return () => controller.abort();
  }, [apiBase]);

  async function run(action: "connect" | "sync") {
    setBusy(true);
    setFeedback(undefined);
    try {
      const response = await fetch(`${apiBase}/api/zepp/${action}`, {
        method: "POST",
        headers: { "X-COROS-Desktop": "1" },
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "Zepp request failed.");
      if (action === "connect") {
        window.location.assign(result.url);
        return;
      }
      const refreshed = await fetch(`${apiBase}/api/zepp/status`);
      if (!refreshed.ok) throw new Error("Zepp synced. Reload to update connection status.");
      setStatus(await refreshed.json());
      setFeedback({
        text: result.days > 0 ? `Synced ${result.days} days from Zepp.` : "Zepp has no recent readings.",
        error: false,
      });
    } catch (error) {
      setFeedback({
        text: error instanceof Error ? error.message : "Zepp request failed.",
        error: true,
      });
    } finally {
      setBusy(false);
    }
  }

  const viaTerra = status?.provider === "terra";
  const viaBridge = status?.provider === "zeppbridge";

  return (
    <div className="settings-connection-row" id="settings-zepp">
      <div className="settings-connection-main">
        <div className="settings-title-line">
          <h3>{viaTerra ? "Zepp via Terra" : viaBridge ? "ZeppBridge" : "Zepp"}</h3>
          <span className={`settings-state ${status?.connected ? "is-connected" : ""}`}>
            {status?.connected ? "Connected" : status?.pending ? "Sign-in pending" :
              status?.configured ? (viaTerra ? "Not connected" : "Ready to sync") :
                status ? "Setup required" : "Status unavailable"}
          </span>
        </div>
        <p>Fills gaps in COROS sleep, HRV, resting heart rate, steps, and active calories.</p>
        {status && !status.configured && (
          <p>Set your Zepp App Token, user ID, and region host on the server.</p>
        )}
        {status?.pending && <p>After signing in, select Sync Zepp to import your readings.</p>}
        {status?.last_sync_at && <p>Last synced {new Date(status.last_sync_at).toLocaleString()}</p>}
        {feedback && <p role="status" className={`settings-feedback ${feedback.error ? "is-error" : ""}`}>{feedback.text}</p>}
      </div>
      {status?.configured && (
        <div className="settings-actions">
          {viaTerra && !status.connected && (
            <button className="btn btn-primary btn-sm" onClick={() => run("connect")} disabled={busy}>
              Connect Zepp
            </button>
          )}
          {(!viaTerra || status.connected || status.pending) && (
            <button className="btn btn-secondary btn-sm" onClick={() => run("sync")} disabled={busy}>
              Sync Zepp
            </button>
          )}
        </div>
      )}
    </div>
  );
}
