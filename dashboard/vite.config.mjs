import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import {previewPlugin, readOnlyProxy} from "./scripts/preview.mjs";

export default defineConfig({
  build: {
    outDir: "dist/client",
  },
  optimizeDeps: {
    include: ["react", "react-dom/client"],
  },
  server: {
    host: "127.0.0.1",
    cors: false,
    proxy: { "/api/": readOnlyProxy },
    allowedHosts: ["terminal.local"],
    warmup: {
      clientFiles: ["./src/main.jsx"],
    },
  },
  preview: { proxy: {} },
  plugins: [react(), previewPlugin()],
});
