import type * as C from "../types/contracts";
import { isLatched, MAX_V, MAX_W, SAFETY_STATES } from "../types/contracts";

declare global {
  interface Window { __JETAUTO_TOKEN__?: string }
}

const storageKey = "jetauto.sessionToken";

export function resolveSessionToken(): string {
  if (typeof window === "undefined") return "";
  const url = new URL(window.location.href);
  const queryToken = url.searchParams.get("token");
  const token = window.__JETAUTO_TOKEN__ || queryToken;
  if (queryToken !== null) {
    url.searchParams.delete("token");
    try {
      window.history.replaceState(window.history.state, "", url.href);
    } catch {
      // An opaque document can deny history changes.
    }
  }
  try {
    if (token) window.sessionStorage.setItem(storageKey, token);
    return token ?? window.sessionStorage.getItem(storageKey) ?? "";
  } catch {
    return token ?? "";
  }
}

export class StudioApiError extends Error {
  readonly code?: string;
  constructor(readonly status: number, readonly response: C.ErrorResponse) {
    super(response.detail);
    this.name = "StudioApiError";
    this.code = response.code;
  }
}

function segment(value: string) {
  if (!value || value === "." || value === "..") throw new Error("Invalid path segment");
  return encodeURIComponent(value);
}

export interface StudioSession {
  clientId: string;
  wsConnected: boolean;
  role: C.SessionWelcome["role"];
  isController: boolean;
  controlLeaseId: string | null;
  leaseOwnerClientId: string | null;
  safetyState: C.SafetyState;
  sessionEpoch: number;
  configRevision: number;
}

type Listener = (session: Readonly<StudioSession>, frame?: C.ServerFrame, stoppedTrialId?: string) => void;
type Options = { baseUrl?: string; clientId?: string; token?: string };

export class StudioClient implements C.StudioRestApi {
  private readonly token: string;
  private readonly baseUrl: string;
  private socket: WebSocket | null = null;
  private retryTimer?: ReturnType<typeof setTimeout>;
  private retryDelay = 500;
  private seq = 0;
  private wsSafetyRevision = 0;
  // Inhibit locally without displaying an unconfirmed latch as robot state.
  private stopPending = false;
  private readonly listeners = new Set<Listener>();
  private current: StudioSession;

  constructor(options: Options = {}) {
    this.token = options.token ?? resolveSessionToken();
    this.baseUrl = new URL(options.baseUrl ?? "http://127.0.0.1:8000").origin;
    this.current = {
      clientId: options.clientId ?? crypto.randomUUID(),
      wsConnected: false, role: "observer", isController: false,
      controlLeaseId: null, leaseOwnerClientId: null,
      safetyState: "DISARMED", sessionEpoch: 0, configRevision: 0,
    };
  }

  get session(): Readonly<StudioSession> { return this.current; }

  subscribe(listener: Listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  private update(change: Partial<StudioSession>, frame?: C.ServerFrame) {
    if (change.safetyState === "ESTOP_LATCHED") this.stopPending = false;
    this.current = { ...this.current, ...change };
    for (const listener of this.listeners) listener(this.current, frame);
  }

  private async fetchResponse(method: string, path: string, body?: object) {
    const headers = new Headers();
    if (path !== "/api/system/health") headers.set("Authorization", "Bearer " + this.token);
    const multipart = body instanceof FormData;
    if (body && !multipart) headers.set("Content-Type", "application/json");
    const response = await fetch(this.baseUrl + path, {
      method, headers, body: multipart ? body : JSON.stringify(body), redirect: "error",
    });
    if (!response.ok) {
      const error: C.ErrorResponse | null = await response.json().catch(() => null);
      throw new StudioApiError(response.status, typeof error?.detail === "string"
        ? error : { detail: response.statusText || "HTTP " + response.status });
    }
    return response;
  }

  private async request<T>(method: string, path: string, body?: object): Promise<T> {
    return (await this.fetchResponse(method, path, body)).json();
  }

  private async requestBlob(method: string, path: string) {
    return (await this.fetchResponse(method, path)).blob();
  }

  private withProof(body: C.ArmManualRequest) {
    if (body.client_id !== this.current.clientId || body.control_lease_id !== undefined) return body;
    return { ...body, control_lease_id: this.current.controlLeaseId };
  }

  private async transition<T extends C.ArmManualResponse | C.SafetyStateResponse>(path: string, body?: object) {
    const socket = this.socket;
    const lease = this.current.controlLeaseId;
    const revision = this.wsSafetyRevision;
    const result = await this.request<T>("POST", path, body);
    // Watchdog disarms and faults can share the epoch of the original command.
    if (socket !== this.socket || result.session_epoch < this.current.sessionEpoch) return result;
    if (revision !== this.wsSafetyRevision && result.session_epoch === this.current.sessionEpoch) return result;
    if ("teleop_lease_ms" in result) {
      if (lease && lease === this.current.controlLeaseId && !isLatched(this.current.safetyState)) {
        this.update({ safetyState: result.safety_state, sessionEpoch: result.session_epoch,
          controlLeaseId: result.control_lease_id });
      }
    } else if (isLatched(result.safety_state) || result.safety_state === "DISARMED") {
      this.update({ safetyState: result.safety_state, sessionEpoch: result.session_epoch,
        configRevision: result.config_revision });
    }
    return result;
  }

  getSystemHealth(): Promise<C.SystemHealthResponse> {
    return this.request("GET", "/api/system/health");
  }

  pickLocalFolder(body: C.PickFolderRequest): Promise<C.PickFolderResponse> {
    return this.request("POST", "/api/system/pick-folder", body);
  }

  connectRobot(body: C.RobotConnectRequest): Promise<C.RobotStatusResponse> {
    return this.request("POST", "/api/robot/connect", body);
  }

  disconnectRobot(): Promise<C.RobotStatusResponse> {
    return this.request("POST", "/api/robot/disconnect");
  }

  getRobotStatus(): Promise<C.RobotStatusResponse> {
    return this.request("GET", "/api/robot/status");
  }

  restartRosService(body?: C.RestartRosRequest): Promise<C.RestartRosResponse> {
    return this.request("POST", "/api/robot/restart-ros", body);
  }

  captureGoalImage(body: C.CaptureGoalRequest): Promise<C.CaptureGoalResponse> {
    return this.request("POST", "/api/robot/capture-goal", body);
  }

  getRobotParams(): Promise<C.RobotParamsResponse> {
    return this.request("GET", "/api/robot/params");
  }

  updateRobotParams(body: C.RobotParamsUpdateRequest): Promise<C.RobotParamsResponse> {
    return this.request("PUT", "/api/robot/params", body);
  }

  triggerEstop(body?: C.EstopRequest): Promise<C.SafetyStateResponse> {
    this.stopPending = true;
    return this.transition<C.SafetyStateResponse>("/api/safety/estop", body);
  }

  clearSafetyLatch(body: C.ClearLatchRequest): Promise<C.SafetyStateResponse> {
    return this.transition<C.SafetyStateResponse>("/api/safety/clear", this.withProof(body));
  }

  armManualTeleop(body: C.ArmManualRequest): Promise<C.ArmManualResponse> {
    if (this.stopPending) return Promise.reject(new Error("E-STOP has not been confirmed."));
    return this.transition<C.ArmManualResponse>("/api/safety/arm-manual", this.withProof(body));
  }

  disarmSafety(body?: C.DisarmRequest): Promise<C.SafetyStateResponse> {
    return this.transition<C.SafetyStateResponse>("/api/safety/disarm", body);
  }

  listProfiles(): Promise<C.ProfileListResponse> {
    return this.request("GET", "/api/profiles");
  }

  getProfile(profile_id: string): Promise<C.ProfileDefinition> {
    return this.request("GET", `/api/profiles/${segment(profile_id)}`);
  }

  getProfileDynamicOptions(source: string): Promise<C.DynamicOptionsResponse> {
    return this.request("GET", `/api/profiles/options/${segment(source)}`);
  }

  uploadProfileWeight(profile_id: string, body: C.WeightUploadRequest): Promise<C.WeightUploadResponse> {
    const data = new FormData();
    data.append("file", body.file);
    data.append("model_key", body.model_key);
    if (body.model_type !== undefined) data.append("model_type", body.model_type);
    return this.request("POST", `/api/profiles/${segment(profile_id)}/upload-weight`, data);
  }

  launchProfileTrial(profile_id: string, body: C.ProfileLaunchRequest): Promise<C.TrialLaunchResponse> {
    if (this.stopPending) return Promise.reject(new Error("E-STOP has not been confirmed."));
    return this.request("POST", `/api/profiles/${segment(profile_id)}/launch`, body);
  }

  async stopProfileTrial(trial_id: string, body?: C.TrialStopRequest): Promise<C.TrialStopResponse> {
    const result = await this.request<C.TrialStopResponse>("POST", `/api/profiles/runs/${segment(trial_id)}/stop`, body);
    // A confirmed stop belongs to the trial even if the socket has reconnected.
    if (result.stopped && result.trial_id === trial_id) {
      for (const listener of this.listeners) listener(this.current, undefined, trial_id);
    }
    return result;
  }

  listBagSessions(): Promise<C.BagSessionListResponse> {
    return this.request("GET", "/api/bags");
  }

  startBagRecording(body: C.BagStartRequest): Promise<C.BagSessionRecord> {
    return this.request("POST", "/api/bags/start", body);
  }

  stopAndSyncBagSession(session_id: string): Promise<C.BagSessionRecord> {
    return this.request("POST", `/api/bags/${segment(session_id)}/stop`);
  }

  startEvalCompare(body: C.EvalCompareRequest): Promise<C.EvalJobRecord> {
    return this.request("POST", "/api/eval/compare", body);
  }

  startEvalExtract(body: C.EvalExtractRequest): Promise<C.EvalJobRecord> {
    return this.request("POST", "/api/eval/extract", body);
  }

  getEvalJob(job_id: string): Promise<C.EvalJobDetail> {
    return this.request("GET", `/api/eval/jobs/${segment(job_id)}`);
  }

  getEvalArtifact(job_id: string, filename: string): Promise<Blob> {
    return this.requestBlob("GET", `/api/eval/jobs/${segment(job_id)}/artifacts/${segment(filename)}`);
  }

  connect() {
    if (this.socket) return;
    clearTimeout(this.retryTimer);
    const url = new URL("/ws", this.baseUrl);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    url.searchParams.set("token", this.token);
    url.searchParams.set("client_id", this.current.clientId);
    const socket = new WebSocket(url.href);
    this.socket = socket;
    socket.onmessage = event => {
      if (this.socket !== socket) return;
      let frame: C.ServerFrame;
      try {
        frame = JSON.parse(event.data);
      } catch {
        return;
      }
      if (frame?.type) this.receive(frame);
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.retryTimer = setTimeout(() => this.connect(), this.retryDelay);
      this.retryDelay = Math.min(this.retryDelay * 2, 15000);
      this.resetSession();
    };
  }

  disconnect() {
    clearTimeout(this.retryTimer);
    const socket = this.socket;
    this.socket = null;
    this.resetSession();
    socket?.close();
  }

  private resetSession() {
    const { safetyState } = this.current;
    this.update({
      wsConnected: false, role: "observer", isController: false,
      controlLeaseId: null, leaseOwnerClientId: null,
      safetyState: isLatched(safetyState) ? safetyState : "DISARMED",
    });
  }

  private receive(frame: C.ServerFrame) {
    if (frame.type !== "session.welcome" && frame.type !== "safety.state") {
      this.update({}, frame);
      return;
    }
    const { clientId, wsConnected, sessionEpoch } = this.current;
    if (!Number.isSafeInteger(frame.session_epoch) || !SAFETY_STATES.includes(frame.safety_state)) {
      this.resetSession();
      this.socket?.close(4000, "Invalid safety frame");
      return;
    }
    if (wsConnected && frame.session_epoch < sessionEpoch) return;
    let proof = this.current.controlLeaseId;
    if (frame.type === "session.welcome") {
      if (frame.client_id !== clientId) return;
      this.retryDelay = 500;
      proof = frame.role === "controller" ? frame.control_lease_id : null;
    } else if (!wsConnected) {
      return;
    }
    // Broadcasts never grant control. Only the tab-specific welcome carries proof.
    const owner = frame.lease_owner_client_id;
    const controller = owner === clientId && typeof proof === "string" && proof.length > 0;
    const state = frame.safety_state;
    this.wsSafetyRevision++;
    this.update({
      wsConnected: true, role: controller ? "controller" : "observer",
      isController: controller, controlLeaseId: controller ? proof : null,
      leaseOwnerClientId: owner, sessionEpoch: frame.session_epoch,
      configRevision: frame.config_revision,
      safetyState: !wsConnected && !isLatched(state) ? "DISARMED" : state,
    }, frame);
  }

  private send(frame: C.ClientFrame): boolean {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return false;
    try {
      this.socket.send(JSON.stringify(frame));
      return true;
    } catch {
      return false;
    }
  }

  claimLease(forceTakeover = false) {
    return this.send({ type: "lease.claim", client_id: this.current.clientId, force_takeover: forceTakeover });
  }

  releaseLease() {
    if (!this.current.isController || !this.send({ type: "lease.release", client_id: this.current.clientId })) return false;
    this.update({ role: "observer", isController: false, controlLeaseId: null, leaseOwnerClientId: null });
    return true;
  }

  sendTeleop(v: number, w: number) {
    const { clientId, controlLeaseId, sessionEpoch, safetyState } = this.current;
    if (this.stopPending && (v !== 0 || w !== 0)) return false;
    if (!controlLeaseId || safetyState !== "ARMED_MANUAL" || !Number.isFinite(v) || !Number.isFinite(w)) return false;
    return this.send({
      type: "teleop.cmd", client_id: clientId, control_lease_id: controlLeaseId,
      session_epoch: sessionEpoch, seq: ++this.seq, client_mono_ms: performance.now(),
      v: Math.max(-MAX_V, Math.min(MAX_V, v)), w: Math.max(-MAX_W, Math.min(MAX_W, w)),
    });
  }

  sendEstop(reason = "operator_button") {
    this.stopPending = true;
    return this.send({ type: "safety.estop", client_id: this.current.clientId, reason });
  }

  sendManualOverride() {
    const { controlLeaseId, safetyState, clientId } = this.current;
    if (this.stopPending || !controlLeaseId || safetyState !== "ARMED_AUTONOMOUS") return false;
    return this.send({ type: "safety.manual_override", client_id: clientId, control_lease_id: controlLeaseId });
  }

  sendPing() {
    return this.send({ type: "ping", client_mono_ms: performance.now() });
  }
}
