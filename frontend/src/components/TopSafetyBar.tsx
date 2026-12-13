import { useEffect } from "react";
import { Camera, CircleStop, Cpu, HardDrive, Shield, Wifi, WifiOff } from "lucide-react";
import {
  CAMERA_MAX_AGE_SEC, CAMERA_MIN_HZ, CAMERA_WARN_HZ, isLatched,
  ROBOT_DISK_BLOCK_MB, ROBOT_DISK_WARN_MB, ROBOT_MEM_AVAILABLE_MIN_MB,
  type SafetyState, type TopicHealthStatus,
} from "../types/contracts";

export interface TopSafetyBarProps {
  safetyState: SafetyState;
  cameraHz: number;
  cameraAgeSec: number;
  cameraStatus?: TopicHealthStatus["status"] | null;
  memAvailableMib: number;
  diskFreeMib: number;
  isController: boolean;
  onEstop: () => void;
  onClearLatch: () => void;
  wsConnected?: boolean;
  connected?: boolean;
  wifiSsid?: string | null;
  faultReason?: string | null;
}

function isEditable(target: EventTarget | null) {
  return target instanceof Element && (
    (target instanceof HTMLElement && target.isContentEditable) ||
    Boolean(target.closest("input, textarea, select, [contenteditable]"))
  );
}

export function cameraHealth(hz: number, age: number, status: TopSafetyBarProps["cameraStatus"]): TopicHealthStatus["status"] {
  if (status === "fault" || !Number.isFinite(hz) || !Number.isFinite(age)
    || hz < CAMERA_MIN_HZ || age > CAMERA_MAX_AGE_SEC) return "fault";
  return status === "warn" || hz < CAMERA_WARN_HZ ? "warn" : "healthy";
}

function reading(value: number, decimals = 0) {
  return Number.isFinite(value) ? value.toFixed(decimals) : "—";
}

export function TopSafetyBar({
  safetyState, cameraHz, cameraAgeSec, cameraStatus, memAvailableMib, diskFreeMib, isController,
  onEstop, onClearLatch, wsConnected = false, connected = false, wifiSsid, faultReason,
}: TopSafetyBarProps) {
  useEffect(() => {
    function handleKey(event: KeyboardEvent) {
      if (event.code !== "Space" && event.key !== " ") return;
      if (isEditable(event.target) || isEditable(document.activeElement)) return;
      event.preventDefault();
      if (!event.repeat) onEstop();
    }
    window.addEventListener("keydown", handleKey, true);
    return () => window.removeEventListener("keydown", handleKey, true);
  }, [onEstop]);

  const camera = cameraHealth(cameraHz, cameraAgeSec, cameraStatus);
  const memory = !Number.isFinite(memAvailableMib) || memAvailableMib < ROBOT_MEM_AVAILABLE_MIN_MB ? "fault" : "healthy";
  const disk = !Number.isFinite(diskFreeMib) || diskFreeMib < ROBOT_DISK_BLOCK_MB ? "fault"
    : diskFreeMib < ROBOT_DISK_WARN_MB ? "warn" : "healthy";
  const latched = isLatched(safetyState);
  const LinkIcon = connected ? Wifi : WifiOff;

  return (
    <header className="safety-bar">
      <div className="safety-row">
        <div className="wordmark"><span className="mark" aria-hidden="true" />JetAuto <span>Lab Studio</span></div>
        <div className="state" role="status" data-status={latched ? "fault" : safetyState === "DISARMED" ? "idle" : "warn"}>
          <Shield size={17} />{safetyState}
        </div>
        <div className="lease"><span className="lamp" data-online={isController} />{isController ? "Controller" : "Observer"}</div>
        <div className="safety-actions">
          {latched && <button type="button" disabled={!isController} onClick={onClearLatch}>Clear Latch</button>}
          <button type="button" className="estop" onClick={onEstop}>
            <CircleStop size={24} />E-STOP <span>(Space)</span>
          </button>
        </div>
      </div>
      <div className="readings">
        <div><span className="lamp" data-online={wsConnected} />{wsConnected ? "Backend online" : "Backend offline"}</div>
        <div><LinkIcon size={16} /><span className="ssid">{connected ? wifiSsid || "Robot online" : "Robot offline"}</span></div>
        <div data-testid="camera-health-badge" data-status={camera}>
          <Camera size={16} />Camera <b>{reading(cameraHz, 2)} Hz</b> / {reading(cameraAgeSec, 2)} s
          <small>{camera}</small>
        </div>
        <div data-testid="memory-health-badge" data-status={memory}>
          <Cpu size={16} />MemAvailable <b>{reading(memAvailableMib)} MiB</b><small>{memory}</small>
        </div>
        <div data-testid="disk-health-badge" data-status={disk}>
          <HardDrive size={16} />Disk Free <b>{reading(diskFreeMib)} MiB</b><small>{disk}</small>
        </div>
      </div>
      {faultReason && <div role="alert">{faultReason}</div>}
    </header>
  );
}
