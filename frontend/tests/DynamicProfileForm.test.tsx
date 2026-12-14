import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DynamicProfileForm } from "../src/components/DynamicProfileForm";
import { profile } from "./task10Fixtures";

afterEach(cleanup);
const options = { "robot:models": [{ label: "ViNT", value: "vint" }] };
const ready = { isController: true, safetyState: "DISARMED" as const, memAvailableMib: 900, diskFreeMib: 1536 };
describe("DynamicProfileForm", () => {
  it("blocks unknown widgets even when controller, safety and resources are otherwise ready", () => {
    render(<DynamicProfileForm {...ready} profile={{ ...profile, parameters: [...profile.parameters, { key: "unknown", widget: "pointcloud_3d_picker", default: "", label: "Unknown" } as never] }}
      dynamicOptions={options} onLaunch={vi.fn()} onCaptureGoal={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Launch" })).toHaveProperty("disabled", true);
    expect(screen.getByRole("alert").textContent).toContain("Unsupported widget: pointcloud_3d_picker");
  });
  it("fails closed and disables Launch when encountering an unsupported widget type", () => {
    const badProfile = {
      id: "future_3d", name: "Future 3D", schema_version: "1.0",
      parameters: [{ key: "voxel", label: "Voxel Grid", widget: "pointcloud_3d_picker", default: "" }]
    };
    render(<DynamicProfileForm profile={badProfile as never} dynamicOptions={{}} onLaunch={vi.fn()} onCaptureGoal={vi.fn()} />);
    expect(screen.getByRole("button", { name: /Launch/i })).toHaveProperty("disabled", true);
    expect(screen.getByText(/Unsupported widget: pointcloud_3d_picker/i)).toBeTruthy();
  });
  it("renders all nine widgets, preserves typed values, captures and previews the goal", async () => {
    const launch = vi.fn();
    render(<DynamicProfileForm {...ready} profile={profile} dynamicOptions={options} onLaunch={launch}
      onCaptureGoal={vi.fn().mockResolvedValue({ saved_robot_path: "/goals/new.png", preview_data_url: "data:image/png;base64,AA==" })} />);
    for (const label of ["Name", "Count", "Speed", "Enabled", "Mode", "Model", "Goal", "Robot directory", "Local file"]) expect(screen.getByLabelText(label)).toBeTruthy();
    fireEvent.click(screen.getByText("Capture Goal"));
    expect(await screen.findByAltText("Goal preview")).toHaveProperty("src", "data:image/png;base64,AA==");
    fireEvent.click(screen.getByLabelText("Enabled"));
    fireEvent.click(screen.getByRole("button", { name: "Launch" }));
    await waitFor(() => expect(launch).toHaveBeenCalledWith(expect.objectContaining({ parameters: {
      name: "trial", count: 2, speed: 0.2, enabled: true, mode: 2, model: "vint", goal: "/goals/new.png", dir: "/robot", local: "C:/ref.bag",
    } })));
  });
  it.each([
    ["Name", ""], ["Count", "0"], ["Count", "5"], ["Count", "1.5"], ["Speed", "0.01"], ["Speed", "0.3"],
  ])("blocks invalid %s=%s", (label, value) => {
    const launch = vi.fn();
    render(<DynamicProfileForm {...ready} profile={profile} dynamicOptions={options} onLaunch={launch} onCaptureGoal={vi.fn()} />);
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
    expect(screen.getByRole("button", { name: "Launch" })).toHaveProperty("disabled", true);
    expect(launch).not.toHaveBeenCalled();
  });
  it.each([
    { isController: false }, { safetyState: "ARMED_MANUAL" as const }, { safetyState: "FAULT_LOCKED" as const },
    { safetyState: "ARMED_AUTONOMOUS" as const }, { safetyState: "ESTOP_LATCHED" as const },
    { memAvailableMib: 899 }, { diskFreeMib: 1535 }, { memAvailableMib: NaN }, { diskFreeMib: null },
  ])("blocks unsafe launch %j", override => {
    render(<DynamicProfileForm {...ready} {...override} profile={profile} dynamicOptions={options} onLaunch={vi.fn()} onCaptureGoal={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Launch" })).toHaveProperty("disabled", true);
  });
  it("locks required recording on and includes recording destination and deletion opt-in", async () => {
    const launch = vi.fn();
    render(<DynamicProfileForm {...ready} profile={{ ...profile, recording_policy: "required" }} dynamicOptions={options}
      onLaunch={launch} onCaptureGoal={vi.fn()} onBrowseFolder={vi.fn().mockResolvedValue("C:/bags")} />);
    expect(screen.getByLabelText("Record bag")).toHaveProperty("checked", true);
    expect(screen.getByLabelText("Record bag")).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByText("Browse Folder"));
    await waitFor(() => expect(screen.getByLabelText("PC destination directory")).toHaveProperty("value", "C:/bags"));
    fireEvent.click(screen.getByLabelText("Auto-delete robot copy"));
    fireEvent.click(screen.getByText("Launch"));
    await waitFor(() => expect(launch).toHaveBeenCalledWith(expect.objectContaining({ record_bag: true, pc_dest_dir: "C:/bags", auto_delete_robot_copy: true })));
  });
});
