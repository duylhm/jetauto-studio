import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModelsPage } from "../src/pages/ModelsPage";
import { BagsPage } from "../src/pages/BagsPage";
import { ConsoleViewer } from "../src/components/ConsoleViewer";
import { studioClient, useStudioStore } from "../src/stores/studioStore";
import { bag, health, profile } from "./task10Fixtures";
import type { BagSessionListResponse, BagSessionRecord, ServerFrame } from "../src/types/contracts";

class BagSocket {
  static current: BagSocket;
  onmessage?: (event: MessageEvent<string>) => void;
  constructor() { BagSocket.current = this; }
  close() {}
  receive(frame: ServerFrame) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

beforeEach(() => {
  useStudioStore.setState({ isController: true, controlLeaseId: "private-lease", safetyState: "DISARMED", wsConnected: true,
    robotHealth: health, activeTrial: null, consoleLogs: [], bagSessions: [], bagPresets: [] });
});
afterEach(() => { cleanup(); studioClient.disconnect(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
function models() {
  vi.spyOn(studioClient, "listProfiles").mockResolvedValue({ profiles: [profile] });
  vi.spyOn(studioClient, "getProfile").mockResolvedValue(profile);
  vi.spyOn(studioClient, "getProfileDynamicOptions").mockResolvedValue({ source: "robot:models", options: [{ label: "ViNT", value: "vint" }] });
  vi.spyOn(studioClient, "getRobotParams").mockResolvedValue({ max_v: 0.22, max_w: 0.55, frame_rate: 4, editable: true, config_revision: 1, robot_yaml_path: "/robot.yaml" });
}
it("uploads .pth weights with receipt, resolves options, launches with lease proof and stops trial", async () => {
  models();
  const upload = vi.spyOn(studioClient, "uploadProfileWeight").mockResolvedValue({ model_key: "test", remote_path: "/test.pth", sha256: "abc123", size_bytes: 100, registered_in_models_yaml: true, robot_free_mib_after: 1600 });
  const launch = vi.spyOn(studioClient, "launchProfileTrial").mockResolvedValue({ trial_id: "trial-1", profile_id: profile.id, generation_id: 1, safety_state: "ARMED_AUTONOMOUS", started_at: "now" });
  const stop = vi.spyOn(studioClient, "stopProfileTrial").mockImplementation(async () => {
    useStudioStore.setState({ activeTrial: null });
    return { trial_id: "trial-1", stopped: true, safety_state: "DISARMED" };
  });
  render(<ModelsPage />);
  expect(await screen.findByLabelText("Model")).toBeTruthy();
  const file = new File(["weights"], "test.pth");
  fireEvent.change(screen.getByLabelText("Weight file"), { target: { files: [file] } });
  fireEvent.change(screen.getByLabelText("Model key"), { target: { value: "test" } });
  fireEvent.click(screen.getByText("Upload weight"));
  expect(await screen.findByText(/SHA-256: abc123/)).toBeTruthy();
  expect(screen.getByText(/1600 MiB/)).toBeTruthy();
  expect(upload).toHaveBeenCalledWith(profile.id, { file, model_key: "test", model_type: "vint" });
  fireEvent.click(screen.getByText("Launch"));
  await waitFor(() => expect(launch).toHaveBeenCalledWith(profile.id, expect.objectContaining({ client_id: useStudioStore.getState().clientId, control_lease_id: "private-lease" })));
  act(() => useStudioStore.setState({ activeTrial: { type: "trial.status", trial_id: "trial-1", profile_id: profile.id,
    generation_id: 1, runner_state: "READY", close_hits: 0, confirm_frames: 2, message: "Ready", stamp_ms: 1 } }));
  fireEvent.click(await screen.findByText("Stop Trial"));
  await waitFor(() => expect(stop).toHaveBeenCalledWith("trial-1"));
  await waitFor(() => expect(screen.queryByText("Stop Trial")).toBeNull());
});
it.each(["ARMED_MANUAL", "ARMED_AUTONOMOUS", "FAULT_LOCKED", "ESTOP_LATCHED"] as const)("locks Robot Params in %s", async safetyState => {
  models(); useStudioStore.setState({ safetyState }); render(<ModelsPage />);
  await screen.findByLabelText("max_v (m/s)");
  expect(screen.getByLabelText("max_v (m/s)").closest("fieldset")).toHaveProperty("disabled", true);
  expect(screen.getByText("Save Robot Params")).toHaveProperty("disabled", true);
});
it("locks observer params and validates the motion envelope before saving", async () => {
  models();
  const update = vi.spyOn(studioClient, "updateRobotParams").mockResolvedValue({ max_v: 0.1, max_w: 0.5, frame_rate: 5, editable: true, config_revision: 2, robot_yaml_path: "/robot.yaml" });
  render(<ModelsPage />); await screen.findByLabelText("max_v (m/s)");
  for (const [label, value] of [["max_v (m/s)", "0.23"], ["max_w (rad/s)", "0.09"], ["frame_rate (Hz)", "11"]]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
    expect(screen.getByText("Save Robot Params")).toHaveProperty("disabled", true);
  }
  for (const [label, value] of [["max_v (m/s)", "0.1"], ["max_w (rad/s)", "0.5"], ["frame_rate (Hz)", "5"]]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.click(screen.getByText("Save Robot Params"));
  await waitFor(() => expect(update).toHaveBeenCalledWith({ max_v: 0.1, max_w: 0.5, frame_rate: 5 }));
  act(() => useStudioStore.setState({ isController: false }));
  expect(screen.getByText("Save Robot Params")).toHaveProperty("disabled", true);
});
it("refreshes params editing permission on disarm without remounting the page", async () => {
  models();
  vi.mocked(studioClient.getRobotParams).mockResolvedValueOnce({ max_v: 0.22, max_w: 0.55, frame_rate: 4, editable: false, config_revision: 1, robot_yaml_path: "/robot.yaml" });
  useStudioStore.setState({ safetyState: "ARMED_AUTONOMOUS" });
  render(<ModelsPage />);
  await screen.findByLabelText("Model");
  expect(screen.getByText("Save Robot Params")).toHaveProperty("disabled", true);
  act(() => useStudioStore.setState({ safetyState: "DISARMED" }));
  await waitFor(() => expect(screen.getByText("Save Robot Params")).toHaveProperty("disabled", false));
});
it("renders live bag states, verification receipts and observer recording locks", async () => {
  vi.spyOn(studioClient, "listBagSessions").mockResolvedValue({ sessions: [bag], presets: [] });
  render(<BagsPage />);
  expect(await screen.findByText("RECORDING")).toBeTruthy();
  act(() => useStudioStore.setState({ bagSessions: [{ ...bag, state: "VERIFIED", remote_sha256: "abc", local_sha256: "abc", message_count: 21 }], isController: false }));
  expect(screen.getByText("VERIFIED")).toBeTruthy(); expect(screen.getByText("21 messages")).toBeTruthy();
  expect(screen.getByText("Remote SHA-256: abc")).toBeTruthy(); expect(screen.getByText("Local SHA-256: abc")).toBeTruthy();
  expect(screen.queryByText("Stop & Sync")).toBeNull(); expect(screen.getByText("Start Recording")).toHaveProperty("disabled", true);
});
it("replaces cached recording with the recovery snapshot and preserved robot-copy guidance", async () => {
  useStudioStore.setState({ bagSessions: [bag] });
  vi.spyOn(studioClient, "listBagSessions").mockResolvedValue({
    sessions: [{ ...bag, state: "RECOVERY_NEEDED", error_message: "Index corrupt", remote_deleted: false }], presets: [],
  });
  render(<BagsPage />);
  expect(screen.getByText("Stop & Sync")).toBeTruthy();
  expect(await screen.findByText("RECOVERY_NEEDED", { selector: ".state-pill" })).toBeTruthy();
  expect(screen.queryByText("RECORDING")).toBeNull();
  expect(screen.queryByText("Stop & Sync")).toBeNull();
  expect(screen.getByRole("alert")).toHaveProperty("textContent", expect.stringMatching(/NOT deleted.*preserved intact.*Index corrupt/));
  expect(useStudioStore.getState().bagSessions).toHaveLength(1);
  expect(useStudioStore.getState().bagSessions[0].session_id).toBe("bag-1");
});
it.each(["VERIFIED", "CLEANUP_DONE"] as const)("preserves live %s received while an older transferring snapshot is in flight", async state => {
  vi.stubGlobal("WebSocket", BagSocket);
  studioClient.connect();
  useStudioStore.setState({ bagSessions: [bag] });
  let resolveSnapshot!: (snapshot: BagSessionListResponse) => void;
  vi.spyOn(studioClient, "listBagSessions").mockReturnValue(new Promise(resolve => { resolveSnapshot = resolve; }));
  render(<BagsPage />);
  act(() => BagSocket.current.receive({ type: "bag.state", session: {
    ...bag, state, remote_sha256: "abc", local_sha256: "abc", message_count: 21,
  } }));
  expect(screen.getByText(state)).toBeTruthy();
  await act(async () => resolveSnapshot({ sessions: [{ ...bag, state: "TRANSFERRING" }], presets: [] }));
  expect(screen.getByText(state)).toBeTruthy();
  expect(screen.getByText("21 messages")).toBeTruthy();
  expect(screen.queryByText("TRANSFERRING")).toBeNull();
  expect(screen.queryByText("Stop & Sync")).toBeNull();
});
it.each<{
  scenario: string; live: Partial<BagSessionRecord>; snapshot: Partial<BagSessionRecord>; expected: "Live bag" | "Snapshot bag";
}>([
  { scenario: "same-state live metadata wins without timestamps", live: { state: "VERIFIED" }, snapshot: { state: "VERIFIED" }, expected: "Live bag" },
  { scenario: "same-state live metadata wins with equal timestamps", live: { state: "VERIFIED", updated_at: "2026-12-14T10:01:00Z" }, snapshot: { state: "VERIFIED", updated_at: "2026-12-14T10:01:00Z" }, expected: "Live bag" },
  { scenario: "a later REST lifecycle stage beats an earlier live event", live: { state: "TRANSFERRING" }, snapshot: { state: "VERIFIED" }, expected: "Snapshot bag" },
  { scenario: "a newer REST timestamp beats a delayed live event", live: { state: "RECOVERY_NEEDED", updated_at: "2026-12-14T10:00:00Z" }, snapshot: { state: "VERIFIED", updated_at: "2026-12-14T10:01:00Z" }, expected: "Snapshot bag" },
  { scenario: "a newer live timestamp preserves the recovery outcome", live: { state: "RECOVERY_NEEDED", updated_at: "2026-12-14T10:01:00Z" }, snapshot: { state: "VERIFIED", updated_at: "2026-12-14T10:00:00Z" }, expected: "Live bag" },
  { scenario: "invalid timestamps fall back to lifecycle progress", live: { state: "VERIFIED", updated_at: "invalid" }, snapshot: { state: "TRANSFERRING", updated_at: "2026-12-14T10:01:00Z" }, expected: "Live bag" },
])("reconciles in-flight snapshots: $scenario", async ({ live, snapshot, expected }) => {
  vi.stubGlobal("WebSocket", BagSocket);
  studioClient.connect();
  let resolveSnapshot!: (snapshot: BagSessionListResponse) => void;
  vi.spyOn(studioClient, "listBagSessions").mockReturnValue(new Promise(resolve => { resolveSnapshot = resolve; }));
  render(<BagsPage />);
  act(() => BagSocket.current.receive({ type: "bag.state", session: { ...bag, ...live, filename: "Live bag" } }));
  await act(async () => resolveSnapshot({ sessions: [{ ...bag, ...snapshot, filename: "Snapshot bag" }], presets: [] }));
  expect(screen.getByText(expected, { selector: "td strong" })).toBeTruthy();
  expect(screen.queryByText(expected === "Live bag" ? "Snapshot bag" : "Live bag", { selector: "td strong" })).toBeNull();
});
it("refreshes a pre-request WS record despite an unrelated in-flight bag event", async () => {
  vi.stubGlobal("WebSocket", BagSocket);
  studioClient.connect();
  act(() => BagSocket.current.receive({ type: "bag.state", session: { ...bag, state: "VERIFIED", filename: "Cached bag" } }));
  let resolveSnapshot!: (snapshot: BagSessionListResponse) => void;
  vi.spyOn(studioClient, "listBagSessions").mockReturnValue(new Promise(resolve => { resolveSnapshot = resolve; }));
  render(<BagsPage />);
  act(() => BagSocket.current.receive({ type: "bag.state", session: { ...bag, session_id: "bag-2", filename: "Second bag" } }));
  await act(async () => resolveSnapshot({ sessions: [{ ...bag, state: "VERIFIED", filename: "Refreshed bag" }], presets: [] }));
  expect(screen.getByText("Refreshed bag")).toBeTruthy();
  expect(screen.queryByText("Cached bag")).toBeNull();
  expect(screen.getByText("Second bag")).toBeTruthy();
});
it("filters ring-buffer console output by role and stream and clears logs", () => {
  useStudioStore.setState({ consoleLogs: [
    { type: "console.log", job_id: "1", role: "model", stream: "stdout", line: "inference ready", stamp_ms: 1 },
    { type: "console.log", job_id: "1", role: "recorder", stream: "stderr", line: "recorder warning", stamp_ms: 2 },
  ] }); render(<ConsoleViewer />);
  fireEvent.change(screen.getByLabelText("Console role"), { target: { value: "recorder" } });
  expect(screen.queryByText(/inference ready/)).toBeNull(); expect(screen.getByText(/recorder warning/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Console stream"), { target: { value: "stdout" } });
  expect(screen.queryByText(/recorder warning/)).toBeNull();
  fireEvent.click(screen.getByText("Clear console")); expect(useStudioStore.getState().consoleLogs).toHaveLength(0);
});
it("shows preset bandwidth, browses, records then syncs and preserves recovery copy", async () => {
  vi.spyOn(studioClient, "listBagSessions").mockResolvedValue({ sessions: [], presets: [{ id: "rgb", label: "RGB", topics: ["/scan"], estimated_mb_per_min: 120, bandwidth_warning: "High bandwidth" }] });
  vi.spyOn(studioClient, "pickLocalFolder").mockResolvedValue({ selected_path: "C:/bags", cancelled: false });
  const start = vi.spyOn(studioClient, "startBagRecording").mockResolvedValue(bag);
  const stop = vi.spyOn(studioClient, "stopAndSyncBagSession").mockResolvedValue({ ...bag, state: "RECOVERY_NEEDED", error_message: "Index check failed", remote_deleted: false });
  render(<BagsPage />);
  expect(await screen.findByText(/120 MB\/min/)).toBeTruthy(); expect(screen.getByText("High bandwidth")).toBeTruthy();
  fireEvent.click(screen.getByText("Browse Folder"));
  await waitFor(() => expect(screen.getByLabelText("PC destination directory")).toHaveProperty("value", "C:/bags"));
  for (const [label, value] of [["Experiment group", "exp1"], ["Prefix", "short"], ["Tag", "vint"]]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.click(screen.getByText("Start Recording"));
  await waitFor(() => expect(start).toHaveBeenCalledWith({ experiment_group: "exp1", prefix: "short", tag: "vint", preset_id: "rgb", pc_dest_dir: "C:/bags", auto_delete_robot_copy: false }));
  fireEvent.click(await screen.findByText("Stop & Sync"));
  await waitFor(() => expect(stop).toHaveBeenCalledWith("bag-1"));
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", expect.stringMatching(/NOT deleted.*preserved intact/));
  expect(screen.getByText(/SHA-256.*rosbags/)).toBeTruthy();
});
