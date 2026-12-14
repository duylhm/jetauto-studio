import { describe, expect, it } from "vitest";
import {
  computeStartOdomPose, isWaypointFresh, mapBaseLinkToStartOdom, projectBaseLinkToCanvas,
  projectLaserScanToBaseLink, radarExtrinsics,
} from "../src/lib/radarProjection";
import type { LaserScanFrame } from "../src/types/contracts";

const scan: LaserScanFrame = {
  frame_id: "laser_frame", angle_min: 0, angle_max: Math.PI, angle_increment: Math.PI / 2,
  range_min: 0.15, range_max: 12, ranges: [1, null, 2], stamp_sec: 0,
};
const zero = { dx: 0, dy: 0, yawOffsetRad: 0 };

describe("radar projection", () => {
  it("drops missing scans and invalid beams but includes both range boundaries", () => {
    expect(projectLaserScanToBaseLink(null, zero)).toEqual([]);
    expect(projectLaserScanToBaseLink(undefined, zero)).toEqual([]);
    const ranges = [null, NaN, Infinity, -Infinity, -1, 0, 0.14, 0.15, 12, 12.01];
    expect(projectLaserScanToBaseLink({ ...scan, angle_increment: 0, ranges }, zero))
      .toEqual([{ x: 0.15, y: 0 }, { x: 12, y: 0 }]);
    expect(projectLaserScanToBaseLink({ ...scan, range_min: -2, ranges: [-1, 0] }, zero)).toEqual([]);
  });

  it("keeps original beam indices, rotates then translates laser points", () => {
    const calibration = radarExtrinsics({ dx: 1, dy: -2, yaw_offset_rad: Math.PI / 2 });
    const points = projectLaserScanToBaseLink({ ...scan, angle_min: -Math.PI / 2 }, calibration);
    expect(points).toHaveLength(2);
    expect(points[0]).toEqual({ x: 2, y: -2 });
    expect(points[1].x).toBeCloseTo(-1);
    expect(points[1].y).toBeCloseTo(-2);
    expect(projectLaserScanToBaseLink(scan, { ...zero, yawOffsetRad: Math.PI / 2 })[0].y).toBeCloseTo(1);
  });

  it("maps forward up and left to screen left", () => {
    expect(projectBaseLinkToCanvas({ x: 2, y: 3 }, 150, 100, 10)).toEqual({ x: 120, y: 80 });
  });

  it("rotates displacement into the initial pose, wraps yaw and transforms body points", () => {
    const start = { x: 2, y: 3, yaw_rad: Math.PI / 2 };
    const pose = computeStartOdomPose(start, { x: 5, y: 5, yaw_rad: -Math.PI });
    expect(pose.x).toBeCloseTo(2);
    expect(pose.y).toBeCloseTo(-3);
    expect(pose.yaw_rad).toBeCloseTo(Math.PI / 2);
    const point = mapBaseLinkToStartOdom({ x: 2, y: 1 }, pose);
    expect(point.x).toBeCloseTo(1);
    expect(point.y).toBeCloseTo(-1);
  });

  it("accepts the lease boundary and up to 50 ms of future skew only", () => {
    expect(isWaypointFresh(1000, 2100, 1000)).toBe(false);
    expect(isWaypointFresh(1000, 2000, 1000)).toBe(true);
    expect(isWaypointFresh(1050, 1000)).toBe(true);
    expect(isWaypointFresh(1051, 1000)).toBe(false);
    expect(isWaypointFresh(1000, 2001)).toBe(false);
    expect(isWaypointFresh(NaN, 1000)).toBe(false);
    expect(isWaypointFresh(1000, Infinity)).toBe(false);
    expect(isWaypointFresh(1000, 1001, Infinity)).toBe(false);
  });
});
