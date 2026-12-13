import { afterEach, expect, it, vi } from "vitest";
import { StudioApiError, StudioClient, resolveSessionToken } from "../src/api/studioClient";
import { createStudioStore } from "../src/stores/studioStore";
import type { RadarFrame, SafetyState, ServerFrame, TrialStatusFrame } from "../src/types/contracts";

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

it.each(["DISARMED", "FAULT_LOCKED", "ESTOP_LATCHED"] as const)(
  "cannot restore manual motion after a same-epoch WS %s", async mode => {
    const { store, client, socket } = setup();
    vi.stubGlobal("fetch", async () => Response.json({ safety_state: "ARMED_MANUAL",
      control_lease_id: "secret", session_epoch: 3, teleop_lease_ms: 250, max_v: 0.22, max_w: 0.55 }));
    const pending = store.getState().armManual();
    socket.receive(state("ARMED_MANUAL"));
    socket.receive(state(mode));
    await pending;
    expect(client.sendTeleop(0.1, 0)).toBe(false);
    expect(store.getState().safetyState).toBe(mode);
  },
);

it.each(["clear", "disarm"] as const)("keeps a same-epoch fault over delayed %s", async action => {
  const { store, socket } = setup();
  socket.receive(state(action === "clear" ? "ESTOP_LATCHED" : "ARMED_MANUAL"));
  vi.stubGlobal("fetch", async () => Response.json({
    safety_state: "DISARMED", session_epoch: 4, config_revision: 1,
  }));
  const pending = action === "clear" ? store.getState().clearLatch(true) : store.getState().disarm();
  socket.receive(state("DISARMED", 4));
  socket.receive({ ...state("FAULT_LOCKED", 4), fault_reason: "stagnant stamp" });
  await pending;
  expect(store.getState()).toMatchObject({ safetyState: "FAULT_LOCKED", faultReason: "stagnant stamp" });
});

it("rejects autonomous launch locally while E-STOP is pending", async () => {
  const { client } = setup();
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({}));
  vi.stubGlobal("fetch", fetch);
  client.sendEstop();
  await expect(client.launchProfileTrial("vint", { client_id: "tab", parameters: {} })).rejects.toThrow(/E-STOP/);
  expect(fetch).not.toHaveBeenCalled();
});

it("preserves absent radar snapshots and invalid beams at their original indices", () => {
  const { store, socket } = setup();
  const initial: RadarFrame = { type: "telemetry.radar", odom: null, scan: null, waypoint: null,
    extrinsics: { dx: 0, dy: 0, yaw_offset_rad: 0 } };
  socket.receive(initial);
  expect(store.getState().latestRadar).toEqual(initial);
  socket.receive({ ...initial, scan: { frame_id: "laser", angle_min: -1, angle_max: 1, angle_increment: 1,
    range_min: 0.1, range_max: 10, ranges: [1, null, 2], stamp_sec: 123 } });
  expect(store.getState().latestRadar?.scan?.ranges).toEqual([1, null, 2]);
});

function trial(trial_id: string, generation_id: number, runner_state = "READY"): TrialStatusFrame {
  return { type: "trial.status", trial_id, generation_id, runner_state, profile_id: "vint",
    close_hits: 0, confirm_frames: 2, message: "", stamp_ms: 123 };
}

it.each(["client", "store", "reconnect"])("remembers a REST stop before the first status via %s", async path => {
  const { client, store, socket } = setup();
  vi.stubGlobal("fetch", async () => Response.json({
    trial_id: "t-unseen", stopped: true, safety_state: "DISARMED",
  }));
  const pending = (path === "store" ? store.getState() : client).stopProfileTrial("t-unseen");
  let current = socket;
  if (path === "reconnect") {
    socket.close();
    vi.advanceTimersByTime(500);
    current = Socket.all[1];
    current.receive(welcome);
  }
  await pending;
  for (const phase of ["LOADING", "CONTEXT_FILLING", "READY"]) {
    current.receive(trial("t-unseen", 1, phase));
    expect(store.getState().activeTrial, phase).toBeNull();
  }
  current.receive(trial("other", 1));
  expect(store.getState().activeTrial).toBeNull();
  current.receive(trial("next", 2));
  expect(store.getState().activeTrial?.trial_id).toBe("next");
});

it.each(["without", "with"])(
  "closes generation 2 when safety names REST-stopped B %s an open generation 1 trial", async prior => {
    const { store, socket } = setup();
    if (prior === "with") {
      socket.receive({ ...state("ARMED_AUTONOMOUS"), active_trial_id: "A", generation_id: 1 });
    }
    vi.stubGlobal("fetch", async () => Response.json({ trial_id: "B", stopped: true, safety_state: "DISARMED" }));
    await store.getState().stopProfileTrial("B");
    expect(store.getState().activeTrial).toBeNull();
    socket.receive({ ...state("ARMED_AUTONOMOUS"), active_trial_id: "B", generation_id: 2 });
    expect(store.getState().activeTrial).toBeNull();
    socket.receive(trial("C", 2, "READY"));
    expect(store.getState().activeTrial).toBeNull();
    socket.receive(trial("B", 2, "STOPPED"));
    expect(store.getState().activeTrial).toBeNull();
    // A stale open ID can mask a missing generation closure by filtering C's first status.
    socket.receive({ ...state("ARMED_AUTONOMOUS"), active_trial_id: "C", generation_id: 2 });
    socket.receive(trial("C", 2, "READY"));
    expect(store.getState().activeTrial).toBeNull();
  },
);

it("preserves pre-arm warmup through older DISARMED broadcasts until its own generation disarms", () => {
  const { store, socket } = setup();
  socket.receive(trial("t1", 1, "LOADING"));
  expect(store.getState().activeTrial?.runner_state).toBe("LOADING");
  socket.receive(state("DISARMED"));
  expect(store.getState().activeTrial?.runner_state).toBe("LOADING");
  socket.receive(trial("t1", 1, "CONTEXT_FILLING"));
  expect(store.getState().activeTrial?.runner_state).toBe("CONTEXT_FILLING");
  socket.receive(trial("t1", 1));
  expect(store.getState().activeTrial?.runner_state).toBe("READY");
  socket.receive({ ...state("ARMED_AUTONOMOUS", 4), active_trial_id: "t1", generation_id: 1 });
  expect(store.getState().activeTrial?.runner_state).toBe("READY");
  socket.receive(trial("t1", 1));
  expect(store.getState().activeTrial?.runner_state).toBe("READY");
  socket.receive({ ...state("DISARMED", 5), generation_id: 1 });
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("t1", 1));
  expect(store.getState().activeTrial).toBeNull();
});

it("clears a closed generation even when DISARMED still names the trial", () => {
  const { store, socket } = setup();
  socket.receive(trial("t1", 1, "LOADING"));
  socket.receive({ ...state("DISARMED"), active_trial_id: "t1", generation_id: 1 });
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("t1", 1));
  expect(store.getState().activeTrial).toBeNull();
});

it.each(["ESTOP_LATCHED", "FAULT_LOCKED"] as const)("closes pre-arm warmup on generation 0 %s", mode => {
  const { store, socket } = setup();
  socket.receive(trial("t1", 1, "LOADING"));
  expect(store.getState().activeTrial?.runner_state).toBe("LOADING");
  socket.receive(state(mode));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("t1", 1));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(state("DISARMED", 4));
  socket.receive(trial("other", 1));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("t1", 2));
  expect(store.getState().activeTrial).toBeNull();
});

it.each(["ESTOP_LATCHED", "FAULT_LOCKED", "DISARMED"] as const)(
  "invalidates trial identity across %s and a subsequent clear", mode => {
    const { store, socket } = setup();
    socket.receive({ ...state("ARMED_AUTONOMOUS"), active_trial_id: "a", generation_id: 3 });
    socket.receive(trial("a", 3));
    expect(store.getState().activeTrial?.trial_id).toBe("a");
    socket.receive({ ...state(mode), generation_id: 3 });
    socket.receive(trial("a", 3));
    expect(store.getState().activeTrial).toBeNull();
    socket.receive({ ...state("DISARMED", 4), generation_id: 3 });
    socket.receive(trial("a", 3, "CONTEXT_FILLING"));
    expect(store.getState().activeTrial).toBeNull();
    socket.receive(trial("b", 4, "LOADING"));
    expect(store.getState().activeTrial?.trial_id).toBe("b");
  },
);

it("remembers a closed generation even if its first status was delayed", () => {
  const { store, socket } = setup();
  socket.receive({ ...state("DISARMED"), generation_id: 5 });
  socket.receive(trial("a", 5, "READY"));
  expect(store.getState().activeTrial).toBeNull();
});

it("closes a trial on REST disarm without waiting for a WS echo", async () => {
  const { store, socket } = setup();
  socket.receive({ ...state("ARMED_AUTONOMOUS"), generation_id: 1, active_trial_id: "a" });
  socket.receive(trial("a", 1));
  vi.stubGlobal("fetch", async () => Response.json({
    safety_state: "DISARMED", session_epoch: 4, config_revision: 1,
  }));
  await store.getState().disarm();
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("a", 1));
  expect(store.getState().activeTrial).toBeNull();
});

it("closes only the stopped trial when its REST confirmation precedes the safety broadcast", async () => {
  const { store, socket, client } = setup();
  vi.stubGlobal("fetch", async () => Response.json({ trial_id: "a", stopped: true, safety_state: "DISARMED" }));
  socket.receive(trial("a", 1));
  await client.stopProfileTrial("a");
  socket.receive(trial("a", 1, "CONTEXT_FILLING"));
  expect(store.getState().activeTrial).toBeNull();
  const duplicate = client.stopProfileTrial("a");
  socket.receive(trial("b", 2));
  await duplicate;
  expect(store.getState().activeTrial?.trial_id).toBe("b");
});

it("invalidates statuses first seen while latched even after clear", () => {
  const { store, socket } = setup();
  socket.receive(state("ESTOP_LATCHED"));
  socket.receive(trial("a", 3));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(state("DISARMED", 4));
  socket.receive(trial("a", 3));
  expect(store.getState().activeTrial).toBeNull();
});

it("remembers terminal trial IDs first reported while latched", () => {
  const { store, socket } = setup();
  socket.receive(state("FAULT_LOCKED"));
  socket.receive(trial("a", 1, "FAILED"));
  socket.receive(state("DISARMED", 4));
  socket.receive(trial("a", 2));
  expect(store.getState().activeTrial).toBeNull();
});

it("still invalidates pre-arm warmup when manual control takes over", () => {
  const { store, socket } = setup();
  socket.receive(trial("a", 1, "LOADING"));
  socket.receive(state("ARMED_MANUAL"));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("a", 1));
  expect(store.getState().activeTrial).toBeNull();
});

it("clears an older warmup immediately when a newer trial stops", () => {
  const { store, socket } = setup();
  const loading = trial("a", 1, "LOADING");
  socket.receive(loading);
  expect(store.getState().activeTrial).toEqual(loading);
  socket.receive(trial("b", 2, "STOPPED"));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("a", 1, "READY"));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("a", 1, "STOPPED"));
  expect(store.getState().activeTrial).toBeNull();
});

it("preserves a newer ready trial through delayed stop and ready frames", () => {
  const { store, socket } = setup();
  const ready = trial("b", 2, "READY");
  socket.receive(ready);
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(trial("a", 1, "STOPPED"));
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(trial("a", 1, "READY"));
  expect(store.getState().activeTrial).toEqual(ready);
});

it.each([1, 2])("retires the previous ID from generation %i when another trial takes over generation 2", generation => {
  const { store, socket } = setup();
  socket.receive(trial("a", generation, "LOADING"));
  const ready = trial("b", 2);
  socket.receive(ready);
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(trial("a", generation));
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(trial("a", 3));
  expect(store.getState().activeTrial).toBeNull();
});

it.each(["before", "after"] as const)("preserves B when A stops %s B's first READY in generation 2", timing => {
  const { store, socket } = setup();
  const armed = { ...state("ARMED_AUTONOMOUS"), active_trial_id: "B", generation_id: 2 };
  const ready = trial("B", 2, "READY");
  socket.receive(trial("A", 2, "LOADING"));
  socket.receive(armed);
  expect(store.getState().activeTrial).toBeNull();
  if (timing === "after") {
    socket.receive(ready);
    expect(store.getState().activeTrial).toEqual(ready);
  }
  socket.receive(trial("A", 2, "STOPPED"));
  expect(store.getState().activeTrial).toEqual(timing === "after" ? ready : null);
  socket.receive(ready);
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(armed);
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(ready);
  expect(store.getState().activeTrial).toEqual(ready);

  socket.receive(trial("B", 2, "STOPPED"));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(ready);
  expect(store.getState().activeTrial).toBeNull();
});

it("ignores a stale safety announcement naming the retired ID before and after B is ready", () => {
  const { store, socket } = setup();
  const stale = { ...state("ARMED_AUTONOMOUS"), active_trial_id: "A", generation_id: 2 };
  const ready = trial("B", 2, "READY");
  socket.receive(trial("A", 2, "LOADING"));
  socket.receive({ ...stale, active_trial_id: "B" });
  socket.receive(stale);
  socket.receive(trial("other", 2));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(ready);
  expect(store.getState().activeTrial).toEqual(ready);
  socket.receive(stale);
  expect(store.getState().activeTrial).toEqual(ready);
});

it("rejects stale and mismatched statuses without clearing a newer trial", () => {
  const { store, socket } = setup();
  socket.receive(trial("a", 1));
  socket.receive({ ...state("ARMED_AUTONOMOUS"), active_trial_id: "b", generation_id: 2 });
  socket.receive(trial("other", 2));
  expect(store.getState().activeTrial).toBeNull();
  socket.receive(trial("b", 2));
  socket.receive(trial("a", 1, "LOADING"));
  expect(store.getState().activeTrial?.trial_id).toBe("b");
  socket.receive(trial("a", 1, "FAULT"));
  expect(store.getState().activeTrial?.trial_id).toBe("b");
});

it.each([
  "REACHED_GOAL", "FAULT", "STOPPED", "CANCELLED", "FAILED", "FAILED_RECORDING", "disconnect",
])("ignores late READY after %s", end => {
  const { store, socket } = setup();
  socket.receive(trial("a", 1, "LOADING"));
  expect(store.getState().activeTrial?.trial_id).toBe("a");
  let current = socket;
  if (end === "disconnect") {
    socket.close();
    vi.advanceTimersByTime(500);
    current = Socket.all[1];
    current.receive(welcome);
  } else {
    socket.receive(trial("a", 1, end));
  }
  expect(store.getState().activeTrial).toBeNull();
  current.receive(trial("a", 1));
  expect(store.getState().activeTrial).toBeNull();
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
