import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { ControlPage } from "../src/pages/ControlPage";
import { studioClient, useStudioStore } from "../src/stores/studioStore";
import type { ClientFrame, RobotHealthFrame, SafetyState, ServerFrame } from "../src/types/contracts";

class Socket {
  static OPEN = 1;
  static current: Socket;
  readyState = 1;
  onmessage?: (event: MessageEvent<string>) => void;
  sent: ClientFrame[] = [];
  constructor() { Socket.current = this; }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  close() { this.readyState = 3; }
}

const id = studioClient.session.clientId;
// The singleton store retires generations and trial IDs across reconnects.
let generation = 0;
const health: RobotHealthFrame = {
  type: "robot.health", connected: true, ssh_connected: true, rosbridge_connected: true,
  camera_hz: 25, camera_age_sec: 0.04, camera_status: "healthy", mem_available_mib: 1000,
  swap_free_mib: 500, disk_free_mib: 4000, disk_status: "ok", wifi_ssid: null, stamp_ms: 123,
};

function receive(frame: ServerFrame) {
  act(() => Socket.current.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) })));
}

function welcome(controller = true, owner: string | null = controller ? id : null) {
  receive({
    type: "session.welcome", client_id: id, role: controller ? "controller" : "observer",
    control_lease_id: controller ? "private" : null, lease_owner_client_id: owner,
    session_epoch: 10, config_revision: 1, safety_state: "DISARMED",
  });
  receive(health);
}

function safety(safety_state: SafetyState, session_epoch = 11, owner = id) {
  receive({
    type: "safety.state", safety_state, session_epoch, config_revision: 1, control_lease_id: null,
    lease_owner_client_id: owner, generation_id: generation, fault_reason: null, competing_publishers: [],
    active_trial_id: safety_state === "ARMED_AUTONOMOUS" ? "trial-" + generation : null, stamp_ms: Date.now(),
  });
}

function button(name: string) { return screen.getByRole<HTMLButtonElement>("button", { name }); }
function tick(ms: number) { act(() => vi.advanceTimersByTime(ms)); }

beforeEach(() => {
  generation++;
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(Response.json({
    safety_state: "DISARMED", session_epoch: 12, config_revision: 1,
  })));
  useStudioStore.setState(useStudioStore.getInitialState());
  studioClient.connect();
});

afterEach(() => {
  cleanup();
  studioClient.disconnect();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("routes claim, takeover and release once and prevents observer driving", () => {
  render(<App />);
  welcome(false);
  fireEvent.click(button("Claim Control"));
  welcome(false, "another");
  safety("ARMED_AUTONOMOUS", 10, "another");
  fireEvent.keyDown(window, { code: "KeyW" });
  expect(button("Safe Manual Handover").disabled).toBe(true);
  fireEvent.click(button("Force Takeover"));
  welcome();
  fireEvent.click(button("Release Control"));
  expect(Socket.current.sent).toEqual([
    { type: "lease.claim", client_id: id, force_takeover: false },
    { type: "lease.claim", client_id: id, force_takeover: true },
    { type: "lease.release", client_id: id },
  ]);
});

it("arms with private proof, blocks ROS restart in both armed modes and disarms", async () => {
  const requests = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ safety_state: "ARMED_MANUAL", session_epoch: 11,
      control_lease_id: "private", teleop_lease_ms: 250, max_v: 0.22, max_w: 0.55 }))
    .mockResolvedValueOnce(Response.json({ safety_state: "DISARMED", session_epoch: 12, config_revision: 1 }))
    .mockResolvedValueOnce(Response.json({ restarted: true, safety_state: "DISARMED", message: "OK", service_name: "ros" }));
  vi.stubGlobal("fetch", requests);
  render(<ControlPage />);
  welcome();
  const restart = button("Restart ROS Service");
  expect(restart.disabled).toBe(false);
  await act(async () => { fireEvent.click(button("Arm Manual Teleop")); });
  expect(requests.mock.calls[0][0]).toMatch(/arm-manual$/);
  expect(JSON.parse(String(requests.mock.calls[0][1]?.body))).toEqual({ client_id: id, control_lease_id: "private" });
  expect(restart.disabled).toBe(true);
  await act(async () => { fireEvent.click(button("Disarm")); });
  expect(requests.mock.calls[1][0]).toMatch(/disarm$/);
  await act(async () => { fireEvent.click(restart); });
  expect(requests.mock.calls[2][0]).toMatch(/restart-ros$/);
  safety("ARMED_AUTONOMOUS", 13);
  expect(restart.disabled).toBe(true);
});

it.each(["button", "key"])("requests zeroed autonomous handover by %s, requiring a fresh press", via => {
  vi.useFakeTimers();
  render(<ControlPage />);
  welcome();
  safety("ARMED_AUTONOMOUS");
  if (via === "key") fireEvent.keyDown(window, { code: "KeyW" });
  else fireEvent.click(button("Safe Manual Handover"));
  safety("ARMED_MANUAL", 12);
  fireEvent.keyDown(window, { code: "KeyW", repeat: true });
  tick(100);
  expect(Socket.current.sent).toEqual([{ type: "safety.manual_override", client_id: id, control_lease_id: "private" }]);
  fireEvent.keyUp(window, { code: "KeyW" });
  fireEvent.keyDown(window, { code: "KeyW" });
  tick(50);
  expect(Socket.current.sent.at(-1)).toMatchObject({ type: "teleop.cmd", v: 0.22, w: 0, session_epoch: 12 });
});

it("combines pad and keyboard, ignores typing, and stops on pointer cancellation and keyup", () => {
  vi.useFakeTimers();
  render(<ControlPage />);
  welcome();
  safety("ARMED_MANUAL");
  fireEvent.keyDown(screen.getByLabelText("Camera topic"), { code: "KeyD" });
  fireEvent.keyDown(window, { code: "KeyW" });
  const left = button("A");
  fireEvent.pointerDown(left, { pointerId: 1 });
  tick(50);
  expect(left.getAttribute("aria-pressed")).toBe("true");
  expect(Socket.current.sent[0]).toMatchObject({ type: "teleop.cmd", control_lease_id: "private", v: 0.22, w: 0.55 });
  fireEvent.pointerCancel(left, { pointerId: 1 });
  tick(50);
  expect(Socket.current.sent.at(-1)).toMatchObject({ v: 0.22, w: 0 });
  fireEvent.keyUp(window, { code: "KeyW" });
  expect(Socket.current.sent.at(-1)).toMatchObject({ v: 0, w: 0 });
});

it.each(["blur", "hidden", "unmount", "disconnect", "epoch", "state", "lease"])("never replays held motion after %s", async loss => {
  vi.useFakeTimers();
  const sendTeleop = vi.spyOn(studioClient, "sendTeleop");
  const page = render(<ControlPage />);
  welcome();
  safety("ARMED_MANUAL");
  fireEvent.keyDown(window, { code: "KeyW" });
  tick(50);
  expect(Socket.current.sent).toHaveLength(1);
  if (loss === "disconnect") {
    act(() => studioClient.disconnect());
    studioClient.connect();
    welcome();
    safety("ARMED_MANUAL", 12);
    expect(button("W").getAttribute("aria-pressed")).toBe("false");
  } else {
    await act(async () => {
      if (loss === "epoch") safety("ARMED_MANUAL", 12);
      if (loss === "state") safety("DISARMED", 12);
      if (loss === "lease") receive({
        type: "session.welcome", client_id: id, role: "observer", control_lease_id: null,
        lease_owner_client_id: "another", session_epoch: 12, config_revision: 1, safety_state: "ARMED_MANUAL",
      });
      if (loss === "blur") fireEvent.blur(window);
      if (loss === "hidden") {
        vi.spyOn(document, "hidden", "get").mockReturnValue(true);
        fireEvent(document, new Event("visibilitychange"));
      }
      if (loss === "unmount") page.unmount();
    });
    expect(sendTeleop).toHaveBeenLastCalledWith(0, 0);
    // State/lease revocation must attempt a stop, but the client rejects invalid authority.
    if (loss !== "state" && loss !== "lease") {
      expect(Socket.current.sent).toHaveLength(2);
      expect(Socket.current.sent.at(-1)).toMatchObject({ type: "teleop.cmd", v: 0, w: 0 });
    }
    if (loss !== "unmount") expect(button("W").getAttribute("aria-pressed")).toBe("false");
  }
  const count = Socket.current.sent.length;
  fireEvent.focus(window);
  fireEvent.keyDown(window, { code: "KeyW", repeat: true });
  tick(500);
  expect(Socket.current.sent).toHaveLength(count);
});

it.each(["epoch", "lease"] as const)("immediately zeros held W at the current %s without replaying it", change => {
  vi.useFakeTimers();
  render(<ControlPage />);
  welcome();
  safety("ARMED_MANUAL");
  fireEvent.keyDown(window, { code: "KeyW" });
  tick(50);
  expect(Socket.current.sent).toHaveLength(1);
  expect(Socket.current.sent[0]).toMatchObject({
    type: "teleop.cmd", v: 0.22, w: 0, session_epoch: 11, control_lease_id: "private",
  });

  if (change === "epoch") safety("ARMED_MANUAL", 12);
  else receive({
    type: "session.welcome", client_id: id, role: "controller", control_lease_id: "replacement",
    lease_owner_client_id: id, session_epoch: 11, config_revision: 1, safety_state: "ARMED_MANUAL",
  });

  // No timer advancement: the store notification itself must emit the zero.
  expect(Socket.current.readyState).toBe(Socket.OPEN);
  expect(Socket.current.sent).toHaveLength(2);
  expect(Socket.current.sent[1]).toMatchObject({
    type: "teleop.cmd", v: 0, w: 0,
    session_epoch: change === "epoch" ? 12 : 11,
    control_lease_id: change === "lease" ? "replacement" : "private",
  });
  expect(button("W").getAttribute("aria-pressed")).toBe("false");
  fireEvent.keyDown(window, { code: "KeyW", repeat: true });
  tick(500);
  expect(Socket.current.sent).toHaveLength(2);
  fireEvent.keyUp(window, { code: "KeyW" });
  fireEvent.keyDown(window, { code: "KeyW" });
  tick(50);
  expect(Socket.current.sent.at(-1)).toMatchObject({ type: "teleop.cmd", v: 0.22, w: 0 });
});

it("stops held commands on robot link loss even when the browser socket stays open", async () => {
  vi.useFakeTimers();
  render(<ControlPage />);
  welcome();
  safety("ARMED_MANUAL");
  fireEvent.keyDown(window, { code: "KeyW" });
  tick(50);
  await act(async () => {
    receive({ ...health, connected: false, rosbridge_connected: false });
    tick(150);
  });
  expect(Socket.current.sent).toHaveLength(2);
  expect(Socket.current.sent.at(-1)).toMatchObject({ v: 0, w: 0 });
  expect(button("W").getAttribute("aria-pressed")).toBe("false");
  receive(health);
  tick(100);
  expect(Socket.current.sent).toHaveLength(2);
});

it.each(["ssh_connected", "rosbridge_connected"] as const)(
  "stops on isolated %s loss and never replays motion while disarm is unconfirmed", link => {
    vi.useFakeTimers();
    // Keep the authoritative safety state armed to exercise the local deadman independently.
    const disarm = vi.spyOn(useStudioStore.getState(), "disarm").mockResolvedValue(undefined);
    render(<ControlPage />);
    welcome();
    safety("ARMED_MANUAL");
    fireEvent.keyDown(window, { code: "KeyW" });
    tick(50);
    receive(health);
    tick(50);
    expect(Socket.current.sent).toHaveLength(2);
    receive({ ...health, [link]: false });
    expect(disarm).toHaveBeenCalledOnce();
    expect(Socket.current.sent.at(-1)).toMatchObject({ v: 0, w: 0 });
    expect(button("W").disabled).toBe(true);
    fireEvent.keyDown(window, { code: "KeyA" });
    tick(100);
    expect(Socket.current.sent).toHaveLength(3);
    receive(health);
    fireEvent.keyDown(window, { code: "KeyW", repeat: true });
    tick(100);
    expect(Socket.current.sent).toHaveLength(3);
    expect(button("W").getAttribute("aria-pressed")).toBe("false");
    fireEvent.keyUp(window, { code: "KeyW" });
    fireEvent.keyDown(window, { code: "KeyW" });
    tick(50);
    expect(Socket.current.sent.at(-1)).toMatchObject({ v: 0.22, w: 0 });
  });

it("lets a second tab load the preview from robot status without claiming control", async () => {
  const requests = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
    connected: true, host: "jetauto", ssh_connected: true, rosbridge_connected: true,
    safety_state: "DISARMED", config_revision: 1,
  }));
  vi.stubGlobal("fetch", requests);
  render(<ControlPage />);
  welcome(false, "another");
  await act(async () => { fireEvent.click(button("Load preview")); });
  expect(requests.mock.calls[0][0]).toMatch(/robot\/status$/);
  expect(screen.getByAltText<HTMLImageElement>("Robot camera").src)
    .toBe("http://jetauto:8080/stream?topic=/astra_cam/rgb/image_raw&type=mjpeg");
  expect(Socket.current.sent).toEqual([]);
});

it("shows a failed preview request and allows an observer to retry without control", async () => {
  const requests = vi.fn<typeof fetch>()
    .mockRejectedValueOnce(new Error("Preview status unavailable"))
    .mockResolvedValueOnce(Response.json({
      connected: true, host: "jetauto", ssh_connected: true, rosbridge_connected: true,
      safety_state: "DISARMED", config_revision: 1,
    }));
  vi.stubGlobal("fetch", requests);
  render(<ControlPage />);
  welcome(false, "another");
  await act(async () => { fireEvent.click(button("Load preview")); });
  expect(screen.getByRole("alert").textContent).toBe("Preview status unavailable");
  expect(button("Load preview").disabled).toBe(false);
  await act(async () => { fireEvent.click(button("Load preview")); });
  expect(screen.getByAltText("Robot camera")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(requests).toHaveBeenCalledTimes(2);
  expect(requests.mock.calls.every(([url, init]) => String(url).endsWith("robot/status") && init?.method === "GET")).toBe(true);
  expect(useStudioStore.getState().isController).toBe(false);
  expect(Socket.current.sent).toEqual([]);
});

it("uses the configured MJPEG endpoint, switches topics, and warns independently of HTTP", () => {
  render(<ControlPage />);
  expect(screen.getByText(/No video signal/)).toBeTruthy();
  welcome();
  const status = { connected: true, host: "jetauto", ssh_connected: true, rosbridge_connected: true,
    safety_state: "DISARMED", config_revision: 1 } as const;
  act(() => useStudioStore.setState({ robotStatus: status }));
  const preview = () => screen.getByAltText<HTMLImageElement>("Robot camera");
  expect(preview().src).toBe("http://jetauto:8080/stream?topic=/astra_cam/rgb/image_raw&type=mjpeg");
  act(() => useStudioStore.setState({ robotStatus: { ...status, video_stream_url: "http://camera:9000/stream?topic=/old" } }));
  fireEvent.change(screen.getByLabelText("Camera topic"), { target: { value: "/astra_cam/depth/image_raw" } });
  expect(preview().src).toBe("http://camera:9000/stream?topic=/astra_cam/depth/image_raw&type=mjpeg");
  receive({ ...health, camera_status: "fault" });
  fireEvent.load(preview());
  expect(screen.getByText(/MJPEG.*ROS topic freshness/i)).toBeTruthy();
  fireEvent.error(preview());
  fireEvent.click(button("Retry stream"));
  expect(preview()).toBeTruthy();
});

it("expires ViNT guidance even without new frames and rejects other generations", () => {
  vi.useFakeTimers();
  render(<ControlPage />);
  welcome();
  safety("ARMED_AUTONOMOUS");
  const now = Date.now();
  receive({ type: "trial.status", trial_id: "trial-" + generation, profile_id: "vint", generation_id: generation,
    runner_state: "READY", close_hits: 0, confirm_frames: 2, message: "", stamp_ms: now });
  function radar(generation_id: number) {
    receive({ type: "telemetry.radar", scan: null, odom: null, extrinsics: { dx: 0, dy: 0, yaw_offset_rad: 0 },
      waypoint: { trial_id: "trial-" + generation, generation_id, dx: 0.2, dy: 0.1, hx: 1, hy: 0, stamp_ms: now, expiry_ms: now + 1200 } });
  }
  radar(generation - 1);
  expect(screen.queryByText(/ViNT waypoint/)).toBeNull();
  radar(generation);
  expect(screen.getByText(/ViNT waypoint/)).toBeTruthy();
  fireEvent.click(button("Start odom"));
  expect(screen.getByText(/Waiting for odometry/)).toBeTruthy();
  fireEvent.click(button("Robot-centric"));
  tick(1000);
  expect(screen.getByText(/ViNT waypoint/)).toBeTruthy();
  tick(1);
  expect(screen.queryByText(/ViNT waypoint/)).toBeNull();
});
