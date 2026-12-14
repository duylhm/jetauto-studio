import { useLayoutEffect, useReducer, useRef, useState } from "react";
import { Radar } from "lucide-react";
import {
  computeStartOdomPose, isWaypointFresh, mapBaseLinkToStartOdom,
  projectBaseLinkToCanvas, projectLaserScanToBaseLink, type Point, type Pose,
} from "../lib/radarProjection";
import { useStudioStore } from "../stores/studioStore";
import { AUTO_WAYPOINT_LEASE_MS, type RadarFrame, type RadarWaypointFrame } from "../types/contracts";

const center = 320;
const origin = { x: 0, y: 0, yaw_rad: 0 };

function drawRadar(ctx: CanvasRenderingContext2D, frame: RadarFrame | null, pose: Pose,
  trail: Point[], waypoint: RadarWaypointFrame | null) {
  const ringMeters = Math.max(0.5, Math.ceil(Math.hypot(pose.x, pose.y)) / 2);
  const spacing = 72;
  const project = (point: Point) => projectBaseLinkToCanvas(point, center, center, spacing / ringMeters);
  const fromBody = (point: Point) => project(mapBaseLinkToStartOdom(point, pose));
  const robot = project(pose);

  ctx.fillStyle = "#07151e";
  ctx.fillRect(0, 0, center * 2, center * 2);
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = "#325360";
  ctx.beginPath();
  ctx.moveTo(center, 12);
  ctx.lineTo(center, 628);
  ctx.moveTo(12, center);
  ctx.lineTo(628, center);
  ctx.stroke();
  ctx.font = "18px monospace";
  ctx.fillStyle = "#a2bdcf";
  for (let i = 1; i <= 4; i++) {
    ctx.beginPath();
    ctx.arc(center, center, i * spacing, 0, 2 * Math.PI);
    ctx.stroke();
    ctx.fillText(i * ringMeters + " m", center + 8, center - i * spacing - 4);
  }
  ctx.fillText("+X", center - 39, 25);
  ctx.fillText("+Y", 12, center - 9);

  ctx.beginPath();
  ctx.lineWidth = 3;
  ctx.strokeStyle = "#91a9ff";
  for (const point of trail) {
    const { x, y } = project(point);
    ctx.lineTo(x, y);
  }
  ctx.stroke();
  ctx.fillStyle = "#64f7df";
  if (frame) {
    for (const point of projectLaserScanToBaseLink(frame.scan, frame.extrinsics)) {
      const { x, y } = fromBody(point);
      ctx.fillRect(x - 2.5, y - 2.5, 5, 5);
    }
  }

  ctx.save();
  ctx.translate(robot.x, robot.y);
  ctx.rotate(-pose.yaw_rad);
  ctx.fillStyle = "#edf6ff";
  ctx.beginPath();
  ctx.moveTo(0, -21);
  ctx.lineTo(15, 16);
  ctx.lineTo(0, 10);
  ctx.lineTo(-15, 16);
  ctx.closePath();
  ctx.fill();
  ctx.restore();

  if (waypoint) {
    const goal = fromBody({ x: waypoint.dx, y: waypoint.dy });
    ctx.strokeStyle = "#ffac32";
    ctx.lineWidth = 6;
    ctx.beginPath();
    ctx.moveTo(robot.x, robot.y);
    ctx.lineTo(goal.x, goal.y);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(goal.x, goal.y, 8, 0, 2 * Math.PI);
    ctx.stroke();
  }
}

function useWaypoint(waypoint: RadarWaypointFrame | null, enabled: boolean) {
  const [, redraw] = useReducer(n => n + 1, 0);
  const now = Date.now();
  const deadline = waypoint && Math.min(waypoint.expiry_ms, waypoint.stamp_ms + AUTO_WAYPOINT_LEASE_MS);
  const fresh = enabled && waypoint && deadline !== null && Number.isFinite(waypoint.expiry_ms)
    && now <= deadline && isWaypointFresh(waypoint.stamp_ms, now);
  // No subsequent radar frame is guaranteed. The deadline itself is still valid.
  useLayoutEffect(() => {
    if (!fresh || deadline === null) return;
    const timer = window.setTimeout(redraw, Math.max(0, deadline - Date.now() + 1));
    return () => window.clearTimeout(timer);
  }, [deadline, fresh]);
  return fresh ? waypoint : null;
}

export function RadarCanvas2D() {
  const [mode, setMode] = useState<"base_link" | "start_odom">("base_link");
  const canvas = useRef<HTMLCanvasElement>(null);
  const frame = useStudioStore(s => s.latestRadar);
  const trial = useStudioStore(s => s.activeTrial);
  const autonomous = useStudioStore(s => s.safetyState === "ARMED_AUTONOMOUS");
  const epoch = useStudioStore(s => s.sessionEpoch);
  const history = useRef<{ start?: Pose; trail: Point[] }>({ trail: [] });
  const local = mode === "start_odom";
  const waiting = local && !frame?.odom;
  const packet = frame?.waypoint;
  const waypoint = useWaypoint(packet ?? null, Boolean(autonomous && trial && packet
    && trial.generation_id === packet.generation_id && trial.trial_id === packet.trial_id
    && Number.isFinite(packet.dx) && Number.isFinite(packet.dy)));

  useLayoutEffect(() => {
    history.current = { trail: [] };
  }, [epoch, trial?.trial_id, trial?.generation_id, frame === null]);

  const odom = frame?.odom;
  useLayoutEffect(() => {
    if (!odom) return;
    const path = history.current;
    path.start ??= odom;
    path.trail.push(computeStartOdomPose(path.start, odom));
    if (path.trail.length > 600) path.trail.shift();
  }, [odom]);

  useLayoutEffect(() => {
    if (typeof CanvasRenderingContext2D === "undefined" || waiting) return;
    const ctx = canvas.current?.getContext("2d");
    if (!ctx) return;
    const { start, trail } = history.current;
    const pose = local && start && odom ? computeStartOdomPose(start, odom) : origin;
    drawRadar(ctx, frame, pose, local ? trail : [], waypoint);
  }, [frame, local, odom, waiting, waypoint]);

  return <section className="flex min-w-0 flex-col">
    <div className="instrument-header">
      <h2><Radar size={17} />2D Radar</h2>
      <div className="radar-modes" role="group" aria-label="Radar frame">
        <button aria-pressed={!local} onClick={() => setMode("base_link")}>Robot-centric</button>
        <button aria-pressed={local} onClick={() => setMode("start_odom")}>Start odom</button>
      </div>
    </div>
    <div className="radar-display">
      {waiting ? <p>Waiting for odometry…</p> :
        <canvas ref={canvas} width={640} height={640} aria-label={`LiDAR in ${mode}, forward up and left to the left`} />}
    </div>
    <div className="instrument-footer font-mono text-sm text-muted">
      <span>{mode}</span>
      {frame?.scan ? <span className="text-accent">● LiDAR</span> : <span>No scan</span>}
      {!waiting && waypoint && <span className="text-caution">● ViNT waypoint</span>}
    </div>
  </section>;
}
