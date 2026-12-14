import { useCallback, useLayoutEffect, useState } from "react";
import { Joystick, RotateCw } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { CameraFeed } from "../components/CameraFeed";
import { RadarCanvas2D } from "../components/RadarCanvas2D";
import { driveKeys, isEditable, TeleopController, type ResetReason } from "../lib/teleopController";
import { studioClient, useStudioStore } from "../stores/studioStore";

function reportError(error: unknown) {
  useStudioStore.setState({ lastError: error instanceof Error ? error.message : "Request failed" });
}

function handover() {
  if (!studioClient.sendManualOverride()) reportError(new Error("Manual handover could not be sent."));
}

function robotLinked(s: ReturnType<typeof useStudioStore.getState>) {
  return Boolean(s.robotHealth?.connected && s.robotHealth.ssh_connected && s.robotHealth.rosbridge_connected);
}

function useTeleop() {
  // StudioClient owns the wire sequence across page changes and checks the private lease.
  const [ctrl] = useState(() => new TeleopController(({ v, w }) => studioClient.sendTeleop(v, w)));
  const [held, setHeld] = useState<string[]>([]);
  const updatePad = useCallback(() => setHeld(driveKeys.filter(key => ctrl.isHeld(key))), [ctrl]);
  const press = useCallback((code: string, source = code) => {
    const s = useStudioStore.getState();
    if (!s.wsConnected || !robotLinked(s) || !s.isController || !s.controlLeaseId
      || document.hidden || s.activeTab !== "control") return;
    if (s.safetyState === "ARMED_AUTONOMOUS") return handover();
    if (s.safetyState !== "ARMED_MANUAL") return;
    ctrl.pressKey(code, null, source);
    updatePad();
  }, [ctrl, updatePad]);
  const release = useCallback((code: string, source = code) => {
    ctrl.releaseKey(code, source);
    updatePad();
  }, [ctrl, updatePad]);

  const stop = useCallback(() => {
    if (ctrl.hasHeldKeys()) ctrl.emergencyReset("disconnect");
    else ctrl.disarm();
    updatePad();
  }, [ctrl, updatePad]);

  useLayoutEffect(() => {
    let focused = true;
    function reset(reason: ResetReason) {
      const s = useStudioStore.getState();
      ctrl.emergencyReset(reason);
      updatePad();
      if (s.wsConnected && s.isController && s.safetyState === "ARMED_MANUAL") {
        void s.disarm().catch(reportError);
      }
    }
    function keydown(event: KeyboardEvent) {
      if (!focused || event.repeat || event.ctrlKey || event.altKey || event.metaKey || event.isComposing
        || isEditable(event.target) || isEditable(document.activeElement)
        || !driveKeys.some(code => code === event.code)) return;
      press(event.code);
    }
    function keyup({ code }: KeyboardEvent) {
      if (ctrl.isHeld(code)) release(code);
    }
    function blur() { focused = false; reset("blur"); }
    function focus() { focused = true; }
    function visibilityChange() { if (document.hidden) reset("hidden"); }

    function sync(s: ReturnType<typeof useStudioStore.getState>) {
      if (s.wsConnected && robotLinked(s) && s.isController && s.controlLeaseId
        && s.safetyState === "ARMED_MANUAL") ctrl.arm();
      else ctrl.disarm();
      updatePad();
    }

    sync(useStudioStore.getState());
    // Synchronously cancel the old loop before another tick can use a new epoch or lease.
    const unsubscribe = useStudioStore.subscribe((s, previous) => {
      if ((previous.wsConnected && !s.wsConnected) || (robotLinked(previous) && !robotLinked(s))) reset("disconnect");
      else if (s.wsConnected !== previous.wsConnected
        || s.safetyState !== previous.safetyState || s.sessionEpoch !== previous.sessionEpoch
        || s.controlLeaseId !== previous.controlLeaseId || s.isController !== previous.isController
        || robotLinked(s) !== robotLinked(previous)) {
        // StudioClient already holds the new epoch/lease when the store notifies us.
        // Attempt zero before sync clears held input or rearms the local controller.
        if (ctrl.hasHeldKeys()) ctrl.emergencyReset("epoch");
        sync(s);
      }
    });
    window.addEventListener("keydown", keydown);
    window.addEventListener("keyup", keyup, true);
    window.addEventListener("blur", blur);
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", visibilityChange);
    return () => {
      unsubscribe();
      window.removeEventListener("keydown", keydown);
      window.removeEventListener("keyup", keyup, true);
      window.removeEventListener("blur", blur);
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", visibilityChange);
      reset("unmount");
    };
  }, [ctrl, press, release, updatePad]);

  return { held, press, release, stop };
}

export function ControlPage() {
  const { controller, owner, online, linked, state, competing } = useStudioStore(useShallow(s => ({
    controller: s.wsConnected && s.isController && Boolean(s.controlLeaseId),
    owner: s.leaseOwnerClientId, online: s.wsConnected, linked: robotLinked(s),
    state: s.safetyState, competing: s.competingPublishers,
  })));
  const { held, press, release, stop } = useTeleop();
  const [pending, setPending] = useState(false);
  const autonomous = state === "ARMED_AUTONOMOUS";
  const armed = state === "ARMED_MANUAL" || autonomous;

  async function request(action: () => Promise<void>) {
    setPending(true);
    useStudioStore.setState({ lastError: null });
    try {
      await action();
    } catch (error) {
      reportError(error);
    } finally {
      setPending(false);
    }
  }

  return <div className="live-control">
    <CameraFeed />
    <RadarCanvas2D />
    <section className="teleop">
      <h2><Joystick size={17} />Manual drive</h2>
      <div className="drive-controls">
        {controller ? <button onClick={() => { stop(); studioClient.releaseLease(); }}>Release Control</button> :
          <>
            <button className="primary" disabled={!online || Boolean(owner)}
              onClick={() => studioClient.claimLease()}>Claim Control</button>
            {owner && <button onClick={() => studioClient.claimLease(true)}>Force Takeover</button>}
          </>}
        <div className="drive-pad" role="group" aria-label="Hold to drive">
          {driveKeys.map(code => <button key={code} disabled={!controller || !linked || !armed} aria-pressed={held.includes(code)}
            onPointerDown={event => {
              if (event.button > 0) return;
              event.currentTarget.setPointerCapture?.(event.pointerId);
              press(code, "pointer-" + event.pointerId);
            }}
            onPointerUp={event => release(code, "pointer-" + event.pointerId)}
            onPointerCancel={event => release(code, "pointer-" + event.pointerId)}
            onLostPointerCapture={event => release(code, "pointer-" + event.pointerId)}
            onContextMenu={event => event.preventDefault()}>
            {code.slice(-1)}
          </button>)}
        </div>
        <p className="text-center text-sm text-muted">
          {autonomous ? "A drive key requests handover. Press again in manual mode to move."
            : "Hold W or S to drive. Add A or D to turn."}
        </p>
        {autonomous ? <button className="primary" disabled={!controller || !linked} onClick={handover}>Safe Manual Handover</button>
          : <button className="primary" disabled={!controller || state !== "DISARMED" || pending}
            onClick={() => void request(useStudioStore.getState().armManual)}>Arm Manual Teleop</button>}
        <button disabled={!controller || !armed} onClick={() => {
          stop();
          void request(useStudioStore.getState().disarm);
        }}>Disarm</button>
        {competing.length > 0 && <p role="alert">Competing publishers: {competing.join(", ")}</p>}
        <button className="restart-ros" disabled={!controller || armed || pending}
          onClick={() => void request(useStudioStore.getState().restartRos)}>
          <RotateCw size={15} />Restart ROS Service
        </button>
      </div>
    </section>
  </div>;
}
