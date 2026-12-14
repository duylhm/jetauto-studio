// frontend/tests/teleopController.test.ts
import { describe, expect, it, vi } from "vitest";
import { TeleopController } from "../src/lib/teleopController";

describe("TeleopController", () => {
  it("combines W+A simultaneously for smooth arc motion and cancels opposing W+S", () => {
    const sent: Array<{ v: number; w: number; seq: number }> = [];
    const ctrl = new TeleopController((pkt) => sent.push(pkt));
    ctrl.pressKey("KeyW");
    ctrl.pressKey("KeyA");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0.22, w: 0.55 });
    ctrl.pressKey("KeyS");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0, w: 0.55 });
  });

  it("zeros velocity immediately and clears held keys on window blur or tab hidden", () => { // Review Focus #1
    const sent: Array<{ v: number; w: number; seq: number }> = [];
    const ctrl = new TeleopController((pkt) => sent.push(pkt));
    ctrl.pressKey("KeyW");
    ctrl.pressKey("KeyD");
    ctrl.emergencyReset("blur");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0, w: 0 });
    expect(sent.at(-1)?.v).toBe(0);
    expect(sent.at(-1)?.w).toBe(0);
  });

  it("zeros on final release, including when only opposing keys remain", () => {
    const send = vi.fn();
    const ctrl = new TeleopController(send);
    ctrl.pressKey("KeyS");
    ctrl.pressKey("KeyD");
    expect(ctrl.computeVelocity(0.2, 0.4)).toEqual({ v: -0.2, w: -0.4 });
    ctrl.pressKey("KeyW");
    ctrl.releaseKey("KeyD");
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ v: 0, w: 0 }));
    ctrl.releaseKey("KeyW");
    ctrl.releaseKey("KeyS");
    expect(ctrl.hasHeldKeys()).toBe(false);
    expect(send).toHaveBeenCalledTimes(2);
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ v: 0, w: 0 }));
  });

  it("attempts an emergency zero before clearing held input", () => {
    let heldDuringStop = false;
    const ctrl = new TeleopController(packet => {
      expect(packet).toMatchObject({ v: 0, w: 0, reason: "disconnect" });
      heldDuringStop = ctrl.hasHeldKeys();
    });
    ctrl.arm();
    ctrl.pressKey("KeyW");
    ctrl.emergencyReset("disconnect");
    expect(heldDuringStop).toBe(true);
    expect(ctrl.hasHeldKeys()).toBe(false);
  });

  it("rejects editable targets and keeps arrow aliases opt-in", () => {
    const ctrl = new TeleopController(vi.fn());
    for (const tag of ["input", "textarea", "select", "div"]) {
      const target = document.createElement(tag);
      if (tag === "div") target.setAttribute("contenteditable", "true");
      ctrl.pressKey("KeyW", target);
    }
    ctrl.pressKey("ArrowUp");
    ctrl.pressKey("Space");
    expect(ctrl.hasHeldKeys()).toBe(false);
    const arrows = new TeleopController(vi.fn(), { arrowKeys: true });
    arrows.pressKey("ArrowUp");
    arrows.pressKey("ArrowRight");
    expect(arrows.computeVelocity(0.1, 0.2)).toEqual({ v: 0.1, w: -0.2 });
    arrows.releaseKey("ArrowUp");
    arrows.releaseKey("ArrowRight");
    expect(arrows.hasHeldKeys()).toBe(false);
  });

  it.each(["blur", "hidden", "disconnect", "unmount"] as const)(
    "sends at 20 Hz only while armed and held, then stops on %s and disarm", reason => {
      vi.useFakeTimers();
      try {
        const sent: Array<{ seq: number; clientMonoMs: number }> = [];
        const ctrl = new TeleopController(packet => sent.push(packet));
        ctrl.arm();
        vi.advanceTimersByTime(100);
        expect(sent).toHaveLength(0);
        ctrl.pressKey("KeyW");
        ctrl.pressKey("KeyW");
        vi.advanceTimersByTime(99);
        expect(sent).toHaveLength(1);
        expect(sent[0]).toMatchObject({ v: 0.22, w: 0 });
        vi.advanceTimersByTime(1);
        ctrl.emergencyReset(reason);
        expect(sent[2]).toMatchObject({ v: 0, w: 0, reason });
        expect(ctrl.hasHeldKeys()).toBe(false);
        ctrl.pressKey("KeyD");
        vi.advanceTimersByTime(100);
        expect(sent).toHaveLength(3);
        ctrl.arm();
        ctrl.pressKey("KeyA");
        vi.advanceTimersByTime(50);
        expect(sent[3]).toMatchObject({ v: 0, w: 0.55 });
        ctrl.releaseKey("KeyA");
        vi.advanceTimersByTime(200);
        expect(sent.map(p => p.seq)).toEqual([1, 2, 3, 4, 5]);
        expect(sent.every(p => Number.isFinite(p.clientMonoMs))).toBe(true);
        ctrl.pressKey("KeyS");
        ctrl.disarm();
        expect(ctrl.hasHeldKeys()).toBe(false);
        expect(vi.getTimerCount()).toBe(0);
        const count = sent.length;
        vi.advanceTimersByTime(250);
        expect(sent).toHaveLength(count);
      } finally {
        vi.useRealTimers();
      }
    });
});
