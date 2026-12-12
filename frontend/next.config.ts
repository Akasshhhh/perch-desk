import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Standalone output keeps the runtime image small; the server can still proxy
  // every backend call, so the browser never talks to FastAPI directly (no CORS).
  output: "standalone",
  reactStrictMode: true,
};

export default nextConfig;
