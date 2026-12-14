import { MAX_V, MAX_W, TELEOP_SEND_HZ } from "../types/contracts";

export type ResetReason = "blur" | "hidden" | "disconnect" | "unmount" | "epoch";
type Velocity = { v: number; w: number };
type Packet = Velocity & { seq: number; clientMonoMs: number; reason?: ResetReason };

export const driveKeys = ["KeyW", "KeyA", "KeyS", "KeyD"] as const;
const arrows = ["ArrowUp", "ArrowLeft", "ArrowDown", "ArrowRight"];

export function isEditable(target: EventTarget | null) {
  return target instanceof Element && (
    (target instanceof HTMLElement && target.isContentEditable) ||
    Boolean(target.closest("input, textarea, select, [contenteditable]"))
  );
}

export class TeleopController {
  // Keep independent sources so lifting a finger cannot release a physical key.
  private readonly held = new Map<string, string>();
  private seq = 0;
  private timer?: ReturnType<typeof setInterval>;
  private armed = false;

  constructor(private readonly onSend: (packet: Packet) => void,
    private readonly options: { arrowKeys?: boolean } = {}) {}

  pressKey(code: string, target: EventTarget | null = null, source = code) {
    if (isEditable(target) || this.held.has(source)) return;
    const key = this.options.arrowKeys ? driveKeys[arrows.indexOf(code)] ?? code : code;
    if (!driveKeys.some(k => k === key)) return;
    this.held.set(source, key);
    if (!this.armed) return;
    if (this.timer === undefined) {
      this.timer = setInterval(() => this.send(this.computeVelocity(MAX_V, MAX_W)), 1000 / TELEOP_SEND_HZ);
    }
    this.stopIfNeutral();
  }

  releaseKey(code: string, source = code) {
    if (!this.held.delete(source)) return;
    if (!this.hasHeldKeys()) this.stopTimer();
    this.stopIfNeutral();
  }

  hasHeldKeys() { return this.held.size > 0; }
  isHeld(code: string) { return Array.from(this.held.values()).includes(code); }

  computeVelocity(maxV: number, maxW: number): Velocity {
    const forward = Number(this.isHeld("KeyW")) - Number(this.isHeld("KeyS"));
    const left = Number(this.isHeld("KeyA")) - Number(this.isHeld("KeyD"));
    return { v: forward * maxV || 0, w: left * maxW || 0 };
  }

  arm() {
    this.disarm();
    this.armed = true;
  }

  disarm() {
    this.armed = false;
    this.stopTimer();
    this.held.clear();
  }

  emergencyReset(reason: ResetReason) {
    try {
      this.send({ v: 0, w: 0 }, reason);
    } finally {
      this.disarm();
    }
  }

  private stopTimer() {
    clearInterval(this.timer);
    this.timer = undefined;
  }

  private stopIfNeutral() {
    const velocity = this.computeVelocity(MAX_V, MAX_W);
    if (!velocity.v && !velocity.w) this.send(velocity);
  }

  private send(velocity: Velocity, reason?: ResetReason) {
    this.onSend({ ...velocity, seq: ++this.seq, clientMonoMs: performance.now(), ...(reason && { reason }) });
  }
}
