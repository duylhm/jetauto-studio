import { create } from "zustand";
import { StudioApiError, StudioClient, type StudioSession } from "../api/studioClient";
import { isLatched } from "../types/contracts";
import type * as C from "../types/contracts";

export type StudioTab = "control" | "models" | "bags" | "eval";

interface StudioStore extends StudioSession {
  activeTab: StudioTab;
  setActiveTab: (tab: StudioTab) => void;
  faultReason: string | null;
  competingPublishers: string[];
  robotHealth: C.RobotHealthFrame | null;
  healthReceivedMonoMs: number | null;
  effectiveCameraAgeSec: number;
  robotStatus: C.RobotStatusResponse | null;
  latestRadar: C.RadarFrame | null;
  activeTrial: C.TrialStatusFrame | null;
  bagSessions: C.BagSessionRecord[];
  bagPresets: C.BagPresetSummary[];
  evalJobs: C.EvalStatusFrame[];
  consoleLogs: C.ConsoleLogFrame[];
  lastError: string | null;
  triggerEstop: (reason?: string) => Promise<void>;
  clearLatch: (keysIdle: boolean) => Promise<void>;
  armManual: () => Promise<void>;
  disarm: () => Promise<void>;
  connectRobot: (request: C.RobotConnectRequest) => Promise<void>;
  disconnectRobot: () => Promise<void>;
  restartRos: () => Promise<void>;
  refreshBags: () => Promise<void>;
}

const MAX_LOG_LINES = 500;
const noHealth = { robotHealth: null, healthReceivedMonoMs: null, effectiveCameraAgeSec: NaN };

// send() only means queued. Fall back on close or missing latch confirmation.
function waitForEstop(client: StudioClient): Promise<boolean> {
  return new Promise(resolve => {
    const timer = setTimeout(() => finish(false), 250);
    const unsubscribe = client.subscribe(({ wsConnected, safetyState }, frame) => {
      if (!wsConnected) finish(false);
      else if (frame?.type === "safety.state" && safetyState === "ESTOP_LATCHED") finish(true);
    });
    function finish(confirmed: boolean) {
      clearTimeout(timer);
      unsubscribe();
      resolve(confirmed);
    }
  });
}

// Generations strictly increase. Only the highest pair can still be open.
// A null ID closes that generation too, including across reconnects.
function createTrialTracker() {
  let highest = -1;
  let openId: string | null = null;

  function close(generation = highest) {
    if (Number.isSafeInteger(generation)) highest = Math.max(highest, generation);
    openId = null;
    return null;
  }

  return (state: StudioStore, session: Readonly<StudioSession>, event?: C.ServerFrame, stoppedTrialId?: string) => {
    if (!session.wsConnected || isLatched(session.safetyState)) {
      return close(event?.type === "safety.state" || event?.type === "trial.status" ? event.generation_id : highest);
    }
    if (stoppedTrialId === openId) return close();
    if (event?.type === "safety.state") {
      const { generation_id, active_trial_id } = event;
      if (session.safetyState === "DISARMED" || !active_trial_id) return close(generation_id);
      if (!Number.isSafeInteger(generation_id) || generation_id < highest) return state.activeTrial;
      if (generation_id === highest && openId === null) return null;
      highest = generation_id;
      openId = active_trial_id;
      return state.activeTrial?.generation_id === highest && state.activeTrial.trial_id === openId
        ? state.activeTrial : null;
    }
    if (session.safetyState === "DISARMED" && state.safetyState !== "DISARMED") return close();
    if (event?.type !== "trial.status") return state.activeTrial;
    const { generation_id, trial_id, runner_state } = event;
    if (!trial_id || !Number.isSafeInteger(generation_id) || generation_id < 0 || generation_id < highest
      || (generation_id === highest && trial_id !== openId)) return state.activeTrial;
    if (["REACHED_GOAL", "FAULT", "STOPPED"].includes(runner_state)) return close(generation_id);
    highest = generation_id;
    openId = trial_id;
    return event;
  };
}

function frameUpdate(state: StudioStore, event: C.ServerFrame): Partial<StudioStore> {
  switch (event.type) {
    case "session.welcome":
      return { lastError: null };
    case "safety.state":
      return {
        faultReason: event.fault_reason, competingPublishers: event.competing_publishers,
      };
    case "robot.health":
      return { robotHealth: event, healthReceivedMonoMs: performance.now(), effectiveCameraAgeSec: event.camera_age_sec };
    case "telemetry.radar":
      return { latestRadar: event };
    case "trial.status":
      return {};
    case "bag.state":
      return { bagSessions: [event.session, ...state.bagSessions.filter(s => s.session_id !== event.session.session_id)] };
    case "eval.status":
      return { evalJobs: [event, ...state.evalJobs.filter(job => job.job_id !== event.job_id)] };
    case "console.log":
      return { consoleLogs: [...state.consoleLogs.slice(1 - MAX_LOG_LINES), event] };
    case "error":
      return { lastError: event.message };
    case "pong":
      return {};
  }
}

export function createStudioStore(client: StudioClient) {
  const store = create<StudioStore>((set, get) => {
    function controller() {
      const { isController, controlLeaseId, clientId } = get();
      if (!isController || !controlLeaseId) throw new Error("Claim control first.");
      return { client_id: clientId, control_lease_id: controlLeaseId };
    }

    return {
      ...client.session, activeTab: "control", setActiveTab: activeTab => set({ activeTab }),
      ...noHealth, robotStatus: null, latestRadar: null, activeTrial: null,
      bagSessions: [], bagPresets: [], evalJobs: [], consoleLogs: [],
      faultReason: null, competingPublishers: [], lastError: null,

      async triggerEstop(reason = "operator_button") {
        if (client.sendEstop(reason) && await waitForEstop(client)) return;
        await client.triggerEstop({ reason, client_id: get().clientId });
      },
      async clearLatch(keysIdle) {
        if (!keysIdle || !isLatched(get().safetyState)) throw new Error("Release drive keys before clearing a latch.");
        set({ lastError: null });
        await client.clearSafetyLatch({ ...controller(), keys_idle: keysIdle, confirm_clear: true });
      },
      async armManual() {
        if (get().safetyState !== "DISARMED") throw new Error("Disarm before arming manual control.");
        try {
          await client.armManualTeleop(controller());
        } catch (error) {
          if (error instanceof StudioApiError && error.response.offending_publishers) {
            set({ competingPublishers: error.response.offending_publishers });
          }
          throw error;
        }
      },
      async disarm() {
        await client.disarmSafety({ client_id: get().clientId });
      },
      async connectRobot(request) {
        controller();
        const robotStatus = await client.connectRobot(request);
        if (get().wsConnected) set({ robotStatus });
      },
      async disconnectRobot() {
        controller();
        const robotStatus = await client.disconnectRobot();
        set({ robotStatus, ...noHealth, latestRadar: null });
      },
      async restartRos() {
        controller();
        if (get().safetyState.startsWith("ARMED_")) throw new Error("Disarm before restarting ROS.");
        await client.restartRosService();
      },
      async refreshBags() {
        const { sessions, presets } = await client.listBagSessions();
        set({ bagSessions: sessions, bagPresets: presets });
      },
    };
  });

  const trackTrial = createTrialTracker();
  client.subscribe((session, event, stoppedTrialId) => {
    store.setState(state => ({
      ...session,
      activeTrial: trackTrial(state, session, event, stoppedTrialId),
      ...(!isLatched(session.safetyState) && { faultReason: null }),
      ...(event && frameUpdate(state, event)),
      ...(!session.wsConnected && { ...noHealth, robotStatus: null, latestRadar: null }),
    }));
  });
  return store;
}

export const studioClient = new StudioClient();
export const useStudioStore = createStudioStore(studioClient);
