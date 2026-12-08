import { defineConfig } from "vite";

function backendProxy(target) {
  return {
    target,
    changeOrigin: false,
    configure(proxy) {
      proxy.on("proxyReq", (proxyReq, req) => {
        if (req.headers.host) {
          proxyReq.setHeader("host", req.headers.host);
        }
      });
    }
  };
}

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: 8765,
    strictPort: true,
    proxy: {
      "/data.json": backendProxy("http://127.0.0.1:8766"),
      "/api": backendProxy("http://127.0.0.1:8766")
    }
  }
});
