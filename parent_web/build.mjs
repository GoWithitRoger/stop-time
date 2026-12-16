import { cp, mkdir, readFile, readdir } from "node:fs/promises";
import { extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = fileURLToPath(new URL(".", import.meta.url));
const publicDir = join(root, "public");
const outputDir = join(root, "dist");
const mimeTypes = new Map([
  [".css", "text/css; charset=utf-8"], [".html", "text/html; charset=utf-8"],
  [".js", "text/javascript; charset=utf-8"], [".svg", "image/svg+xml"],
  [".png", "image/png"], [".ico", "image/x-icon"], [".webmanifest", "application/manifest+json; charset=utf-8"],
]);

async function collect(dir) {
  const files = {};
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const absolute = join(dir, entry.name);
    if (entry.isDirectory()) Object.assign(files, await collect(absolute));
    else {
      const extension = extname(entry.name).toLowerCase();
      const key = `/${relative(publicDir, absolute).split(sep).join("/")}`;
      const bytes = await readFile(absolute);
      const binary = [".png", ".ico"].includes(extension);
      files[key] = { body: bytes.toString(binary ? "base64url" : "utf8"), base64: binary, type: mimeTypes.get(extension) || "application/octet-stream" };
    }
  }
  return files;
}

await mkdir(join(outputDir, "server"), { recursive: true });
await mkdir(join(outputDir, "client"), { recursive: true });
await cp(publicDir, join(outputDir, "client"), { recursive: true });
const assets = await collect(publicDir);
await build({
  entryPoints: [join(root, "worker.mjs")],
  outfile: join(outputDir, "server", "index.js"),
  bundle: true,
  format: "esm",
  platform: "neutral",
  target: "es2022",
  define: { "globalThis.__STATIC_ASSETS__": JSON.stringify(assets) },
  legalComments: "none",
});
console.log(`Built ${Object.keys(assets).length} static assets and Worker entrypoint.`);
