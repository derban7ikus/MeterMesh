import { defineConfig } from "vite";

const vitePort = Number(process.env.METERMESH_VITE_PORT || 8765);
const apiPort = Number(process.env.METERMESH_API_PORT || 8766);

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: vitePort,
    strictPort: true,
    proxy: {
      "/data.json": `http://127.0.0.1:${apiPort}`,
      "/api": `http://127.0.0.1:${apiPort}`
    }
  }
});
