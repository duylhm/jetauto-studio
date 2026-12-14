# -*- coding: utf-8 -*-
import json
import math

import pytest

from robot_side import safety_constants as sc
from robot_side.motion_safety_gate import SafetyGateCore, compute_obs_age_from_payload


class FakeClock(object):
    def __init__(self, t=100.0):
        # type: (float) -> None
        self.t = float(t)

    def __call__(self):
        # type: () -> float
        return self.t

    def advance(self, dt):
        # type: (float) -> None
        self.t += float(dt)


def test_auto_lease_ends_when_selected_observation_becomes_stale():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    gate.on_auto_cmd(.1, .2, "trial", 1, .95)
    clock.advance(.04)
    assert gate.tick() == (.1, 0.0, .2)
    clock.advance(.02)
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "FAULT_LOCKED"


@pytest.mark.parametrize("stamp", [0, -1, math.nan, math.inf, "bad", 101, 98])
def test_explicit_age_cannot_mask_invalid_or_stale_stamp(stamp):
    age = compute_obs_age_from_payload(dict(obs_age_sec=.1, obs_stamp=stamp), 100)
    gate = SafetyGateCore(clock_fn=FakeClock())
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    gate.on_auto_cmd(.1, .2, "trial", 1, age)
    assert gate.state == "FAULT_LOCKED"
    assert gate.tick() == (0.0, 0.0, 0.0)


@pytest.mark.parametrize("age", [-.1, math.nan, math.inf, "bad"])
def test_valid_stamp_cannot_mask_invalid_explicit_age(age):
    result = compute_obs_age_from_payload(dict(obs_age_sec=age, obs_stamp=99.9), 100)
    assert not math.isfinite(result) or result < 0


@pytest.mark.parametrize("payload,expected", [
    (dict(obs_age_sec=.1, obs_stamp=99.8), .2),
    (dict(obs_age_sec=.3, obs_stamp=99.8), .3),
    (dict(obs_age_sec=None, obs_stamp=99.8), .2),
    (dict(obs_age_sec=.2, obs_stamp=None), .2),
    (dict(obs_age_sec=None, obs_stamp=None), -1),
    (dict(obs_age_sec=.1, obs_stamp=100.02), .1),
])
def test_age_uses_conservative_valid_evidence(payload, expected):
    assert compute_obs_age_from_payload(payload, 100) == pytest.approx(expected)


def test_inconsistent_understated_age_faults_even_with_recent_stamp():
    age = compute_obs_age_from_payload(dict(obs_age_sec=.01, obs_stamp=99.2), 100)
    assert not math.isfinite(age) or age < 0


def test_rejects_arm_when_competing_cmd_vel_publisher_exists():  # Review Focus #2
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    ok, reason = gate.arm_manual(1, "tab-1", ["/JETAUTO_SAFETY_GATE", "/hiwonder_app_teleop"])
    assert not ok
    assert "/hiwonder_app_teleop" in reason
    assert gate.state == "DISARMED"


def test_teleop_lease_expiry_and_clamp_and_zero_vy():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_manual(1, "tab-1", ["/JETAUTO_SAFETY_GATE"])[0]
    gate.on_teleop_cmd(v=0.9, w=-2.0, session_epoch=1, seq=1)
    assert gate.tick() == (0.22, 0.0, -0.55)
    clock.advance(0.26)  # > 250 ms lease
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "DISARMED"


def test_estop_latches_immediately_and_requires_idle_clear():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    gate.arm_manual(1, "tab-1", [])
    gate.on_teleop_cmd(0.15, 0.1, 1, 1)
    gate.trigger_estop("user_spacebar")
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "ESTOP_LATCHED"
    assert not gate.clear_latch(keys_idle=False, fault_resolved=True)[0]
    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.state == "DISARMED"


def test_manual_override_revokes_autonomy_without_estop_contradiction():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_autonomous(
        "trial-1", 1, runner_ready=True, sensor_healthy=True, active_cmd_vel_publishers=[]
    )[0]
    gate.on_auto_cmd(0.20, 0.0, "trial-1", 1, obs_age_sec=0.1)
    ok, _ = gate.manual_override(session_epoch=2, lease_id="tab-1")
    assert ok
    assert gate.state == "ARMED_MANUAL"
    assert gate.tick() == (0.0, 0.0, 0.0)  # zeroed until fresh manual cmd arrives


def test_cold_boot_and_reconnect_drop_armed_states_while_preserving_latches():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.state == "DISARMED"
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Reconnect drops ARMED_MANUAL -> DISARMED immediately
    assert gate.arm_manual(1, "tab-1", [])[0]
    gate.on_teleop_cmd(0.18, 0.2, 1, 1)
    assert gate.on_reconnect() == "DISARMED"
    assert gate.state == "DISARMED"
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Reconnect drops ARMED_AUTONOMOUS -> DISARMED immediately
    assert gate.arm_autonomous("trial-2", 1, True, True, [])[0]
    gate.on_auto_cmd(0.15, 0.1, "trial-2", 1, obs_age_sec=0.05)
    assert gate.on_reconnect() == "DISARMED"
    assert gate.state == "DISARMED"
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Reconnect and soft_stop MUST preserve ESTOP_LATCHED
    gate.trigger_estop("red_button")
    assert gate.on_reconnect() == "ESTOP_LATCHED"
    gate.soft_stop()
    assert gate.state == "ESTOP_LATCHED"
    assert not gate.arm_manual(3, "tab-1", [])[0]
    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.state == "DISARMED"

    # Reconnect and soft_stop MUST preserve FAULT_LOCKED
    gate.trigger_fault("camera_stalled_0hz")
    assert gate.on_reconnect() == "FAULT_LOCKED"
    gate.soft_stop()
    assert gate.state == "FAULT_LOCKED"
    assert not gate.clear_latch(keys_idle=True, fault_resolved=False)[0]
    assert gate.state == "FAULT_LOCKED"
    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.state == "DISARMED"


def test_teleop_rejects_stale_epoch_duplicate_seq_and_non_finite_velocity():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_manual(5, "tab-1", [])[0]

    # Wrong session_epoch ignored
    gate.on_teleop_cmd(0.20, 0.10, session_epoch=4, seq=1)
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Valid command accepted
    gate.on_teleop_cmd(0.12, -0.25, session_epoch=5, seq=10)
    assert gate.tick() == (0.12, 0.0, -0.25)

    # Non-increasing seq ignored
    gate.on_teleop_cmd(0.22, 0.55, session_epoch=5, seq=10)
    assert gate.tick() == (0.12, 0.0, -0.25)
    gate.on_teleop_cmd(0.22, 0.55, session_epoch=5, seq=9)
    assert gate.tick() == (0.12, 0.0, -0.25)

    # NaN velocity zeros command safely without propagating NaN
    gate.on_teleop_cmd(float("nan"), 0.2, session_epoch=5, seq=11)
    vx, vy, wz = gate.tick()
    assert (vx, vy, wz) == (0.0, 0.0, 0.0)


def test_autonomous_guards_readiness_obs_age_generation_and_lease_timeout():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)

    # Must reject arm_autonomous when runner not ready, sensor unhealthy, or competing pub exists
    assert not gate.arm_autonomous("t1", 1, False, True, [])[0]
    assert not gate.arm_autonomous("t1", 1, True, False, [])[0]
    ok_pub, reason_pub = gate.arm_autonomous("t1", 1, True, True, ["/legacy_pd_controller"])
    assert not ok_pub and "/legacy_pd_controller" in reason_pub
    assert gate.state == "DISARMED"

    # Valid arm_autonomous
    assert gate.arm_autonomous("t1", 3, True, True, ["/JETAUTO_SAFETY_GATE"])[0]
    assert gate.state == "ARMED_AUTONOMOUS"

    # Wrong trial_id or wrong generation_id dropped
    gate.on_auto_cmd(0.20, 0.1, "other-trial", 3, obs_age_sec=0.1)
    assert gate.tick() == (0.0, 0.0, 0.0)
    gate.on_auto_cmd(0.20, 0.1, "t1", 2, obs_age_sec=0.1)
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Fresh valid auto cmd clamped and vy forced 0.0
    gate.on_auto_cmd(-0.80, 1.50, "t1", 3, obs_age_sec=0.15)
    assert gate.tick() == (-0.22, 0.0, 0.55)

    # Stale post-inference observation (> 1.0 s) triggers FAULT_LOCKED immediately
    gate.on_auto_cmd(0.10, 0.0, "t1", 3, obs_age_sec=1.05)
    assert gate.state == "FAULT_LOCKED"
    assert gate.tick() == (0.0, 0.0, 0.0)

    # Clear latch and test the 1000 ms maximum with a zero-age observation.
    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.arm_autonomous("t2", 4, True, True, [])[0]
    gate.on_auto_cmd(0.15, 0.0, "t2", 4, obs_age_sec=0.0)
    clock.advance(0.95)
    assert gate.tick() == (0.15, 0.0, 0.0)
    clock.advance(0.10)  # total 1.05 s > 1.000 s lease without refresh
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "FAULT_LOCKED"


def test_safety_constants_match_frozen_contract():
    assert sc.STATES == (
        "DISARMED",
        "ARMED_MANUAL",
        "ARMED_AUTONOMOUS",
        "ESTOP_LATCHED",
        "FAULT_LOCKED",
    )
    assert sc.MAX_V == 0.22
    assert sc.MAX_W == 0.55
    assert sc.TELEOP_LEASE_SEC == 0.250
    assert sc.AUTO_WAYPOINT_LEASE_SEC == 1.000
    assert sc.GATE_LOOP_HZ == 20
    assert sc.TOPIC_CMD_VEL == "/jetauto_controller/cmd_vel"
    assert sc.TOPIC_CMD_VEL_TELEOP == "/jetauto_studio/cmd_vel_teleop"
    assert sc.TOPIC_CMD_VEL_AUTO == "/jetauto_studio/cmd_vel_auto"
    assert sc.TOPIC_SAFETY_CMD == "/jetauto_studio/safety_cmd"
    assert sc.TOPIC_SAFETY_STATE == "/jetauto_studio/safety_state"
    assert sc.TOPIC_RUNNER_STATUS == "/jetauto_studio/runner_status"


def test_velocity_limits_editable_only_when_disarmed_and_within_hard_ceilings():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)

    # Rejects out-of-envelope ceilings (> 0.22 or < 0.05, > 0.55 or < 0.10)
    assert not gate.update_limits(0.30, 0.40, config_revision=2)[0]
    assert not gate.update_limits(0.15, 0.80, config_revision=2)[0]

    # Accepts valid limits while DISARMED
    assert gate.update_limits(0.15, 0.35, config_revision=2)[0]
    assert gate.snapshot()["config_revision"] == 2

    # Rejects limit changes while ARMED_MANUAL
    assert gate.arm_manual(1, "tab-1", [])[0]
    assert not gate.update_limits(0.20, 0.50, config_revision=3)[0]
    gate.on_teleop_cmd(0.22, -0.55, session_epoch=1, seq=1)
    assert gate.tick() == (0.15, 0.0, -0.35)


def test_compute_obs_age_from_payload_rejects_nan_nonpositive_and_future_obs_stamp():
    clock = FakeClock()
    now_sec = 1700000100.0

    # 1. JSON NaN obs_stamp must NOT be clamped to 0.0; must fault gate
    nan_payload = json.loads(
        '{"v": 0.15, "w": 0.0, "trial_id": "t-nan", "generation_id": 1, "obs_stamp": NaN}'
    )
    age_nan = compute_obs_age_from_payload(nan_payload, now_sec)
    assert not math.isfinite(age_nan)

    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_autonomous("t-nan", 1, True, True, [])[0]
    gate.on_auto_cmd(0.15, 0.0, "t-nan", 1, obs_age_sec=age_nan)
    assert gate.state == "FAULT_LOCKED"
    assert gate.tick() == (0.0, 0.0, 0.0)

    # 2. Zero / negative / missing obs_stamp must fault gate
    for bad_payload in (
        {"obs_stamp": 0.0},
        {"obs_stamp": -3.5},
        {},
    ):
        bad_age = compute_obs_age_from_payload(bad_payload, now_sec)
        assert (not math.isfinite(bad_age)) or bad_age < 0.0
        assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
        assert gate.arm_autonomous("t-bad", 1, True, True, [])[0]
        gate.on_auto_cmd(0.15, 0.0, "t-bad", 1, obs_age_sec=bad_age)
        assert gate.state == "FAULT_LOCKED"

    # 3. Far-future or > 0.05s future obs_stamp must NOT clamp to 0.0; must fault gate
    for future_offset in (0.06, 50.0):
        future_age = compute_obs_age_from_payload(
            {"obs_stamp": now_sec + future_offset}, now_sec
        )
        assert future_age < 0.0
        assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
        assert gate.arm_autonomous("t-fut", 1, True, True, [])[0]
        gate.on_auto_cmd(0.15, 0.0, "t-fut", 1, obs_age_sec=future_age)
        assert gate.state == "FAULT_LOCKED"

    # 4. Tiny sub-tolerance clock jitter (<= 0.05s) clamps cleanly to 0.0, and normal age passes
    jitter_age = compute_obs_age_from_payload({"obs_stamp": now_sec + 0.03}, now_sec)
    assert jitter_age == 0.0
    normal_age = compute_obs_age_from_payload({"obs_stamp": now_sec - 0.20}, now_sec)
    assert abs(normal_age - 0.20) < 1e-6

    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.arm_autonomous("t-ok", 1, True, True, [])[0]
    gate.on_auto_cmd(0.16, -0.10, "t-ok", 1, obs_age_sec=jitter_age)
    assert gate.state == "ARMED_AUTONOMOUS"
    assert gate.tick() == (0.16, 0.0, -0.10)


