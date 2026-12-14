import { useState } from "react";
import { useStudioStore } from "../stores/studioStore";

export function ConsoleViewer() {
  const logs = useStudioStore(s => s.consoleLogs);
  const [role, setRole] = useState("all");
  const [stream, setStream] = useState("all");
  const filtered = logs.filter(line => (role === "all" || line.role === role) && (stream === "all" || line.stream === stream));
  return <section className="console" aria-label="Console viewer">
    <h2>Console</h2>
    <div className="toolbar">
      <label>Console role<select value={role} onChange={e => setRole(e.target.value)}>
        {["all", "model", "controller", "recorder", "eval"].map(r => <option key={r}>{r}</option>)}
      </select></label>
      <label>Console stream<select value={stream} onChange={e => setStream(e.target.value)}>
        {["all", "stdout", "stderr"].map(s => <option key={s}>{s}</option>)}
      </select></label>
      <button onClick={() => useStudioStore.setState({ consoleLogs: [] })}>Clear console</button>
      <small>Last 500 lines</small>
    </div>
    <div role="log" aria-live="polite" className="font-mono">
      {filtered.length ? filtered.map((entry, i) => <p key={i} data-stream={entry.stream}>[{entry.job_id} / {entry.role} / {entry.stream}] {entry.line}</p>) : <p>Waiting for job output…</p>}
    </div>
  </section>;
}
