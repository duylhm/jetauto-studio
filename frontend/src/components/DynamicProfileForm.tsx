import { useId, useState, type FormEvent } from "react";
import { WIDGET_VOCABULARY_V1, ROBOT_DISK_BLOCK_MB, ROBOT_MEM_AVAILABLE_MIN_MB } from "../types/contracts";
import type { CaptureGoalResponse, DynamicOptionsResponse, ProfileDefinition, ProfileLaunchRequest, ProfileParameterSpec, SafetyState } from "../types/contracts";

export type ProfileFormValues = Omit<ProfileLaunchRequest, "client_id" | "control_lease_id">;
export type DynamicOptions = Record<string, DynamicOptionsResponse["options"]>;
interface Props {
  profile: ProfileDefinition;
  dynamicOptions: DynamicOptions;
  onLaunch: (values: ProfileFormValues) => void | Promise<void>;
  onCaptureGoal: (parameter: ProfileParameterSpec, value: string) => void | Promise<CaptureGoalResponse | void>;
  onBrowseFolder?: () => Promise<string | null>;
  isController?: boolean;
  safetyState?: SafetyState;
  memAvailableMib?: number | null;
  diskFreeMib?: number | null;
  disabled?: boolean;
}

export function DynamicProfileForm({ profile, dynamicOptions, onLaunch, onCaptureGoal, onBrowseFolder,
  isController = false, safetyState = "DISARMED", memAvailableMib, diskFreeMib, disabled = false }: Props) {
  const id = useId();
  const [values, setValues] = useState<Record<string, string | number | boolean>>(() => Object.fromEntries(profile.parameters.map(p => [p.key, p.default])));
  const [previews, setPreviews] = useState<Record<string, string>>({});
  const [record, setRecord] = useState(profile.recording_policy === "required");
  const [group, setGroup] = useState("default_exp");
  const [prefix, setPrefix] = useState("run");
  const [tag, setTag] = useState("vint");
  const [destination, setDestination] = useState("");
  const [autoDelete, setAutoDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const unsupported = profile.parameters.filter(p => !WIDGET_VOCABULARY_V1.some(w => w === p.widget));
  const recording = profile.recording_policy === "required" || (profile.recording_policy !== "none" && record);
  const allowed = isController && safetyState === "DISARMED" && !disabled;
  const resourcesReady = typeof memAvailableMib === "number" && Number.isFinite(memAvailableMib) && memAvailableMib >= ROBOT_MEM_AVAILABLE_MIN_MB
    && typeof diskFreeMib === "number" && Number.isFinite(diskFreeMib) && diskFreeMib >= ROBOT_DISK_BLOCK_MB;
  function options(p: ProfileParameterSpec) { return p.widget === "select_dynamic" ? dynamicOptions[p.source ?? ""] ?? [] : p.options ?? []; }
  function valid(p: ProfileParameterSpec) {
    const value = values[p.key];
    if (p.required && (value === undefined || String(value).trim() === "")) return false;
    if (p.widget === "number" || p.widget === "integer") {
      if (String(value).trim() === "") return !p.required;
      const n = Number(value);
      return Number.isFinite(n) && (p.widget !== "integer" || Number.isInteger(n)) && (p.min == null || n >= p.min) && (p.max == null || n <= p.max);
    }
    if (p.widget === "select" || p.widget === "select_dynamic") return options(p).some(o => String(o.value) === String(value));
    if (p.allowed_extensions?.length && String(value).trim()) return p.allowed_extensions.some(ext => String(value).toLowerCase().endsWith(ext.toLowerCase()));
    return true;
  }
  const validForm = unsupported.length === 0 && profile.parameters.every(valid)
    && (!recording || [group, prefix, tag, destination].every(s => s.trim()));
  function change(key: string, value: string | number | boolean) { setValues(v => ({ ...v, [key]: value })); }
  async function action(run: () => void | Promise<unknown>) {
    setBusy(true); setError(null);
    try { await run(); } catch (e) { setError(e instanceof Error ? e.message : "Request failed"); }
    finally { setBusy(false); }
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!allowed || !resourcesReady || !validForm || busy) return;
    const parameters = Object.fromEntries(profile.parameters.map(p => {
      const value = values[p.key];
      if (p.widget === "integer" || p.widget === "number") return [p.key, String(value).trim() === "" ? "" : Number(value)];
      if (p.widget === "select" || p.widget === "select_dynamic") return [p.key, options(p).find(o => String(o.value) === String(value))?.value ?? value];
      return [p.key, value];
    }));
    void action(() => onLaunch({ parameters, record_bag: recording, ...(recording && {
      bag_experiment_group: group, bag_prefix: prefix, bag_tag: tag, pc_dest_dir: destination, auto_delete_robot_copy: autoDelete,
    }) }));
  }
  return <form className="lab-form" onSubmit={submit} noValidate>
    {unsupported.map(p => <div role="alert" key={p.key}>Unsupported widget: {p.widget}</div>)}
    {error && <div role="alert">{error}</div>}
    <fieldset className="form-fields" disabled={!allowed || busy}>
      <legend>Profile parameters</legend>
      {profile.parameters.filter(p => WIDGET_VOCABULARY_V1.some(w => w === p.widget)).map(p => {
        const fieldId = `${id}-${p.key}`;
        return <div className="parameter" key={p.key}>
          <label htmlFor={fieldId}>{p.label}</label>
          {p.widget === "boolean" ? <input id={fieldId} type="checkbox" checked={Boolean(values[p.key])} onChange={e => change(p.key, e.target.checked)} />
            : p.widget === "select" || p.widget === "select_dynamic" ? <select id={fieldId} value={String(values[p.key])} aria-invalid={!valid(p)} required={p.required} onChange={e => change(p.key, e.target.value)}>
              <option value="">Select…</option>{options(p).map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select> : <input id={fieldId} type={p.widget === "integer" || p.widget === "number" ? "number" : "text"}
              value={String(values[p.key])} required={p.required} min={p.min ?? undefined} max={p.max ?? undefined}
              step={p.widget === "integer" ? 1 : p.step ?? "any"} aria-invalid={!valid(p)}
              onChange={e => change(p.key, e.target.value)} />}
          {p.description && <small>{p.description}</small>}
          {!valid(p) && <small className="validation">{p.label}: required value, valid option or range {p.min ?? "−∞"} to {p.max ?? "∞"}{p.widget === "integer" ? " (integer)" : ""}.</small>}
          {p.widget === "robot_file" && p.action_button && <button type="button" onClick={() => void action(async () => {
            const captured = await onCaptureGoal(p, String(values[p.key]));
            if (captured) {
              change(p.key, captured.saved_robot_path);
              if (captured.preview_data_url?.startsWith("data:image/")) setPreviews(v => ({ ...v, [p.key]: captured.preview_data_url ?? "" }));
            }
          })}>{p.action_button.label ?? "Capture Goal"}</button>}
          {previews[p.key] && <img className="goal-preview" src={previews[p.key]} alt={`${p.label} preview`} />}
        </div>;
      })}
    </fieldset>
    {profile.recording_policy !== "none" && <fieldset className="form-fields" disabled={!allowed || busy}>
      <legend>Trial bag recording</legend>
      <label className="check"><input type="checkbox" checked={recording} disabled={profile.recording_policy === "required"} onChange={e => setRecord(e.target.checked)} />Record bag</label>
      {profile.recording_policy === "required" && <p>Recording is required by this profile.</p>}
      {recording && <>
        <label>Bag experiment group<input value={group} onChange={e => setGroup(e.target.value)} required /></label>
        <label>Bag prefix<input value={prefix} onChange={e => setPrefix(e.target.value)} required /></label>
        <label>Bag tag<input value={tag} onChange={e => setTag(e.target.value)} required /></label>
        <label>PC destination directory<input value={destination} onChange={e => setDestination(e.target.value)} required /></label>
        {onBrowseFolder && <button type="button" onClick={() => void action(async () => { const path = await onBrowseFolder(); if (path) setDestination(path); })}>Browse Folder</button>}
        <label className="check"><input type="checkbox" checked={autoDelete} onChange={e => setAutoDelete(e.target.checked)} />Auto-delete robot copy</label>
        <small>Remote deletion requires a persisted SHA-256 + rosbags index verification receipt.</small>
      </>}
    </fieldset>}
    {!allowed && <p>Controller ownership and DISARMED state are required to launch.</p>}
    {!resourcesReady && <p>Launch requires MemAvailable ≥ 900 MiB and robot disk ≥ 1536 MiB; unknown resources block launch.</p>}
    <button className="primary" disabled={!allowed || !resourcesReady || !validForm || busy}>Launch</button>
  </form>;
}
