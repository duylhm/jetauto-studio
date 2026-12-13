import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TopSafetyBar } from "../src/components/TopSafetyBar";

afterEach(cleanup);

describe("TopSafetyBar", () => {
  it("triggers E-STOP on global Space key unless focus is inside an editable field", () => {
    const onEstop = vi.fn();
    render(
      <div>
        <TopSafetyBar safetyState="ARMED_MANUAL" cameraHz={25.2} cameraAgeSec={0.04}
          memAvailableMib={1500} diskFreeMib={6100} isController={true} onEstop={onEstop} onClearLatch={vi.fn()} />
        <input aria-label="bag-prefix" />
      </div>
    );
    const input = screen.getByLabelText("bag-prefix");
    input.focus();
    fireEvent.keyDown(input, { code: "Space", key: " " });
    expect(onEstop).not.toHaveBeenCalled();

    input.blur();
    fireEvent.keyDown(window, { code: "Space", key: " " });
    expect(onEstop).toHaveBeenCalledTimes(1);
  });

  it("renders camera fault alert badge when cameraHz < 5.0 or cameraAgeSec > 1.0", () => {
    render(
      <TopSafetyBar safetyState="DISARMED" cameraHz={0.0} cameraAgeSec={2.4}
        memAvailableMib={1500} diskFreeMib={6100} isController={false} onEstop={vi.fn()} onClearLatch={vi.fn()} />
    );
    expect(screen.getByTestId("camera-health-badge").dataset.status).toBe("fault");
    expect(screen.getByText(/Observer/i)).toBeTruthy();
  });
});

const props = {
  safetyState: "DISARMED", cameraHz: 10, cameraAgeSec: 1,
  memAvailableMib: 900, diskFreeMib: 2560, isController: true,
  onEstop: vi.fn(), onClearLatch: vi.fn(),
} as const;

it("ignores editable targets, descendants and focused fields on window events", () => {
  const onEstop = vi.fn();
  render(<>
    <TopSafetyBar {...props} onEstop={onEstop} />
    <textarea /><select /><input type="checkbox" />
    <div contentEditable suppressContentEditableWarning tabIndex={0}><span>notes</span></div>
  </>);
  for (const field of document.querySelectorAll<HTMLElement>("textarea, select, input, [contenteditable]")) {
    field.focus();
    fireEvent.keyDown(window, { key: " " });
    field.blur();
    fireEvent.keyDown(field.firstElementChild ?? field, { code: "Space" });
  }
  expect(onEstop).not.toHaveBeenCalled();
});

it("prevents button activation on Space and cleans up its global listener", () => {
  const onEstop = vi.fn();
  const { unmount } = render(<TopSafetyBar {...props} onEstop={onEstop} isController={false} />);
  const stop = screen.getByRole("button", { name: /E-STOP \(Space\)/i });
  stop.focus();
  expect(fireEvent.keyDown(stop, { key: " " })).toBe(false);
  fireEvent.keyDown(window, { code: "Space" });
  fireEvent.click(stop);
  unmount();
  fireEvent.keyDown(window, { key: " " });
  expect(onEstop).toHaveBeenCalledTimes(3);
});

it.each([
  [4.99, 0, "fault"], [5, 1, "warn"], [9.99, 0, "warn"],
  [10, 1, "healthy"], [24, 1.01, "fault"], [NaN, 0, "fault"],
  [Infinity, 0, "fault"], [10, NaN, "fault"], [10, Infinity, "fault"],
] as const)("camera %s Hz aged %s s is %s", (cameraHz, cameraAgeSec, status) => {
  render(<TopSafetyBar {...props} cameraHz={cameraHz} cameraAgeSec={cameraAgeSec} />);
  expect(screen.getByTestId("camera-health-badge").dataset.status).toBe(status);
});

it.each(["warn", "fault"] as const)("keeps backend camera %s even with fresh readings", cameraStatus => {
  const { rerender } = render(<TopSafetyBar {...props} cameraHz={25} cameraAgeSec={0.04} cameraStatus={cameraStatus} />);
  expect(screen.getByTestId("camera-health-badge").dataset.status).toBe(cameraStatus);
  rerender(<TopSafetyBar {...props} cameraAgeSec={1.1} cameraStatus={cameraStatus} />);
  expect(screen.getByTestId("camera-health-badge").dataset.status).toBe("fault");
});

it.each([[899, 1535, "fault", "fault"], [900, 1536, "healthy", "warn"], [901, 2560, "healthy", "healthy"]] as const)(
  "classifies memory %s and disk %s in MiB", (mem, disk, memStatus, diskStatus) => {
    render(<TopSafetyBar {...props} memAvailableMib={mem} diskFreeMib={disk} />);
    expect(screen.getByTestId("memory-health-badge").dataset.status).toBe(memStatus);
    expect(screen.getByTestId("disk-health-badge").dataset.status).toBe(diskStatus);
  },
);

it.each(["FAULT_LOCKED", "ESTOP_LATCHED"] as const)("offers explicit Clear Latch only while %s", safetyState => {
  const onClearLatch = vi.fn();
  const { rerender } = render(<TopSafetyBar {...props} safetyState={safetyState} onClearLatch={onClearLatch} />);
  fireEvent.click(screen.getByRole("button", { name: "Clear Latch" }));
  expect(onClearLatch).toHaveBeenCalledOnce();
  rerender(<TopSafetyBar {...props} />);
  expect(screen.queryByText("Clear Latch")).toBeNull();
});
