import { afterEach, expect, it } from "vitest";
import { clearPanelExtensions, getPanelExtension, listPanelExtensions, registerPanelExtension } from "../src/extensions/registry";

afterEach(clearPanelExtensions);

it("resolves registered panels by id without silent replacement or list mutation", () => {
  const panel = { id: "depth", component: () => <div>Depth</div> };
  registerPanelExtension(panel);
  expect(getPanelExtension("depth")).toBe(panel);
  expect(getPanelExtension("unknown")).toBeUndefined();
  expect(() => registerPanelExtension({ ...panel })).toThrow();
  listPanelExtensions().pop();
  expect(listPanelExtensions()).toEqual([panel]);
  clearPanelExtensions();
  expect(getPanelExtension("depth")).toBeUndefined();
});
