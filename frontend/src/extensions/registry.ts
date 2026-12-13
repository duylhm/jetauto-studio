import type { ComponentType } from "react";

export interface PanelExtension {
  readonly id: string;
  readonly component: ComponentType;
}

const panels = new Map<string, PanelExtension>();

export function registerPanelExtension(panel: PanelExtension) {
  if (!panel.id.trim() || panels.has(panel.id)) throw new Error("Invalid or duplicate panel id");
  panels.set(panel.id, panel);
}

export function getPanelExtension(id: string) {
  return panels.get(id);
}

export function listPanelExtensions() {
  return Array.from(panels.values());
}

export function clearPanelExtensions() {
  panels.clear();
}
