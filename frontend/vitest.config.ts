import fs from "node:fs";
import path from "node:path";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

const pkg = JSON.parse(fs.readFileSync(path.resolve(__dirname, "package.json"), "utf-8")) as {
  version: string;
};

export default defineConfig({
  plugins: [react()],
  define: {
    __SMARTRSS_PRECACHE_MANIFEST__: "[]",
    __SMARTRSS_BUILD_HASH__: '"test-build"',
    __SMARTRSS_APP_VERSION__: JSON.stringify(pkg.version),
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/test/unit/**/*.test.ts", "src/test/unit/**/*.test.tsx"],
    coverage: {
      provider: "v8",
      reporter: ["text", "json-summary", "html"],
      reportsDirectory: "./coverage",
      include: [
        "src/security/**/*.ts",
        "src/db/**/*.ts",
        "src/api/**/*.ts",
        "src/sync/**/*.ts",
        "src/search/**/*.ts",
        "src/reader/**/*.ts",
      ],
      exclude: ["src/test/**"],
    },
  },
});
