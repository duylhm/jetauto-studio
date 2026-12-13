import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig(({ mode }) => ({
  root: (import.meta as ImportMeta & { dirname: string }).dirname,
  // Keep Windows drive aliases stable in Vitest. Production resolves pnpm links.
  resolve: { preserveSymlinks: mode === "test" },
  plugins: [react(), tailwindcss()],
  test: { environment: "jsdom", include: ["tests/**/*.test.{ts,tsx}"] },
}));
