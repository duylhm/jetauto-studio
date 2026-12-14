import { useEffect, useRef, useState, type FormEvent } from "react";
import { studioClient, useStudioStore } from "../stores/studioStore";
import type { EvalArtifactInfo, EvalCompareRequest, EvalExtractRequest, EvalJobDetail, EvalJobRecord } from "../types/contracts";

function ArtifactPreview({ jobId, artifact }: { jobId: string; artifact: EvalArtifactInfo }) {
  const [src, setSrc] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    let objectUrl: string | null = null;
    setSrc(null); setError(null);
    // Never use the server's URL as an img src: these endpoints require Bearer auth.
    void studioClient.getEvalArtifact(jobId, artifact.filename).then(blob => {
      if (!live) return;
      if (typeof URL.createObjectURL !== "function") { setError("Image preview unavailable in this browser."); return; }
      objectUrl = URL.createObjectURL(blob);
      setSrc(objectUrl);
    }).catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : "Artifact loading failed"); });
    return () => { live = false; if (objectUrl && typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(objectUrl); };
  }, [jobId, artifact.filename]);
  return <figure className="artifact"><figcaption>{artifact.filename} · {artifact.size_bytes} bytes</figcaption>
    {error ? <p role="alert">{error}</p> : src ? <img src={src} alt={artifact.filename} /> : <p>Loading preview…</p>}
  </figure>;
}

export function EvalPage() {
  const jobs = useStudioStore(s => s.evalJobs);
  const controller = useStudioStore(s => s.isController);
  const [compare, setCompare] = useState<EvalCompareRequest>({ ref_bag_path: "", vint_bag_path: "", goal_thresh: 0.5, speed: 0.85, generate_gif: true });
  const [extract, setExtract] = useState<EvalExtractRequest>({ input_dir: "", rate_hz: 4, max_pause_sec: 4, force: false });
  const [jobId, setJobId] = useState("");
  const [selectedId, setSelectedId] = useState("");
  const [loadRevision, setLoadRevision] = useState(0);
  const [detail, setDetail] = useState<EvalJobDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadVersion = useRef(0);
  const selectedStatus = jobs.find(j => j.job_id === selectedId);
  useEffect(() => {
    if (!selectedId) return;
    const version = ++loadVersion.current;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      try {
        const result = await studioClient.getEvalJob(selectedId);
        if (!live || version !== loadVersion.current) return;
        setDetail(result);
        if (result.job.state === "QUEUED" || result.job.state === "RUNNING") timer = setTimeout(() => void load(), 2000);
      } catch (e) { if (live && version === loadVersion.current) setError(e instanceof Error ? e.message : "Job loading failed"); }
    }
    void load();
    return () => { live = false; clearTimeout(timer); };
  }, [selectedId, selectedStatus, loadRevision]);
  function choose(id: string) { setJobId(id); setSelectedId(id); setDetail(null); setError(null); setLoadRevision(n => n + 1); }
  async function action(run: () => Promise<unknown>) {
    setBusy(true); setError(null);
    try { await run(); } catch (e) { setError(e instanceof Error ? e.message : "Evaluation request failed"); }
    finally { setBusy(false); }
  }
  function created(job: EvalJobRecord) {
    useStudioStore.setState(s => ({ evalJobs: [{ type: "eval.status", job_id: job.job_id, job_type: job.job_type, state: job.state, message: job.error_message ?? "", stamp_ms: Date.now() }, ...s.evalJobs.filter(j => j.job_id !== job.job_id)] }));
    choose(job.job_id);
  }
  const compareValid = compare.ref_bag_path.trim() && compare.vint_bag_path.trim() && Number.isFinite(compare.goal_thresh) && Number(compare.goal_thresh) > 0 && Number.isFinite(compare.speed) && Number(compare.speed) > 0;
  const extractValid = extract.input_dir.trim() && Number.isFinite(extract.rate_hz) && Number(extract.rate_hz) > 0 && Number.isFinite(extract.max_pause_sec) && Number(extract.max_pause_sec) >= 0;
  function submitCompare(e: FormEvent) {
    e.preventDefault(); if (!useStudioStore.getState().isController || busy || !compareValid) return;
    void action(async () => created(await studioClient.startEvalCompare(compare)));
  }
  function submitExtract(e: FormEvent) {
    e.preventDefault(); if (!useStudioStore.getState().isController || busy || !extractValid) return;
    void action(async () => created(await studioClient.startEvalExtract(extract)));
  }
  return <div className="page-stack">
    {error && <div role="alert">{error}</div>}
    <div className="workspace-grid eval-forms">
      <section><h2>Compare Reference vs ViNT</h2><form className="lab-form" onSubmit={submitCompare}>
        <fieldset className="form-fields" disabled={!controller || busy}><legend>Compare inputs</legend>
          <label>Reference bag path<input required value={compare.ref_bag_path} onChange={e => setCompare(c => ({ ...c, ref_bag_path: e.target.value }))} /></label>
          <label>ViNT bag path<input required value={compare.vint_bag_path} onChange={e => setCompare(c => ({ ...c, vint_bag_path: e.target.value }))} /></label>
          <label>Goal threshold (m)<input type="number" step="any" min="0.001" required value={Number.isNaN(compare.goal_thresh) ? "" : compare.goal_thresh} onChange={e => setCompare(c => ({ ...c, goal_thresh: e.target.valueAsNumber }))} /></label>
          <label>Playback speed<input type="number" step="any" min="0.001" required value={Number.isNaN(compare.speed) ? "" : compare.speed} onChange={e => setCompare(c => ({ ...c, speed: e.target.valueAsNumber }))} /></label>
          <label className="check"><input type="checkbox" checked={compare.generate_gif} onChange={e => setCompare(c => ({ ...c, generate_gif: e.target.checked }))} />Generate GIF</label>
        </fieldset>
        <button className="primary" disabled={!controller || busy || !compareValid}>Compare Reference vs ViNT</button>
      </form></section>
      <section><h2>Extract ViNT Dataset</h2><form className="lab-form" onSubmit={submitExtract}>
        <fieldset className="form-fields" disabled={!controller || busy}><legend>Dataset inputs</legend>
          <label>Input directory<input required value={extract.input_dir} onChange={e => setExtract(c => ({ ...c, input_dir: e.target.value }))} /></label>
          <button type="button" onClick={() => void action(async () => {
            const result = await studioClient.pickLocalFolder({ initial_dir: extract.input_dir || null });
            if (!result.cancelled && result.selected_path) setExtract(c => ({ ...c, input_dir: result.selected_path ?? c.input_dir }));
          })}>Browse Folder</button>
          <label>Rate (Hz)<input type="number" step="any" min="0.001" required value={Number.isNaN(extract.rate_hz) ? "" : extract.rate_hz} onChange={e => setExtract(c => ({ ...c, rate_hz: e.target.valueAsNumber }))} /></label>
          <label>Max pause (seconds)<input type="number" step="any" min="0" required value={Number.isNaN(extract.max_pause_sec) ? "" : extract.max_pause_sec} onChange={e => setExtract(c => ({ ...c, max_pause_sec: e.target.valueAsNumber }))} /></label>
          <label className="check"><input type="checkbox" checked={extract.force} onChange={e => setExtract(c => ({ ...c, force: e.target.checked }))} />Force overwrite</label>
        </fieldset><button className="primary" disabled={!controller || busy || !extractValid}>Extract ViNT Dataset</button>
      </form></section>
    </div>
    <section><h2>Evaluation jobs</h2><div className="lab-form">
      <form className="toolbar" onSubmit={e => { e.preventDefault(); if (jobId.trim()) choose(jobId.trim()); }}>
        <label>Job ID<input value={jobId} required onChange={e => setJobId(e.target.value)} /></label><button disabled={!jobId.trim() || busy}>Load job</button>
      </form>
      {!jobs.length && !detail && <p>No evaluation updates</p>}
      {jobs.map(job => <button className="job-link" key={job.job_id} onClick={() => choose(job.job_id)}>{job.job_id} · {job.job_type} · {job.state}</button>)}
      {detail && <div role="status">{detail.job.job_id} · {detail.job.state}{detail.job.error_message && <p>{detail.job.error_message}</p>}</div>}
    </div></section>
    {detail?.run_manifest && <section><h2>run_manifest.json</h2><div className="lab-form manifest">
      <span className="badge">SHA-256: {detail.run_manifest.script_sha256}</span>
      <p>Schema version: {detail.run_manifest.schema_version}</p><p>Script: {detail.run_manifest.script_path}</p>
      <h3>Input hashes</h3>{Object.entries(detail.run_manifest.input_hashes).map(([path, hash]) => <div key={path}><strong>{path}</strong><code>{hash}</code></div>)}
      <h3>argv</h3><pre>{JSON.stringify(detail.run_manifest.argv, null, 2)}</pre>
      {detail.run_manifest.termination_reason && <p>{detail.run_manifest.termination_reason}</p>}
    </div></section>}
    {detail?.metrics && <div className="metric-grid">
      <section className="metric"><h2>Proxy SPL (Odom-aligned Ref)</h2><strong>{detail.metrics.spl_ref}</strong><p>Assumes shared start pose (x0, y0, yaw0) and reflects wheel/visual odometry drift; not global shortest collision-free geodesic SPL.</p></section>
      <section className="metric"><h2>Proxy SPL (Odom-aligned Euclid)</h2><strong>{detail.metrics.spl_euclid}</strong><p>Euclidean start-to-goal baseline in start-aligned odometry frame; ignores obstacle topology.</p></section>
      <section className="metric"><h2>Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)</h2><strong>{detail.metrics.min_clearance_m == null ? "Unavailable — /scan absent in bag" : `${detail.metrics.min_clearance_m} m`}</strong><p>Raw minimum valid /scan beam range measured from laser_frame origin without subtracting chassis half-width/length footprint.</p></section>
    </div>}
    {detail && <section><h2>Artifacts</h2><div className="artifact-grid">{detail.artifacts.filter(a => a.media_type === "image/png" || a.media_type === "image/gif").map(artifact =>
      <ArtifactPreview key={`${detail.job.job_id}/${artifact.filename}`} jobId={detail.job.job_id} artifact={artifact} />)}</div></section>}
  </div>;
}
