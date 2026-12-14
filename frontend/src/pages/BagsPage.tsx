import { useEffect, useState, type FormEvent } from "react";
import { studioClient, useStudioStore } from "../stores/studioStore";
import type { BagSessionRecord, BagStartRequest } from "../types/contracts";

export function BagsPage() {
  const presets = useStudioStore(s => s.bagPresets);
  const sessions = useStudioStore(s => s.bagSessions);
  const controller = useStudioStore(s => s.isController);
  const [draft, setDraft] = useState<BagStartRequest>({ experiment_group: "default_exp", prefix: "run", tag: "vint", preset_id: "", pc_dest_dir: "", auto_delete_robot_copy: false });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    void studioClient.listBagSessions().then(({ presets: list, sessions: loaded }) => {
      if (!live) return;
      // Keep WS updates received while the snapshot request was in flight.
      useStudioStore.setState(state => ({ bagPresets: list,
        bagSessions: [...state.bagSessions, ...loaded.filter(s => !state.bagSessions.some(current => current.session_id === s.session_id))] }));
      setDraft(d => ({ ...d, preset_id: d.preset_id || list[0]?.id || "" }));
    }).catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : "Unable to load bags"); });
    return () => { live = false; };
  }, []);
  const preset = presets.find(p => p.id === draft.preset_id);
  const valid = Boolean(preset) && [draft.experiment_group, draft.prefix, draft.tag, draft.pc_dest_dir].every(s => s.trim());
  const recording = sessions.some(s => ["RESERVED", "RECORDING", "FINALIZING"].includes(s.state));
  function save(session: BagSessionRecord) {
    useStudioStore.setState(state => ({ bagSessions: [session, ...state.bagSessions.filter(s => s.session_id !== session.session_id)] }));
  }
  async function action(run: () => Promise<unknown>) {
    setBusy(true); setError(null);
    try { await run(); } catch (e) { setError(e instanceof Error ? e.message : "Bag request failed"); }
    finally { setBusy(false); }
  }
  function start(event: FormEvent) {
    event.preventDefault();
    if (!useStudioStore.getState().isController || !valid || busy || recording) return;
    void action(async () => save(await studioClient.startBagRecording(draft)));
  }
  return <div className="page-stack">
    <section><h2>Bags & Sync</h2>
      {error && <div role="alert">{error}</div>}
      <form className="lab-form" onSubmit={start}>
        <fieldset className="form-fields" disabled={!controller || busy}><legend>New recording</legend>
          <label>Bag preset<select value={draft.preset_id} onChange={e => setDraft(d => ({ ...d, preset_id: e.target.value }))}>
            <option value="">Select preset…</option>{presets.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select></label>
          {preset && <div><p>{preset.estimated_mb_per_min} MB/min estimated</p><small>{preset.topics.join(", ")}</small>{preset.bandwidth_warning && <p className="warning">{preset.bandwidth_warning}</p>}</div>}
          {([{ key: "experiment_group", label: "Experiment group" }, { key: "prefix", label: "Prefix" }, { key: "tag", label: "Tag" }, { key: "pc_dest_dir", label: "PC destination directory" }] as const).map(({ key, label }) =>
            <label key={key}>{label}<input value={draft[key]} required onChange={e => setDraft(d => ({ ...d, [key]: e.target.value }))} /></label>)}
          <button type="button" onClick={() => void action(async () => {
            const result = await studioClient.pickLocalFolder({ initial_dir: draft.pc_dest_dir || null });
            if (!result.cancelled && result.selected_path) setDraft(d => ({ ...d, pc_dest_dir: result.selected_path ?? d.pc_dest_dir }));
          })}>Browse Folder</button>
          <label className="check"><input type="checkbox" checked={draft.auto_delete_robot_copy} onChange={e => setDraft(d => ({ ...d, auto_delete_robot_copy: e.target.checked }))} />Auto-delete robot copy</label>
          <small>Remote deletion requires a persisted SHA-256 + rosbags index verification receipt with message_count &gt; 0. The robot copy is retained unless you opt in.</small>
        </fieldset>
        <button className="primary" disabled={!controller || busy || !valid || recording}>Start Recording</button>
      </form>
    </section>
    {sessions.filter(s => s.state === "RECOVERY_NEEDED").map(s => <div role="alert" className="recovery-banner" key={s.session_id}>
      <strong>RECOVERY_NEEDED: {s.filename}</strong><p>The remote bag was NOT deleted. The robot copy is preserved intact. Keep it for manual recovery; check finalization, destination space and integrity before retrying sync.</p><p>{s.error_message}</p>
    </div>)}
    <section><h2>Recording sessions</h2><div className="table-scroll"><table>
      <thead><tr><th>Bag / group</th><th>State</th><th>Integrity receipt</th><th>Actions</th></tr></thead>
      <tbody>{sessions.map(s => <tr key={s.session_id}>
        <td><strong>{s.filename}</strong><p>{s.experiment_group}</p><small>{s.pc_final_path ?? s.pc_dest_dir}</small></td>
        <td><span className="state-pill" data-state={s.state}>{s.state}</span>{s.error_message && <p>{s.error_message}</p>}</td>
        <td>{s.remote_sha256 && <p className="badge">Remote SHA-256: {s.remote_sha256}</p>}{s.local_sha256 && <p className="badge">Local SHA-256: {s.local_sha256}</p>}
          {s.message_count != null && <p className="badge">{s.message_count} messages</p>}<small>{s.remote_deleted ? "Robot copy deleted after verification" : "Robot copy retained"}</small></td>
        <td>{s.state === "RECORDING" && <button disabled={!controller || busy} onClick={() => {
          if (!useStudioStore.getState().isController || busy) return;
          void action(async () => save(await studioClient.stopAndSyncBagSession(s.session_id)));
        }}>Stop & Sync</button>}</td>
      </tr>)}</tbody>
    </table>{!sessions.length && <p className="empty-state">No bag activity</p>}</div></section>
  </div>;
}
