import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

function readPackageVersion(): string {
  const pkgPath = path.resolve(__dirname, "package.json");
  const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8")) as { version?: unknown };
  if (typeof pkg.version !== "string" || pkg.version.trim().length === 0) {
    throw new Error("frontend/package.json must define a non-empty string version");
  }
  return pkg.version.trim();
}

/**
 * Emits exact build-time precache URL list & deterministic build hash into dist/sw.js and
 * all application JS chunks (1c §7.1, VD-D01, VR-07).
 */
function smartrssSwManifestPlugin(): Plugin {
  return {
    name: "smartrss-sw-manifest",
    apply: "build",
    generateBundle(_options, bundle) {
      const precache = new Set<string>([
        "/",
        "/index.html",
        "/manifest.webmanifest",
        "/icons/icon.svg",
      ]);
      const hash = crypto.createHash("sha256");

      const sortedEntries = Object.entries(bundle).sort(([a], [b]) => a.localeCompare(b));
      for (const [fileName, item] of sortedEntries) {
        if (fileName === "sw.js" || fileName.endsWith(".map")) {
          continue;
        }
        precache.add("/" + fileName);
        if (item.type === "chunk") {
          hash.update(fileName + ":" + item.code);
        } else if (item.type === "asset") {
          hash.update(fileName + ":" + String(item.source));
        }
      }

      const buildHash = hash.digest("hex").slice(0, 12);
      const manifestJson = JSON.stringify(Array.from(precache).sort());

      let swReplaced = false;
      let appReplaced = false;

      const swChunk = bundle["sw.js"];
      if (swChunk && swChunk.type === "chunk") {
        swChunk.code = swChunk.code.replace("__SMARTRSS_PRECACHE_MANIFEST__", manifestJson);
      }

      for (const [fileName, item] of sortedEntries) {
        if (item.type === "chunk" && item.code.includes("__SMARTRSS_BUILD_HASH__")) {
          item.code = item.code.replaceAll("__SMARTRSS_BUILD_HASH__", JSON.stringify(buildHash));
          if (fileName === "sw.js") {
            swReplaced = true;
          } else {
            appReplaced = true;
          }
        }
      }

      if (!swReplaced || !appReplaced) {
        throw new Error(
          `smartrss-sw-manifest: failed to inject __SMARTRSS_BUILD_HASH__ (swReplaced=${swReplaced}, appReplaced=${appReplaced})`,
        );
      }
    },
  };
}

export default defineConfig(({ command }) => {
  const appVersion = readPackageVersion();
  return {
    plugins: [react(), tailwindcss(), smartrssSwManifestPlugin()],
    define: {
      __SMARTRSS_APP_VERSION__: JSON.stringify(appVersion),
      ...(command === "serve" ? { __SMARTRSS_BUILD_HASH__: JSON.stringify("dev") } : {}),
    },
    server: {
      port: 5173,
      strictPort: true,
    },
    preview: {
      port: 4173,
      strictPort: true,
    },
    build: {
      target: "es2022",
      sourcemap: false,
      rollupOptions: {
        input: {
          main: path.resolve(__dirname, "index.html"),
          sw: path.resolve(__dirname, "src/sw/sw.ts"),
        },
        output: {
          entryFileNames(chunkInfo) {
            if (chunkInfo.name === "sw") {
              return "sw.js";
            }
            return "assets/[name]-[hash].js";
          },
          chunkFileNames: "assets/[name]-[hash].js",
          assetFileNames: "assets/[name]-[hash][extname]",
        },
      },
    },
  };
});
