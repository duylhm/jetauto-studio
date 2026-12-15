import { useState } from "react";
import { Camera, RefreshCw, VideoOff } from "lucide-react";
import { useStudioStore } from "../stores/studioStore";
import type { RobotStatusResponse } from "../types/contracts";
import { cameraHealth } from "./TopSafetyBar";

const defaultPrefix = "/astra_cam";

function cameraPrefix(status: RobotStatusResponse | null): string {
  const address = status?.video_stream_url;
  if (!address) return defaultPrefix;
  try {
    const topic = new URL(address).searchParams.get("topic") ?? "";
    if (topic.startsWith("/depth_cam/")) return "/depth_cam";
  } catch {
    return defaultPrefix;
  }
  return defaultPrefix;
}

function previewUrl(status: RobotStatusResponse | null, topic: string) {
  if (!status?.connected) return null;
  const address = status.video_stream_url || (status.host && `http://${status.host}:8080/stream`);
  if (!address) return null;
  try {
    const url = new URL(address);
    if (!["http:", "https:"].includes(url.protocol)) return null;
    url.searchParams.set("topic", topic);
    url.searchParams.set("type", "mjpeg");
    return url.href.replaceAll("%2F", "/");
  } catch {
    return null;
  }
}

function Preview({ url }: { url: string }) {
  const [failed, setFailed] = useState(false);
  if (!failed) return <img className="h-full w-full object-contain" src={url} alt="Robot camera"
    referrerPolicy="no-referrer" onError={() => setFailed(true)} />;
  return <div className="grid justify-items-center gap-3">
    <VideoOff size={32} />Stream unavailable
    <button onClick={() => setFailed(false)}><RefreshCw size={15} />Retry stream</button>
  </div>;
}

export function CameraFeed() {
  const [streamKind, setStreamKind] = useState<"rgb" | "depth">("rgb");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const online = useStudioStore(s => s.wsConnected);
  const status = useStudioStore(s => s.robotStatus);
  const health = useStudioStore(s => s.robotHealth);
  const age = useStudioStore(s => s.effectiveCameraAgeSec);
  const prefix = cameraPrefix(status);
  const rgb = `${prefix}/rgb/image_raw`;
  const depth = `${prefix}/depth/image_raw`;
  const topic = streamKind === "depth" ? depth : rgb;
  const fault = health && cameraHealth(health.camera_hz, age, health.camera_status) === "fault";
  const url = health?.connected === false ? null : previewUrl(status, topic);

  async function loadPreview() {
    setLoading(true);
    setError(null);
    try {
      await useStudioStore.getState().refreshRobotStatus();
    } catch (error) {
      setError(error instanceof Error ? error.message : "Could not load camera preview.");
    } finally {
      setLoading(false);
    }
  }

  return <section className="flex min-w-0 flex-col">
    <div className="instrument-header">
      <h2><Camera size={17} />Camera feed</h2>
      <select className="max-w-36" aria-label="Camera topic" value={topic} onChange={e => setStreamKind(e.target.value === depth ? "depth" : "rgb")}>
        <option value={rgb}>RGB</option>
        <option value={depth}>Depth</option>
      </select>
    </div>
    {fault && <div role="alert">Camera fault. An open MJPEG connection does not prove ROS topic freshness.</div>}
    {error && <div role="alert">{error}</div>}
    <div className="monitor camera-preview">
      {url ? <Preview key={url} url={url} /> : <div className="grid justify-items-center">
        <VideoOff size={38} strokeWidth={1.4} />
        <h3>No video signal</h3>
        <p>{health?.connected ? "Camera preview unavailable." : "Connect to the robot to preview video."}</p>
        <button disabled={!online || loading} onClick={() => void loadPreview()}>
          {loading ? "Loading preview…" : "Load preview"}
        </button>
      </div>}
    </div>
    <dl className="instrument-footer">
      <div className="link-status"><dt>Camera stream</dt>
        <dd><span className="lamp" data-online={Boolean(health?.connected && !fault)} />
          {health?.connected && !fault ? "Online" : "Offline"}</dd>
      </div>
      <dd className="truncate">{topic}</dd>
    </dl>
  </section>;
}
