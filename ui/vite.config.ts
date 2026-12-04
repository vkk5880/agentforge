/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const backend = process.env.AGENTFORGE_BACKEND_URL ?? "http://localhost:8000";

// Server-side only: the owner token is added to proxied requests here and never reaches the
// browser bundle (the name has no VITE_ prefix).
const ownerToken = process.env.AGENTFORGE_OWNER_TOKEN;

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    // Codespaces forwards the dev server under *.app.github.dev
    allowedHosts: [".app.github.dev"],
    proxy: {
      "/api/v1": {
        target: backend,
        changeOrigin: true,
        headers: ownerToken ? { "X-Owner-Token": ownerToken } : {},
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/test/**/*.test.{ts,tsx}"],
  },
});
