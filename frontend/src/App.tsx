import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Activity, Boxes, Cable, ChartNoAxesCombined, Database, Joystick, Plug, Terminal } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { cameraHealth, TopSafetyBar } from "./components/TopSafetyBar";
import { getPanelExtension } from "./extensions/registry";
import { driveKeys } from "./lib/teleopController";
import { ControlPage } from "./pages/ControlPage";
import { studioClient, useStudioStore, type StudioTab } from "./stores/studioStore";
import { isLatched } from "./types/contracts";

const tabs = [
  { id: "control", label: "Live Control", icon: Joystick },
  { id: "models", label: "Models & Profiles", icon: Boxes },
  { id: "bags", label: "Bags & Sync", icon: Database },
  { id: "eval", label: "Evaluation", icon: ChartNoAxesCombined },
] as const;

function reportError(error: unknown) {
  useStudioStore.setState({ lastError: error instanceof Error ? error.message : "Request failed" });
}

function SafetyHeader() {
  const cameraAgeSec = useStudioStore(s => s.effectiveCameraAgeSec);
  const { health, safetyState, isController, wsConnected, fault, epoch, triggerEstop } = useStudioStore(
    useShallow(s => ({
      health: s.robotHealth, safetyState: s.safetyState, isController: s.isController,
      wsConnected: s.wsConnected, fault: s.faultReason, epoch: s.sessionEpoch, triggerEstop: s.triggerEstop,
    })),
  );
  const [clearEpoch, setClearEpoch] = useState<number | null>(null);
  const heldKeys = useRef(new Set<string>());
  const uncertainKeys = useRef(new Set<string>());
  const stop = useCallback(() => {
    setClearEpoch(null);
    void triggerEstop().catch(reportError);
  }, [triggerEstop]);

  useEffect(() => {
    let focused = true;
    function focus() { focused = true; }
    function press({ code }: KeyboardEvent) {
      if (driveKeys.some(key => key === code)) heldKeys.current.add(code);
    }
    function release({ code }: KeyboardEvent) {
      if (!focused || document.hidden) return;
      heldKeys.current.delete(code);
      uncertainKeys.current.delete(code);
    }
    function cancel() {
      for (const code of heldKeys.current) uncertainKeys.current.add(code);
      heldKeys.current.clear();
      setClearEpoch(null);
    }
    function blur() {
      focused = false;
      cancel();
    }
    function visibilityChanged() {
      if (document.hidden) cancel();
    }
    window.addEventListener("keydown", press, true);
    window.addEventListener("keyup", release, true);
    window.addEventListener("blur", blur);
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      window.removeEventListener("keydown", press, true);
      window.removeEventListener("keyup", release, true);
      window.removeEventListener("blur", blur);
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, []);

  return <>
    <TopSafetyBar safetyState={safetyState} isController={isController} wsConnected={wsConnected}
      connected={health?.connected} wifiSsid={health?.wifi_ssid} faultReason={fault}
      cameraHz={health?.camera_hz ?? NaN} cameraAgeSec={cameraAgeSec} cameraStatus={health?.camera_status}
      memAvailableMib={health?.mem_available_mib ?? NaN} diskFreeMib={health?.disk_free_mib ?? NaN}
      onEstop={stop} onClearLatch={() => setClearEpoch(epoch)} />
    {clearEpoch === epoch && isLatched(safetyState) && isController && (
      <div className="confirm" role="group" aria-label="Confirm latch reset">
        Release all drive keys and confirm the fault is resolved. The robot will remain disarmed.
        <button onClick={() => setClearEpoch(null)}>Cancel</button>
        <button onClick={() => {
          setClearEpoch(null);
          const keysIdle = heldKeys.current.size === 0 && uncertainKeys.current.size === 0;
          void useStudioStore.getState().clearLatch(keysIdle).catch(reportError);
        }}>Confirm clear</button>
      </div>
    )}
  </>;
}

function ConnectionBar() {
  const onControlPage = useStudioStore(s => s.activeTab === "control");
  const { connected, isController, wsConnected, owner, armed } = useStudioStore(useShallow(s => ({
    connected: s.robotHealth?.ssh_connected ?? s.robotStatus?.ssh_connected ?? false,
    isController: s.isController, wsConnected: s.wsConnected, owner: s.leaseOwnerClientId,
    armed: s.safetyState.startsWith("ARMED_"),
  })));
  const [busy, setBusy] = useState(false);
  const [passwordMode, setPasswordMode] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !isController) return;
    const fields = new FormData(event.currentTarget);
    const password = event.currentTarget.querySelector<HTMLInputElement>("input[type=password]");
    if (password) password.value = "";
    setBusy(true);
    useStudioStore.setState({ lastError: null });
    try {
      const studio = useStudioStore.getState();
      if (connected) await studio.disconnectRobot();
      else await studio.connectRobot({
        host: String(fields.get("host")).trim(), username: String(fields.get("username")).trim(),
        port: Number(fields.get("port")), auth_mode: passwordMode ? "password" : "key",
        ...(passwordMode ? { password: String(fields.get("password")) }
          : { key_path: String(fields.get("key_path")).trim() || null }),
      });
    } catch (error) {
      reportError(error);
    } finally {
      setBusy(false);
    }
  }

  return <form className="connection" onSubmit={submit}>
    <div className="section-label"><Cable size={18} />Robot SSH</div>
    <fieldset disabled={busy || connected}>
      <label>SSH host<input name="host" required placeholder="Hostname or IP" /></label>
      <label>Port<input name="port" type="number" defaultValue={22} required min={1} max={65535} /></label>
      <label>User<input name="username" required defaultValue="jetauto" /></label>
      <label>Auth<select value={passwordMode ? "password" : "key"} onChange={e => setPasswordMode(e.target.value === "password")}>
        <option value="key">SSH key</option><option value="password">Password</option>
      </select></label>
      {passwordMode ? <label>Password<input key="pwd" name="password" type="password" required autoComplete="off" /></label>
        : <label>Key path<input key="path" name="key_path" placeholder="Default key" /></label>}
    </fieldset>
    <button type="submit" className="primary" disabled={!isController || busy || (!connected && armed)}>
      <Plug size={16} />{busy ? "Working…" : connected ? "Disconnect" : "Connect"}
    </button>
    {!onControlPage && <button type="button" disabled={!wsConnected || (!isController && Boolean(owner))}
      onClick={() => isController ? studioClient.releaseLease() : studioClient.claimLease()}>
      {isController ? "Release control" : "Claim control"}
    </button>}
  </form>;
}

function Navigation() {
  const active = useStudioStore(s => s.activeTab);
  function select(id: StudioTab) {
    useStudioStore.getState().setActiveTab(id);
    document.getElementById("tab-" + id)?.focus();
  }
  return <nav role="tablist" aria-label="Workspaces">
    {tabs.map(({ id, label, icon: Icon }, i) => (
      <button role="tab" id={"tab-" + id} key={id} aria-controls="workspace"
        tabIndex={id === active ? 0 : -1} aria-selected={id === active} onClick={() => select(id)}
        onKeyDown={e => {
          if (e.key === "ArrowRight") select(tabs[(i + 1) % tabs.length].id);
          if (e.key === "ArrowLeft") select(tabs[(i + tabs.length - 1) % tabs.length].id);
        }}>
        <Icon size={18} />{label}
      </button>
    ))}
  </nav>;
}

function Workspace({ tab }: { tab: Exclude<StudioTab, "control"> }) {
  const cameraOnline = useStudioStore(({ robotHealth: h, effectiveCameraAgeSec }) =>
    h?.connected && cameraHealth(h.camera_hz, effectiveCameraAgeSec, h.camera_status) !== "fault");
  const { health, connected, trial, bag, job } = useStudioStore(useShallow(s => ({
    health: s.robotHealth, connected: s.wsConnected, trial: s.activeTrial,
    bag: s.bagSessions[0], job: s.evalJobs[0],
  })));
  const panels = {
    models: { title: "Active trial", icon: Boxes, message: trial?.profile_id ?? "No active trial",
      detail: trial?.message ?? "Model runner status will appear here." },
    bags: { title: "Bag activity", icon: Database, message: bag?.filename ?? "No bag activity",
      detail: bag?.state ?? "Recording and sync updates will appear here." },
    eval: { title: "Evaluation jobs", icon: ChartNoAxesCombined, message: job?.job_id ?? "No evaluation updates",
      detail: job?.message ?? "Job status will appear here." },
  };
  const { title, icon: Icon, message, detail } = panels[tab];
  return <div className="workspace-grid">
    <section>
      <h2><Icon size={17} />{title}</h2>
      <div className="monitor">
        <Icon size={38} strokeWidth={1.4} />
        <h3>{message}</h3><p>{detail}</p>
      </div>
    </section>
    <section>
      <h2><Activity size={17} />Connection status</h2>
      <dl>
        <LinkStatus label="Studio WebSocket" online={connected} />
        <LinkStatus label="Robot SSH" online={health?.ssh_connected} />
        <LinkStatus label="ROS bridge" online={health?.rosbridge_connected} />
        <LinkStatus label="Camera stream" online={cameraOnline} />
      </dl>
    </section>
  </div>;
}

function LinkStatus({ label, online }: { label: string; online?: boolean }) {
  return <div className="link-status">
    <dt>{label}</dt><dd><span className="lamp" data-online={Boolean(online)} />{online ? "Online" : "Offline"}</dd>
  </div>;
}

function Console() {
  const logs = useStudioStore(s => s.consoleLogs);
  return <section className="console">
    <h2><Terminal size={17} />Console</h2>
    <div role="log" className="font-mono">
      {logs.length === 0 ? <p>Waiting for job output…</p>
        : logs.map((entry, i) => <p key={i}>[{entry.job_id}] {entry.line}</p>)}
    </div>
  </section>;
}

export default function App({ extensionId }: { extensionId?: string }) {
  const active = useStudioStore(s => s.activeTab);
  const error = useStudioStore(s => s.lastError);
  const Panel = extensionId ? getPanelExtension(extensionId)?.component : undefined;
  useEffect(() => {
    studioClient.connect();
    const timer = window.setInterval(() => {
      const { robotHealth, healthReceivedMonoMs } = useStudioStore.getState();
      if (!robotHealth || healthReceivedMonoMs === null) return;
      const elapsed = (performance.now() - healthReceivedMonoMs) / 1000;
      useStudioStore.setState({ effectiveCameraAgeSec: robotHealth.camera_age_sec + elapsed });
    }, 250);
    return () => {
      window.clearInterval(timer);
      studioClient.disconnect();
    };
  }, []);
  return <>
    <SafetyHeader />
    {error && <div role="alert">{error}<button onClick={() => useStudioStore.setState({ lastError: null })}>Dismiss</button></div>}
    <ConnectionBar />
    <Navigation />
    <main>
      <div id="workspace" role="tabpanel" aria-labelledby={"tab-" + active}>
        {active === "control" ? <ControlPage /> : <Workspace tab={active} />}
        {Panel && <Panel />}
      </div>
      <Console />
    </main>
  </>;
}
