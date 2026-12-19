import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

export default defineConfig({
  root: fileURLToPath(new URL(".", import.meta.url)),
  envDir: false,
  plugins: [vue()],
  resolve: { dedupe: ["vue"] },
  server: { host: "127.0.0.1", port: 5187, strictPort: true },
});
