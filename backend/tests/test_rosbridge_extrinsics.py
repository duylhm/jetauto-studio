"""Radar extrinsics through the rosbridge wire and telemetry boundary."""
import asyncio
from contextlib import asynccontextmanager
import json
import math

import pytest

from app.services.rosbridge_client import RosbridgeClient


class Wire:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.incoming.get()

    async def publish(self, topic, msg):
        await self.incoming.put(json.dumps(dict(op="publish", topic=topic, msg=msg)))


@asynccontextmanager
async def connected(monkeypatch, **kwargs):
    wire, frames = Wire(), asyncio.Queue()

    async def connect(*args, **kwargs):
        return wire

    monkeypatch.setattr("app.services.rosbridge_client.websockets.connect", connect)
    ticks = iter(range(100, 10000))
    client = RosbridgeClient(clock_fn=lambda: next(ticks), wall_clock_fn=lambda: 100, **kwargs)
    client.set_callbacks(on_telemetry=frames.put_nowait)
    await client.connect("ws://offline-fixture")
    try:
        yield client, wire, frames
    finally:
        await client.disconnect()


def transform(parent, child, dx, dy, yaw):
    return dict(header=dict(frame_id=parent), child_frame_id=child,
                transform=dict(translation=dict(x=dx, y=dy, z=0),
                               rotation=dict(x=0, y=0, z=math.sin(yaw/2), w=math.cos(yaw/2))))


def scan(frame="laser_frame"):
    return dict(header=dict(frame_id=frame, stamp=dict(secs=100, nsecs=0)),
                angle_min=0, angle_max=1, angle_increment=.1, range_min=.1, range_max=10, ranges=[1])


async def radar_scan(wire, frames, frame="laser_frame"):
    await wire.publish("/scan", scan(frame))
    async with asyncio.timeout(1):
        while True:
            event = await frames.get()
            if event["type"] == "telemetry.radar" and event["scan"] is not None:
                return event


async def test_connect_subscribes_tf_static(monkeypatch):
    async with connected(monkeypatch) as (_, wire, _):
        assert dict(op="subscribe", topic="/tf_static", type="tf2_msgs/TFMessage",
                    queue_length=10, throttle_rate=0) in wire.sent


@pytest.mark.parametrize("transforms, expected", [
    ([transform("/base_link", "/laser_frame", .25, -.5, math.pi/2)], (.25, -.5, math.pi/2)),
    ([transform("base_link", "lidar_link", 1, 2, math.pi/2),
      transform("lidar_link", "laser_frame", 3, 4, 0)], (-3, 5, math.pi/2)),
    ([transform("laser_frame", "base_link", 1, 2, math.pi/2)], (-2, 1, -math.pi/2)),
])
async def test_tf_static_chain_projects_scan_into_base_link(monkeypatch, transforms, expected):
    async with connected(monkeypatch) as (_, wire, frames):
        await wire.publish("/tf_static", dict(transforms=transforms))
        event = await radar_scan(wire, frames, "/laser_frame")
        assert event["extrinsics"] == pytest.approx(dict(zip(("dx", "dy", "yaw_offset_rad"), expected)))


@pytest.mark.parametrize("calibration, expected", [
    ("dx: 0.12\ndy: -0.3\nyaw_offset_rad: 0.4\n", (.12, -.3, .4)),
    ("dx: .nan\ndy: 0.2\nyaw_offset_rad: 0.4\n", (0, 0, 0)),
    ("dx: 0.1\ndy: .inf\nyaw_offset_rad: 0.4\n", (0, 0, 0)),
    ("dx: true\ndy: 0.2\nyaw_offset_rad: 0.4\n", (0, 0, 0)),
    ("dx: 0.1\n", (0, 0, 0)),
    ("[malformed", (0, 0, 0)),
    (None, (0, 0, 0)),
])
async def test_calibration_fallback_for_unpublished_laser_frame(monkeypatch, tmp_path, calibration, expected):
    path = tmp_path / "robot_extrinsics.yaml"
    if calibration is not None:
        path.write_text(calibration, encoding="utf-8")
    async with connected(monkeypatch, extrinsics_path=path) as (_, wire, frames):
        await wire.publish("/tf_static", dict(transforms=[transform("base_link", "camera", 4, 5, 0)]))
        event = await radar_scan(wire, frames)
        assert event["extrinsics"] == pytest.approx(dict(zip(("dx", "dy", "yaw_offset_rad"), expected)))


@pytest.mark.parametrize("topic", ["/tf_static", "/tf"])
async def test_transform_arriving_after_scan_updates_radar(monkeypatch, topic):
    async with connected(monkeypatch) as (_, wire, frames):
        event = await radar_scan(wire, frames, "custom_laser")
        assert event["extrinsics"] == dict(dx=0, dy=0, yaw_offset_rad=0)
        await wire.publish(topic, dict(transforms=[transform("base_link", "custom_laser", .5, .2, -.4)]))
        event = await asyncio.wait_for(frames.get(), 1)
        assert event["extrinsics"] == pytest.approx(dict(dx=.5, dy=.2, yaw_offset_rad=-.4))


async def test_known_frame_is_used_until_scan_identifies_different_sensor(monkeypatch):
    async with connected(monkeypatch) as (_, wire, frames):
        await wire.publish("/tf_static", dict(transforms=[transform("base_link", "lidar_frame", 1, 2, 0)]))
        event = await asyncio.wait_for(frames.get(), 1)
        assert event["scan"] is None
        assert event["extrinsics"] == dict(dx=1, dy=2, yaw_offset_rad=0)
        event = await radar_scan(wire, frames, "unpublished_laser")
        assert event["extrinsics"] == dict(dx=0, dy=0, yaw_offset_rad=0)


async def test_reconnect_discards_prior_tf_and_restores_calibration(monkeypatch, tmp_path):
    path = tmp_path / "robot_extrinsics.yaml"
    path.write_text("dx: 0.1\ndy: 0.2\nyaw_offset_rad: 0.3\n", encoding="utf-8")
    async with connected(monkeypatch, extrinsics_path=path) as (client, wire, frames):
        await wire.publish("/tf_static", dict(transforms=[transform("base_link", "laser_frame", 1, 2, 0)]))
        event = await radar_scan(wire, frames)
        assert event["extrinsics"] == dict(dx=1, dy=2, yaw_offset_rad=0)
        await client.connect("ws://offline-fixture")
        event = await radar_scan(wire, frames)
        assert event["extrinsics"] == pytest.approx(dict(dx=.1, dy=.2, yaw_offset_rad=.3))


@pytest.mark.parametrize("component", ["translation", "rotation"])
async def test_invalid_tf_does_not_replace_valid_calibration(monkeypatch, component):
    async with connected(monkeypatch) as (_, wire, frames):
        bad = transform("base_link", "laser_frame", 7, 8, 0)
        bad["transform"][component]["z"] = float("nan")
        await wire.publish("/tf_static", dict(transforms=[bad, transform("laser_frame", "base_link", 1, 2, 0)]))
        event = await radar_scan(wire, frames)
        assert event["extrinsics"] == dict(dx=-1, dy=-2, yaw_offset_rad=0)
