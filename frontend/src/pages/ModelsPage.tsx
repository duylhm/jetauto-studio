import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { DynamicProfileForm, type DynamicOptions, type ProfileFormValues } from "../components/DynamicProfileForm";
import { studioClient, useStudioStore } from "../stores/studioStore";
import type { ProfileDefinition, ProfileSummary, RobotParamsResponse, WeightUploadResponse } from "../types/contracts";

function RobotParams() {
  const id = useId();
  const safety = useStudioStore(s => s.safetyState);
  const controller = useStudioStore(s => s.isController);
  const [params, setParams] = useState<RobotParamsResponse | null>(null);
  const [draft, setDraft] = useState({ max_v: "", max_w: "", frame_rate: "" });
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let live = true;
    setParams(null);
    setError(null);
    void studioClient.getRobotParams().then(p => { if (live) { setParams(p); setDraft({ max_v: String(p.max_v), max_w: String(p.max_w), frame_rate: String(p.frame_rate) }); } })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : "Unable to read robot parameters"); });
    return () => { live = false; };
  }, [safety]);
  const editable = safety === "DISARMED" && controller && params?.editable === true;
  const body = { max_v: Number(draft.max_v), max_w: Number(draft.max_w), frame_rate: Number(draft.frame_rate) };
  const valid = body.max_v >= 0.05 && body.max_v <= 0.22 && body.max_w >= 0.10 && body.max_w <= 0.55 && body.frame_rate >= 1 && body.frame_rate <= 10;
  async function save(event: FormEvent) {
    event.preventDefault();
    const current = useStudioStore.getState();
    if (!editable || !valid || busy || !current.isController || current.safetyState !== "DISARMED") return;
    setBusy(true); setError(null);
    try { setParams(await studioClient.updateRobotParams(body)); }
    catch (e) { setError(e instanceof Error ? e.message : "Update failed"); }
    finally { setBusy(false); }
  }
  return <section><h2>Robot Params</h2><form className="lab-form" onSubmit={save}>
    {error && <div role="alert">{error}</div>}
    <fieldset className="form-fields" disabled={!editable || busy}>
      <legend>Verified motion envelope</legend>
      {([{ key: "max_v", label: "max_v (m/s)", min: 0.05, max: 0.22 }, { key: "max_w", label: "max_w (rad/s)", min: 0.10, max: 0.55 },
        { key: "frame_rate", label: "frame_rate (Hz)", min: 1, max: 10 }] as const).map(({ key, label, min, max }) =>
        <div className="parameter" key={key}><label htmlFor={`${id}-${key}`}>{label}</label><input id={`${id}-${key}`} aria-describedby={`${id}-${key}-range`} type="number" step="any" required min={min} max={max} value={draft[key]} onChange={e => setDraft(d => ({ ...d, [key]: e.target.value }))} /><small id={`${id}-${key}-range`}>{min}–{max}</small></div>)}
    </fieldset>
    {!editable && <p>Read-only. Controller ownership and DISARMED state are required.</p>}
    {params && <small>Config revision {params.config_revision}</small>}
    <button disabled={!editable || !valid || busy}>Save Robot Params</button>
  </form></section>;
}

export function ModelsPage() {
  const controller = useStudioStore(s => s.isController);
  const safety = useStudioStore(s => s.safetyState);
  const health = useStudioStore(s => s.robotHealth);
  const wsConnected = useStudioStore(s => s.wsConnected);
  const lease = useStudioStore(s => s.controlLeaseId);
  const trial = useStudioStore(s => s.activeTrial);
  const [summaries, setSummaries] = useState<ProfileSummary[]>([]);
  const [selected, setSelected] = useState("");
  const [profile, setProfile] = useState<ProfileDefinition | null>(null);
  const [options, setOptions] = useState<DynamicOptions>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [weight, setWeight] = useState<File | null>(null);
  const [modelKey, setModelKey] = useState("");
  const [receipt, setReceipt] = useState<WeightUploadResponse | null>(null);
  const loadVersion = useRef(0);
  useEffect(() => {
    let live = true;
    void studioClient.listProfiles().then(({ profiles }) => { if (live) { setSummaries(profiles); setSelected(profiles[0]?.id ?? ""); } })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : "Profile list failed"); });
    return () => { live = false; };
  }, []);
  useEffect(() => {
    const version = ++loadVersion.current;
    setProfile(null); setOptions({}); setReceipt(null);
    if (!selected) return;
    void (async () => {
      try {
        const definition = await studioClient.getProfile(selected);
        const sources = [...new Set(definition.parameters.filter(p => p.widget === "select_dynamic").map(p => p.source).filter((s): s is string => Boolean(s)))];
        const resolved = await Promise.all(sources.map(source => studioClient.getProfileDynamicOptions(source)));
        if (version === loadVersion.current) { setOptions(Object.fromEntries(resolved.map(o => [o.source, o.options]))); setProfile(definition); }
      } catch (e) { if (version === loadVersion.current) setError(e instanceof Error ? e.message : "Profile loading failed"); }
    })();
    return () => { ++loadVersion.current; };
  }, [selected]);
  async function action(run: () => Promise<unknown>) {
    setBusy(true); setError(null);
    try { await run(); } catch (e) { setError(e instanceof Error ? e.message : "Request failed"); }
    finally { setBusy(false); }
  }
  async function launch(values: ProfileFormValues) {
    const state = useStudioStore.getState();
    if (!profile || !state.isController || !state.controlLeaseId || !state.wsConnected || state.safetyState !== "DISARMED" || state.activeTrial) throw new Error("Controller lease and DISARMED state required.");
    const h = state.robotHealth;
    if (!h?.connected || h.mem_available_mib == null || h.mem_available_mib < 900 || h.disk_free_mib == null || h.disk_free_mib < 1536) throw new Error("Robot resources are unavailable or below launch limits.");
    await studioClient.launchProfileTrial(profile.id, { ...values, client_id: state.clientId, control_lease_id: state.controlLeaseId });
    // Lifecycle visibility belongs to the generation-aware store, including REST stop retirement.
  }
  const uploadAllowed = controller && wsConnected && safety === "DISARMED";
  return <div className="workspace-grid lab-workspace">
    <section><h2>Models & Profiles</h2>
      {error && <div role="alert">{error}</div>}
      <div className="lab-form"><label>Profile<select value={selected} disabled={busy} onChange={e => setSelected(e.target.value)}>
        {!summaries.length && <option value="">No profiles available</option>}{summaries.map(p => <option key={p.id} value={p.id}>{p.name ?? p.id}</option>)}
      </select></label></div>
      {trial && <div className="trial-banner" role="status"><strong>Active trial: {trial.trial_id}</strong><p>{trial.runner_state} · {trial.message}</p>
        <button disabled={!controller || busy} onClick={() => void action(async () => { await studioClient.stopProfileTrial(trial.trial_id); })}>Stop Trial</button></div>}
      <form className="lab-form" onSubmit={e => {
        e.preventDefault();
        if (!profile || !weight || !uploadAllowed || busy || !/^[-\w]{1,64}$/.test(modelKey) || !/\.(pth|pt)$/i.test(weight.name)) return;
        void action(async () => {
          setReceipt(await studioClient.uploadProfileWeight(profile.id, { file: weight, model_key: modelKey, model_type: "vint" }));
          const sources = [...new Set(profile.parameters.filter(p => p.widget === "select_dynamic").map(p => p.source).filter((s): s is string => Boolean(s)))];
          const resolved = await Promise.all(sources.map(source => studioClient.getProfileDynamicOptions(source)));
          setOptions(Object.fromEntries(resolved.map(o => [o.source, o.options])));
        });
      }}>
        <fieldset className="form-fields" disabled={!uploadAllowed || busy || !profile}><legend>Model weights</legend>
          <label>Weight file<input type="file" accept=".pth,.pt" onChange={e => { setWeight(e.target.files?.[0] ?? null); setReceipt(null); }} /></label>
          <label>Model key<input value={modelKey} pattern="[a-zA-Z0-9_-]{1,64}" required onChange={e => setModelKey(e.target.value)} /></label>
        </fieldset>
        <button disabled={!uploadAllowed || busy || !profile || !weight || !/\.(pth|pt)$/i.test(weight.name) || !/^[-\w]{1,64}$/.test(modelKey)}>Upload weight</button>
        {busy && <div role="status"><progress aria-label="Weight upload and verification" />Working… upload and verification may take time.</div>}
        {receipt && <div className="receipt"><span className="badge">SHA-256: {receipt.sha256}</span><p>{receipt.robot_free_mib_after} MiB robot free after upload</p><p>{receipt.remote_path}</p></div>}
      </form>
      {profile && <DynamicProfileForm key={profile.id} profile={profile} dynamicOptions={options} onLaunch={launch}
        isController={controller && Boolean(lease) && wsConnected && Boolean(health?.connected)} safetyState={safety}
        memAvailableMib={health?.mem_available_mib} diskFreeMib={health?.disk_free_mib} disabled={busy || Boolean(trial)}
        onCaptureGoal={(_parameter, value) => studioClient.captureGoalImage({ filename: value.replace(/\\/g, "/").split("/").pop() || "goal.png" })}
        onBrowseFolder={async () => { const result = await studioClient.pickLocalFolder({}); return result.cancelled ? null : result.selected_path; }} />}
    </section>
    <RobotParams />
  </div>;
}
