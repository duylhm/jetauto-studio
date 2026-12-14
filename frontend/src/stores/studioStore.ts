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
  stopProfileTrial: C.StudioRestApi["stopProfileTrial"];
  refreshRobotStatus: () => Promise<void>;
  connectRobot: (request: C.RobotConnectRequest) => Promise<void>;
  disconnectRobot: () => Promise<void>;
  restartRos: () => Promise<void>;
  refreshBags: () => Promise<void>;
}

const MAX_LOG_LINES = 500;
const noHealth = { robotHealth: null, healthReceivedMonoMs: null, effectiveCameraAgeSec: NaN };

const bagProgress: Partial<Record<C.BagSessionState, number>> = {
  RESERVED: 0, RECORDING: 1, FINALIZING: 2, FINALIZED: 3, TRANSFERRING: 4, VERIFIED: 5, CLEANUP_DONE: 6,
};

function reconcileBagSession(current: C.BagSessionRecord, incoming: C.BagSessionRecord, preferIncoming: boolean) {
  const currentTime = Date.parse(current.updated_at ?? "");
  const incomingTime = Date.parse(incoming.updated_at ?? "");
  if (Number.isFinite(currentTime) && Number.isFinite(incomingTime) && currentTime !== incomingTime) {
    return incomingTime > currentTime ? incoming : current;
  }
  // Missing/equal timestamps: prevent lifecycle regression. Failure branches can
  // follow an unfinished transfer, but are not ordered against verified outcomes.
  const currentProgress = bagProgress[current.state];
  const incomingProgress = bagProgress[incoming.state];
  if (currentProgress !== undefined && incomingProgress !== undefined && currentProgress !== incomingProgress) {
    return incomingProgress > currentProgress ? incoming : current;
  }
  if (currentProgress !== undefined && currentProgress < 5 && incomingProgress === undefined) return incoming;
  if (incomingProgress !== undefined && incomingProgress < 5 && currentProgress === undefined) return current;
  return preferIncoming ? incoming : current;
}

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

const terminalRunnerStates = new Set(["REACHED_GOAL", "FAULT", "STOPPED", "CANCELLED", "FAILED", "FAILED_RECORDING"]);

function createTrialTracker() {
  // REST can close an ID before WS tells us its generation.
  const closedTrialIds = new Set<string>();
  let closedThroughGenerationId = 0;
  let highestObservedGenerationId = 0;
  let openId: string | null = null;

  function closeTrials(activeTrial: StudioStore["activeTrial"], generation: number, trialId?: string) {
    if (trialId !== undefined) closedTrialIds.add(trialId);
    closedThroughGenerationId = Math.max(closedThroughGenerationId, generation);
    if (closedThroughGenerationId >= highestObservedGenerationId || openId === trialId) openId = null;
    if (activeTrial && (closedTrialIds.has(activeTrial.trial_id)
      || activeTrial.generation_id <= closedThroughGenerationId)) {
      closedTrialIds.add(activeTrial.trial_id);
      return null;
    }
    return activeTrial;
  }

  function retireClosedTrial(activeTrial: StudioStore["activeTrial"], generation: number, trialId: string) {
    const ownedByOtherInSameGen =
      (generation === highestObservedGenerationId && openId !== null && openId !== trialId)
      || (activeTrial !== null && activeTrial.generation_id === generation && activeTrial.trial_id !== trialId);
    return closeTrials(activeTrial, ownedByOtherInSameGen ? generation - 1 : generation, trialId);
  }

  function openTrial(activeTrial: StudioStore["activeTrial"], generation: number, trialId: string,
    status?: C.TrialStatusFrame) {
    if (closedTrialIds.has(trialId)) return retireClosedTrial(activeTrial, generation, trialId);
    // A replacement in the same generation retires only the previous ID.
    const replacedId = activeTrial && activeTrial.trial_id !== trialId ? activeTrial.trial_id : undefined;
    const current = closeTrials(activeTrial, generation - 1, replacedId);
    openId = trialId;
    return status ?? current;
  }

  function trackStatus(activeTrial: StudioStore["activeTrial"], frame: C.TrialStatusFrame) {
    const { generation_id, trial_id, runner_state } = frame;
    if (!Number.isSafeInteger(generation_id) || generation_id < 0) return activeTrial;
    if (generation_id > highestObservedGenerationId) openId = null;
    highestObservedGenerationId = Math.max(highestObservedGenerationId, generation_id);

    if (!trial_id) return activeTrial;
    // A late status can reveal the generation of a trial already stopped via REST.
    if (terminalRunnerStates.has(runner_state) || closedTrialIds.has(trial_id)) {
      return retireClosedTrial(activeTrial, generation_id, trial_id);
    }
    if (generation_id <= closedThroughGenerationId || generation_id < highestObservedGenerationId
      || (activeTrial && generation_id < activeTrial.generation_id)) return activeTrial;
    // Before the first status, honor the ID announced by safety.state.
    if (!activeTrial && openId !== null && trial_id !== openId) return null;
    return openTrial(activeTrial, generation_id, trial_id, frame);
  }

  function invalidateAll(activeTrial: StudioStore["activeTrial"], generation = 0) {
    const through = Math.max(highestObservedGenerationId, Number.isSafeInteger(generation) ? generation : 0);
    return closeTrials(activeTrial, through);
  }

  return (state: StudioStore, session: Readonly<StudioSession>, event?: C.ServerFrame, stoppedTrialId?: string) => {
    const { activeTrial } = state;
    if (stoppedTrialId !== undefined) {
      return closeTrials(activeTrial, stoppedTrialId === openId ? highestObservedGenerationId : 0, stoppedTrialId);
    }

    const next = event?.type === "trial.status" ? trackStatus(activeTrial, event) : activeTrial;
    if (!session.wsConnected || isLatched(session.safetyState)) {
      return invalidateAll(next, event?.type === "safety.state" ? event.generation_id : 0);
    }
    if (event?.type !== "safety.state") {
      // REST disarm has no generation, so close the observed trial on transition.
      return session.safetyState === "DISARMED" && state.safetyState !== "DISARMED"
        ? invalidateAll(next) : next;
    }

    const { generation_id, active_trial_id } = event;
    if (event.safety_state === "DISARMED") {
      // The runner can warm up one generation ahead of the disarmed gate.
      if (!Number.isSafeInteger(generation_id)) return activeTrial;
      return closeTrials(activeTrial, generation_id);
    }
    if (!active_trial_id) return invalidateAll(activeTrial, generation_id);
    if (!Number.isSafeInteger(generation_id) || generation_id < highestObservedGenerationId
      || generation_id <= closedThroughGenerationId) return activeTrial;
    if (generation_id > highestObservedGenerationId) openId = null;
    highestObservedGenerationId = Math.max(highestObservedGenerationId, generation_id);
    return openTrial(activeTrial, generation_id, active_trial_id);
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
    case "bag.state": {
      const current = state.bagSessions.find(s => s.session_id === event.session.session_id);
      return { bagSessions: [
        current ? reconcileBagSession(current, event.session, true) : event.session,
        ...state.bagSessions.filter(s => s.session_id !== event.session.session_id),
      ] };
    }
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
  const bagWsRevisions = new Map<string, number>();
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
      stopProfileTrial: (trialId, body) => client.stopProfileTrial(trialId, body),
      async refreshRobotStatus() {
        const robotStatus = await client.getRobotStatus();
        if (get().wsConnected) set({ robotStatus });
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
        const requestRevisions = new Map(bagWsRevisions);
        const { sessions, presets } = await client.listBagSessions();
        set(state => {
          const reconciled = new Map(state.bagSessions.map(session => [session.session_id, session]));
          for (const snapshot of sessions) {
            const id = snapshot.session_id;
            const current = reconciled.get(id);
            const receivedDuringRequest = bagWsRevisions.get(id) !== requestRevisions.get(id);
            reconciled.set(id, current ? reconcileBagSession(current, snapshot, !receivedDuringRequest) : snapshot);
          }
          return { bagSessions: [...reconciled.values()], bagPresets: presets };
        });
      },
    };
  });

  const trackTrial = createTrialTracker();
  client.subscribe((session, event, stoppedTrialId) => {
    if (event?.type === "bag.state") {
      const id = event.session.session_id;
      bagWsRevisions.set(id, (bagWsRevisions.get(id) ?? 0) + 1);
    }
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
