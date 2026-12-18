import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import type { ProxyOptions } from "vite";
import { defineConfig } from "vitest/config";
import { attachLocalApiToken } from "./localApiToken.js";

const srcUrl = (import.meta as unknown as { url: string }).url;
const srcDir = decodeURIComponent(
  new URL("./src", srcUrl).pathname,
).replace(/^\/([A-Za-z]:)/, "$1");

const apiProxy: Record<string, ProxyOptions> = {
  "/api": {
    target: "http://127.0.0.1:8000",
    changeOrigin: true,
    rewrite: (reqPath: string) => reqPath.replace(/^\/api/, ""),
    // Adds the backend's local API token server-side (see localApiToken.js).
    configure: (proxy) => attachLocalApiToken(proxy),
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": srcDir,
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: apiProxy,
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
    proxy: apiProxy,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: "./src/test/setup.ts",
    css: false,
    // Route-rendering tests take ~5 s on a laptop; the 5 s default flakes under load.
    testTimeout: 20000,
  },
});
