import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { clearPanelExtensions, registerPanelExtension } from "../src/extensions/registry";
import { studioClient } from "../src/stores/studioStore";
import type { RobotHealthFrame, ServerFrame } from "../src/types/contracts";

class Socket {
  static current: Socket;
  onmessage?: (event: MessageEvent<string>) => void;
  constructor() { Socket.current = this; }
  close() {}
  static receive(frame: ServerFrame) {
    act(() => Socket.current.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) })));
  }
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearPanelExtensions();
});

it("keeps one E-STOP across workspaces and renders the selected extension", () => {
  vi.stubGlobal("WebSocket", class { close() {} });
  registerPanelExtension({ id: "custom", component: () => <div>Custom visualizer</div> });
  render(<App extensionId="custom" />);
  const stop = screen.getByRole("button", { name: /E-STOP/ });
  expect(screen.getByText("Custom visualizer")).toBeTruthy();
  expect(screen.getByLabelText(/SSH host/i)).toBeTruthy();
  for (const name of ["Models & Profiles", "Bags & Sync", "Evaluation", "Live Control"]) {
    fireEvent.click(screen.getByRole("tab", { name }));
    expect(screen.getByRole("tab", { selected: true }).textContent).toContain(name);
    expect(screen.getByRole("button", { name: /E-STOP/ })).toBe(stop);
  }
});

function renderSession(safety_state: "DISARMED" | "ESTOP_LATCHED") {
  vi.stubGlobal("WebSocket", Socket);
  render(<App />);
  const id = studioClient.session.clientId;
  Socket.receive({
    type: "session.welcome", client_id: id, role: "controller", control_lease_id: "private",
    lease_owner_client_id: id, session_epoch: 11, config_revision: 1, safety_state,
  });
  return id;
}

const health: RobotHealthFrame = {
  type: "robot.health", connected: true, ssh_connected: true, rosbridge_connected: true,
  camera_hz: 25, camera_age_sec: 0.04, camera_status: "healthy", mem_available_mib: 1000,
  swap_free_mib: 500, disk_free_mib: 4000, disk_status: "ok", wifi_ssid: null, stamp_ms: 123,
};

it("keeps the camera fault through the backend recovery window", () => {
  renderSession("DISARMED");
  Socket.receive({ ...health, camera_status: "fault" });
  expect(screen.getByTestId("camera-health-badge").dataset.status).toBe("fault");
  Socket.receive(health);
  expect(screen.getByTestId("camera-health-badge").dataset.status).toBe("healthy");
});

it("adds elapsed monotonic time to camera age and resets it on receipt", () => {
  vi.useFakeTimers();
  renderSession("DISARMED");
  act(() => vi.advanceTimersByTime(2000));
  Socket.receive({ ...health, camera_age_sec: 0.8 });
  const badge = screen.getByTestId("camera-health-badge");
  expect(badge.dataset.status).toBe("healthy");
  act(() => vi.advanceTimersByTime(250));
  expect(badge.dataset.status).toBe("fault");
  Socket.receive(health);
  expect(badge.dataset.status).toBe("healthy");
  act(() => vi.advanceTimersByTime(1600));
  expect(badge.dataset.status).toBe("fault");
});

it("marks the workspace camera stream offline when health broadcasts stop", () => {
  vi.useFakeTimers();
  renderSession("DISARMED");
  Socket.receive(health);
  const stream = screen.getByText("Camera stream").nextElementSibling;
  expect(stream?.textContent).toBe("Online");
  act(() => vi.advanceTimersByTime(1600));
  expect(stream?.textContent).toBe("Offline");
});

it.each(["held", "blur", "hidden"])("requires focused key release to clear a latch after %s", async loss => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({
    safety_state: "DISARMED", session_epoch: 12, config_revision: 1,
  }));
  vi.stubGlobal("fetch", fetch);
  const id = renderSession("ESTOP_LATCHED");
  fireEvent.keyDown(window, { code: "KeyW" });
  if (loss === "blur") {
    fireEvent.blur(window);
    fireEvent.focus(window);
  } else if (loss === "hidden") {
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    fireEvent(document, new Event("visibilitychange"));
    fireEvent.keyUp(window, { code: "KeyW" });
    hidden.mockReturnValue(false);
    fireEvent(document, new Event("visibilitychange"));
  }
  fireEvent.click(screen.getByText("Clear Latch"));
  fireEvent.click(screen.getByText("Confirm clear"));
  expect(fetch).not.toHaveBeenCalled();
  expect(await screen.findByText(/Release drive keys/)).toBeTruthy();
  fireEvent.keyUp(window, { code: "KeyW" });
  fireEvent.click(screen.getByText("Clear Latch"));
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Confirm clear"));
  expect(await screen.findByText("DISARMED")).toBeTruthy();
  expect(screen.queryByText(/Release drive keys/)).toBeNull();
  expect(fetch).toHaveBeenCalledOnce();
  expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({
    client_id: id, control_lease_id: "private", keys_idle: true, confirm_clear: true,
  });
});
