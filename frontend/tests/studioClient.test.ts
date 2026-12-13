import { afterEach, expect, it, vi } from "vitest";
import { StudioApiError, StudioClient, resolveSessionToken } from "../src/api/studioClient";
import { createStudioStore } from "../src/stores/studioStore";
import type { SafetyState, ServerFrame } from "../src/types/contracts";

class Socket {
  static OPEN = 1;
  static all: Socket[] = [];
  readyState = 1;
  sent: unknown[] = [];
  onclose?: () => void;
  onmessage?: (event: {data: string}) => void;
  constructor(readonly url: string) { Socket.all.push(this); }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  receive(frame: ServerFrame) { this.onmessage?.({ data: JSON.stringify(frame) }); }
  close() { this.readyState = 3; this.onclose?.(); }
}

const welcome = {
  type: "session.welcome", client_id: "tab", role: "controller", control_lease_id: "secret",
  lease_owner_client_id: "tab", session_epoch: 2, config_revision: 1, safety_state: "DISARMED",
} as const;

function state(safety_state: SafetyState, session_epoch = 3) {
  return {
    type: "safety.state", safety_state, session_epoch, config_revision: 1, stamp_ms: 123,
    lease_owner_client_id: "tab", control_lease_id: null, competing_publishers: [],
    generation_id: 0, active_trial_id: null, fault_reason: null,
  } as const satisfies ServerFrame;
}

function setup() {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", Socket);
  const client = new StudioClient({ clientId: "tab", token: "a+b" });
  const store = createStudioStore(client);
  client.connect();
  const socket = Socket.all[0];
  socket.receive(welcome);
  return { client, socket, store };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  Socket.all = [];
  sessionStorage.clear();
  history.replaceState(null, "", "/");
  delete window.__JETAUTO_TOKEN__;
});

it("scrubs token, keeps route and history, supports reload and injected credentials", () => {
  history.replaceState({ x: 1 }, "", "/studio?token=a%2Bb&view=1#plot");
  expect(resolveSessionToken()).toBe("a+b");
  expect(location.search + location.hash).toBe("?view=1#plot");
  expect(history.state).toEqual({ x: 1 });
  expect(resolveSessionToken()).toBe("a+b");
  window.__JETAUTO_TOKEN__ = "injected";
  expect(resolveSessionToken()).toBe("injected");
});

it("authenticates protected requests only, escapes path ids and parses errors", async () => {
  const api = new StudioClient({ token: "demo" });
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(Response.json({ status: "ok" }))
    .mockResolvedValueOnce(Response.json({ detail: "missing", code: "NOT_FOUND" }, { status: 404 }));
  vi.stubGlobal("fetch", fetch);
  await api.getSystemHealth();
  expect(new Headers(fetch.mock.calls[0][1]?.headers).has("Authorization")).toBe(false);
  const result = api.getProfile("a/b");
  await expect(result).rejects.toBeInstanceOf(StudioApiError);
  await expect(result).rejects.toMatchObject({ status: 404, message: "missing", code: "NOT_FOUND" });
  expect(String(fetch.mock.calls[1][0])).toBe("http://127.0.0.1:8000/api/profiles/a%2Fb");
  expect(new Headers(fetch.mock.calls[1][1]?.headers).get("Authorization")).toBe("Bearer demo");
});

it("uploads multipart weights with a browser boundary and downloads binary artifacts", async () => {
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(Response.json({})).mockResolvedValueOnce(new Response("png"));
  vi.stubGlobal("fetch", fetch);
  const api = new StudioClient({ token: "demo" });
  await api.uploadProfileWeight("vint", { file: new File(["xx"], "weights.pt"), model_key: "demo" });
  const init = fetch.mock.calls[0][1];
  expect(new Headers(init?.headers).has("Content-Type")).toBe(false);
  expect((init?.body as FormData).get("model_key")).toBe("demo");
  expect((await api.getEvalArtifact("job", "plot.png")).size).toBe(3);
});

it.each(["ARMED_MANUAL", "ARMED_AUTONOMOUS", "ESTOP_LATCHED", "FAULT_LOCKED"] as const)(
  "revokes lease immediately and reconciles %s on disconnect", mode => {
    const { client, socket, store } = setup();
    expect(String(socket.url)).toBe("ws://127.0.0.1:8000/ws?token=a%2Bb&client_id=tab");
    socket.receive(state(mode));
    expect(store.getState()).toMatchObject({ safetyState: mode, controlLeaseId: "secret", isController: true });
    socket.close();
    const expected = mode.startsWith("ARMED") ? "DISARMED" : mode;
    expect(store.getState()).toMatchObject({ safetyState: expected, role: "observer",
      controlLeaseId: null, isController: false, wsConnected: false });
    expect(client.sendTeleop(0.1, 0)).toBe(false);
    vi.advanceTimersByTime(1000);
    expect(Socket.all).toHaveLength(2);
    expect(Socket.all[1].sent).toEqual([]);
    client.disconnect();
    vi.advanceTimersByTime(60000);
    expect(Socket.all).toHaveLength(2);
  },
);

it("forwards private proof on arm, teleop, override and clear, never from broadcast", async () => {
  const { client, socket, store } = setup();
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(Response.json({ safety_state: "ARMED_MANUAL", control_lease_id: "renewed",
      session_epoch: 3, teleop_lease_ms: 250, max_v: 0.22, max_w: 0.55 }))
    .mockResolvedValueOnce(Response.json({ safety_state: "DISARMED", session_epoch: 6, config_revision: 1 }));
  vi.stubGlobal("fetch", fetch);
  await store.getState().armManual();
  expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({ client_id: "tab", control_lease_id: "secret" });
  client.sendTeleop(0.2, 0);
  client.sendTeleop(0, 0);
  expect(socket.sent).toMatchObject([
    { type: "teleop.cmd", control_lease_id: "renewed", session_epoch: 3, seq: 1, v: 0.2 },
    { type: "teleop.cmd", seq: 2, v: 0, w: 0 },
  ]);
  socket.receive(state("ARMED_AUTONOMOUS", 4));
  client.sendManualOverride();
  expect(socket.sent.at(-1)).toEqual({ type: "safety.manual_override", client_id: "tab", control_lease_id: "renewed" });
  socket.receive(state("FAULT_LOCKED", 5));
  await expect(store.getState().clearLatch(false)).rejects.toThrow();
  await store.getState().clearLatch(true);
  expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({
    client_id: "tab", control_lease_id: "renewed", keys_idle: true, confirm_clear: true,
  });
  expect(store.getState().safetyState).toBe("DISARMED");
});

it("ignores an in-flight arm response after WS loss", async () => {
  const { store, socket } = setup();
  vi.stubGlobal("fetch", async () => Response.json({ safety_state: "ARMED_MANUAL",
    control_lease_id: "old", session_epoch: 3, teleop_lease_ms: 250, max_v: 0.22, max_w: 0.55 }));
  const pending = store.getState().armManual();
  socket.close();
  await pending;
  expect(store.getState()).toMatchObject({ safetyState: "DISARMED", controlLeaseId: null });
});

it("allows observer E-STOP, rejects motion and falls back to REST offline", async () => {
  const { client, socket, store } = setup();
  socket.receive({ ...state("ARMED_MANUAL"), lease_owner_client_id: "other", control_lease_id: "foreign" });
  expect(store.getState().controlLeaseId).toBeNull();
  expect(client.sendTeleop(0.1, 0)).toBe(false);
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({
    safety_state: "ESTOP_LATCHED", session_epoch: 5, config_revision: 2,
  }));
  vi.stubGlobal("fetch", fetch);
  const pending = store.getState().triggerEstop();
  expect(socket.sent[0]).toMatchObject({ type: "safety.estop", client_id: "tab" });
  socket.receive({ ...state("ESTOP_LATCHED", 4), lease_owner_client_id: "other" });
  await pending;
  expect(fetch).not.toHaveBeenCalled();
  socket.close();
  await store.getState().triggerEstop();
  expect(String(fetch.mock.calls[0][0])).toBe("http://127.0.0.1:8000/api/safety/estop");
  expect(fetch.mock.calls[0][1]?.method).toBe("POST");
  expect(store.getState().safetyState).toBe("ESTOP_LATCHED");
});

it("bounds console history and keeps newest lines", () => {
  const { store, socket } = setup();
  for (let i = 0; i < 1500; i++) socket.receive({
    type: "console.log", line: String(i), role: "model", job_id: "trial", stream: "stdout", stamp_ms: i,
  });
  expect(store.getState().consoleLogs.length).toBeLessThan(1500);
  expect(store.getState().consoleLogs.at(-1)?.line).toBe("1499");
});

it("inhibits drive immediately and uses REST if a queued E-STOP is never confirmed", async () => {
  const { client, socket, store } = setup();
  socket.receive(state("ARMED_MANUAL"));
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({
    safety_state: "ESTOP_LATCHED", session_epoch: 4, config_revision: 2,
  }));
  vi.stubGlobal("fetch", fetch);
  const pending = store.getState().triggerEstop();
  expect(client.sendTeleop(0.1, 0)).toBe(false);
  expect(socket.sent).toHaveLength(1);
  await vi.advanceTimersByTimeAsync(250);
  await pending;
  expect(fetch).toHaveBeenCalledOnce();
  expect(store.getState().safetyState).toBe("ESTOP_LATCHED");
});

it("falls back immediately on close during an E-STOP", async () => {
  const { socket, store } = setup();
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({
    safety_state: "ESTOP_LATCHED", session_epoch: 4, config_revision: 2,
  }));
  vi.stubGlobal("fetch", fetch);
  const pending = store.getState().triggerEstop();
  socket.close();
  await pending;
  expect(fetch).toHaveBeenCalledOnce();
  expect(store.getState()).toMatchObject({ safetyState: "ESTOP_LATCHED", wsConnected: false });
});

it("retries with backoff and rejects stale sockets, stale epochs and foreign welcomes", () => {
  const { socket, store } = setup();
  socket.close();
  vi.advanceTimersByTime(500);
  Socket.all[1].close();
  vi.advanceTimersByTime(999);
  expect(Socket.all).toHaveLength(2);
  vi.advanceTimersByTime(1);
  const current = Socket.all[2];
  current.receive({ ...welcome, client_id: "another" });
  expect(store.getState().controlLeaseId).toBeNull();
  current.receive({ ...welcome, safety_state: "FAULT_LOCKED", session_epoch: 8 });
  current.receive(state("ARMED_MANUAL", 7));
  socket.receive(state("ARMED_MANUAL", 10));
  expect(store.getState()).toMatchObject({ safetyState: "FAULT_LOCKED", sessionEpoch: 8 });
});

it("sends bound ping, release and claim frames without retaining a released proof", () => {
  const { client, socket, store } = setup();
  client.sendPing();
  client.releaseLease();
  client.claimLease();
  expect(socket.sent).toMatchObject([
    { type: "ping", client_mono_ms: 0 },
    { type: "lease.release", client_id: "tab" },
    { type: "lease.claim", client_id: "tab", force_takeover: false },
  ]);
  expect(store.getState().controlLeaseId).toBeNull();
});

it("does not authorize an unrecognized safety state", () => {
  const { socket, store } = setup();
  socket.receive(state("ARMED_MANUAL"));
  socket.onmessage?.({ data: JSON.stringify({ ...state("DISARMED", 4), safety_state: "unexpected" }) });
  expect(store.getState()).toMatchObject({ safetyState: "DISARMED", isController: false });
});

it("never issues a ROS restart while armed", async () => {
  const { socket, store } = setup();
  socket.receive(state("ARMED_AUTONOMOUS"));
  const fetch = vi.fn<typeof globalThis.fetch>();
  vi.stubGlobal("fetch", fetch);
  await expect(store.getState().restartRos()).rejects.toThrow(/disarm/i);
  expect(fetch).not.toHaveBeenCalled();
});
