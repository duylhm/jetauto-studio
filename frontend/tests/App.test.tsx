import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { clearPanelExtensions, registerPanelExtension } from "../src/extensions/registry";
import { studioClient } from "../src/stores/studioStore";

afterEach(() => {
  cleanup();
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

it("requires confirmation and released drive keys to clear a live latch", async () => {
  class Socket {
    static current: Socket;
    onmessage?: (event: MessageEvent<string>) => void;
    constructor() { Socket.current = this; }
    close() {}
  }
  vi.stubGlobal("WebSocket", Socket);
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({
    safety_state: "DISARMED", session_epoch: 12, config_revision: 1,
  }));
  vi.stubGlobal("fetch", fetch);
  render(<App />);
  const id = studioClient.session.clientId;
  act(() => {
    Socket.current.onmessage?.(new MessageEvent("message", { data: JSON.stringify({
      type: "session.welcome", client_id: id, role: "controller", control_lease_id: "private",
      lease_owner_client_id: id, session_epoch: 11, config_revision: 1, safety_state: "ESTOP_LATCHED",
    }) }));
  });
  fireEvent.keyDown(window, { code: "KeyW" });
  fireEvent.click(screen.getByText("Clear Latch"));
  fireEvent.click(screen.getByText("Confirm clear"));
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
