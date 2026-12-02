import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, "../..");

// Single .env at the repo root, shared with the API. Real env vars win over the file.
try {
  process.loadEnvFile(path.join(repoRoot, ".env"));
} catch {
  // no .env — fine in CI / containers
}

/** @type {import('next').NextConfig} */
const nextConfig = {
  // Standalone output is only used by the Docker image (symlink-heavy, flaky on Windows).
  output: process.env.NEXT_OUTPUT === "standalone" ? "standalone" : undefined,
  outputFileTracingRoot: repoRoot,
  transpilePackages: ["@devpilot/shared-types"],
  images: {
    remotePatterns: [{ protocol: "https", hostname: "avatars.githubusercontent.com" }],
  },
};

export default nextConfig;
