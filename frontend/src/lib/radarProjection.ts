import { AUTO_WAYPOINT_LEASE_MS, type LaserScanFrame, type RadarFrame, type RadarOdomFrame } from "../types/contracts";

export type Point = { x: number; y: number };
export type Pose = Pick<RadarOdomFrame, "x" | "y" | "yaw_rad">;
type RadarExtrinsicsFrame = RadarFrame["extrinsics"];
type Extrinsics = { dx: number; dy: number; yawOffsetRad: number };

export function radarExtrinsics({ dx, dy, yaw_offset_rad }: RadarExtrinsicsFrame): Extrinsics {
  return { dx, dy, yawOffsetRad: yaw_offset_rad };
}

export function projectLaserScanToBaseLink(scan: LaserScanFrame | null | undefined,
  extrinsics: Extrinsics | RadarExtrinsicsFrame): Point[] {
  if (!scan) return [];
  const { dx, dy, yawOffsetRad } = "yawOffsetRad" in extrinsics ? extrinsics : radarExtrinsics(extrinsics);
  const { angle_min, angle_increment, range_min, range_max, ranges } = scan;
  if (![dx, dy, yawOffsetRad, angle_min, angle_increment, range_min, range_max].every(Number.isFinite)) return [];
  const points: Point[] = [];
  ranges.forEach((r, i) => {
    if (r === null || !Number.isFinite(r) || r <= 0 || r < range_min || r > range_max) return;
    const angle = angle_min + i * angle_increment + yawOffsetRad;
    points.push({ x: dx + r * Math.cos(angle), y: dy + r * Math.sin(angle) });
  });
  return points;
}

export function projectBaseLinkToCanvas({ x, y }: Point, cx: number, cy: number, pxPerMeter: number): Point {
  return { x: cx - y * pxPerMeter, y: cy - x * pxPerMeter };
}

export function computeStartOdomPose(start: Pose, current: Pose): Pose {
  const dx = current.x - start.x, dy = current.y - start.y;
  const cos = Math.cos(start.yaw_rad), sin = Math.sin(start.yaw_rad);
  const yaw = current.yaw_rad - start.yaw_rad;
  return { x: dx * cos + dy * sin, y: -dx * sin + dy * cos, yaw_rad: Math.atan2(Math.sin(yaw), Math.cos(yaw)) };
}

export function mapBaseLinkToStartOdom({ x, y }: Point, pose: Pose): Point {
  const cos = Math.cos(pose.yaw_rad), sin = Math.sin(pose.yaw_rad);
  return { x: pose.x + x * cos - y * sin, y: pose.y + x * sin + y * cos };
}

export function isWaypointFresh(waypointStampMs: number, nowMs: number, leaseMs = AUTO_WAYPOINT_LEASE_MS) {
  const age = nowMs - waypointStampMs;
  return Number.isFinite(age) && Number.isFinite(leaseMs) && leaseMs >= 0 && age >= -50 && age <= leaseMs;
}
