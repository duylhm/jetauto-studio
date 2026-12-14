import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { EvalPage } from "../src/pages/EvalPage";
import { StudioClient } from "../src/api/studioClient";
import { studioClient, useStudioStore } from "../src/stores/studioStore";
import { detail } from "./task10Fixtures";

beforeEach(() => {
  useStudioStore.setState({ evalJobs: [], isController: true });
  vi.spyOn(studioClient, "getEvalJob").mockResolvedValue(detail);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
it("reloads the selected job without blanking its metrics", async () => {
  vi.spyOn(studioClient, "getEvalArtifact").mockResolvedValue(new Blob());
  vi.mocked(studioClient.getEvalJob).mockResolvedValue({ ...detail, artifacts: [] });
  useStudioStore.setState({ evalJobs: [{ type: "eval.status", job_id: "eval-1", job_type: "compare", state: "SUCCEEDED", message: "Complete", stamp_ms: 1 }] });
  render(<EvalPage />);
  const select = screen.getByRole("button", { name: /eval-1.*SUCCEEDED/ });
  fireEvent.click(select);
  expect(await screen.findByText("Proxy SPL (Odom-aligned Ref)")).toBeTruthy();
  fireEvent.click(select);
  expect(await screen.findByText("Proxy SPL (Odom-aligned Ref)")).toBeTruthy();
  expect(studioClient.getEvalJob).toHaveBeenCalledTimes(2);
});
it("renders numeric raw ranges and handles absent object URL support without using protected raw URLs", async () => {
  const BrowserURL = class extends URL {};
  Object.defineProperty(BrowserURL, "createObjectURL", { value: undefined });
  Object.defineProperty(BrowserURL, "revokeObjectURL", { value: undefined });
  vi.stubGlobal("URL", BrowserURL);
  vi.mocked(studioClient.getEvalJob).mockResolvedValue({ ...detail, metrics: { schema_version: "1.0", spl_ref: 0.8, spl_euclid: 0.7, min_clearance_m: 0.42 } });
  vi.spyOn(studioClient, "getEvalArtifact").mockResolvedValue(new Blob());
  render(<EvalPage />);
  fireEvent.change(screen.getByLabelText("Job ID"), { target: { value: "eval-1" } }); fireEvent.click(screen.getByText("Load job"));
  expect(await screen.findByText("0.42 m")).toBeTruthy();
  await waitFor(() => expect(screen.getAllByText("Image preview unavailable in this browser.")).toHaveLength(2));
  expect(screen.queryAllByRole("img")).toHaveLength(0);
});
it("loads verbatim scientific labels, caveats, null scan value, manifest and authenticated PNG/GIF previews", async () => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response(new Blob(["image"])));
  vi.stubGlobal("fetch", fetch);
  const create = vi.fn().mockReturnValue("blob:preview");
  const revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = create;
    static revokeObjectURL = revoke;
  });
  const authenticated = new StudioClient({ token: "artifact-secret" });
  vi.spyOn(studioClient, "getEvalArtifact").mockImplementation((job, filename) => authenticated.getEvalArtifact(job, filename));
  const view = render(<EvalPage />);
  fireEvent.change(screen.getByLabelText("Job ID"), { target: { value: "eval-1" } });
  fireEvent.click(screen.getByText("Load job"));
  expect(await screen.findByText("Proxy SPL (Odom-aligned Ref)")).toBeTruthy();
  expect(screen.getByText("Proxy SPL (Odom-aligned Euclid)")).toBeTruthy();
  expect(screen.getByText("Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)")).toBeTruthy();
  expect(screen.queryByText("Min Obstacle Clearance")).toBeNull();
  expect(screen.getByText(/not global shortest collision-free geodesic SPL/)).toBeTruthy();
  expect(screen.getByText(/ignores obstacle topology/)).toBeTruthy();
  expect(screen.getByText(/without subtracting chassis/)).toBeTruthy();
  expect(screen.getByText(/Unavailable.*scan/)).toBeTruthy();
  expect(screen.getByText("run_manifest.json")).toBeTruthy();
  expect(screen.getByText("SHA-256: " + "a".repeat(64))).toBeTruthy();
  expect(screen.getByText("b".repeat(64))).toBeTruthy();
  await waitFor(() => expect(screen.getAllByRole("img")).toHaveLength(2));
  expect(screen.getByAltText("plot.png")).toHaveProperty("src", "blob:preview");
  expect(screen.getByAltText("trajectory.gif")).toHaveProperty("src", "blob:preview");
  expect(fetch).toHaveBeenCalledTimes(2);
  for (const [url, init] of fetch.mock.calls) {
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer artifact-secret");
    expect(String(url)).not.toContain("artifact-secret");
  }
  view.unmount();
  expect(revoke).toHaveBeenCalledTimes(2);
});
it("submits Compare and Extract inputs, browses a Windows folder and loads job status", async () => {
  const compare = vi.spyOn(studioClient, "startEvalCompare").mockResolvedValue(detail.job);
  const extract = vi.spyOn(studioClient, "startEvalExtract").mockResolvedValue({ ...detail.job, job_type: "extract" });
  vi.spyOn(studioClient, "getEvalArtifact").mockResolvedValue(new Blob());
  vi.spyOn(studioClient, "pickLocalFolder").mockResolvedValue({ selected_path: "C:/dataset", cancelled: false });
  render(<EvalPage />);
  fireEvent.change(screen.getByLabelText("Reference bag path"), { target: { value: "C:/ref.bag" } });
  fireEvent.change(screen.getByLabelText("ViNT bag path"), { target: { value: "C:/vint.bag" } });
  fireEvent.click(screen.getByText("Compare Reference vs ViNT", { selector: "button" }));
  await waitFor(() => expect(compare).toHaveBeenCalledWith({ ref_bag_path: "C:/ref.bag", vint_bag_path: "C:/vint.bag", goal_thresh: 0.5, speed: 0.85, generate_gif: true }));
  expect(await screen.findByRole("status")).toHaveProperty("textContent", expect.stringContaining("SUCCEEDED"));
  fireEvent.click(screen.getByText("Browse Folder"));
  await waitFor(() => expect(screen.getByLabelText("Input directory")).toHaveProperty("value", "C:/dataset"));
  fireEvent.click(screen.getByLabelText("Force overwrite"));
  fireEvent.click(screen.getByText("Extract ViNT Dataset", { selector: "button" }));
  await waitFor(() => expect(extract).toHaveBeenCalledWith({ input_dir: "C:/dataset", rate_hz: 4, max_pause_sec: 4, force: true }));
});
