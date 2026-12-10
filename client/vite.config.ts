import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// Tauri 开发时用固定端口（src-tauri/tauri.conf.json 的 devUrl）；浏览器里直接 pnpm dev 时是 mock 模式
export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: { port: 1420, strictPort: true },
  envPrefix: ["VITE_", "TAURI_ENV_"],
  build: { target: "es2022", outDir: "dist" },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
});
