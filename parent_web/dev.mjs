import { createServer } from "node:http";
import { readdir, readFile } from "node:fs/promises";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const port = Number(process.env.PORT) || 8788;
const root = fileURLToPath(new URL(".", import.meta.url));
const publicDir = join(root, "public");
const mimeTypes = new Map([[".css", "text/css; charset=utf-8"], [".html", "text/html; charset=utf-8"], [".js", "text/javascript; charset=utf-8"], [".svg", "image/svg+xml"], [".png", "image/png"], [".ico", "image/x-icon"], [".webmanifest", "application/manifest+json; charset=utf-8"]]);
const assets = {};

async function addAssets(dir, prefix = "") {
  for (const item of await readdir(dir, { withFileTypes: true })) {
    const path = join(dir, item.name);
    if (item.isDirectory()) await addAssets(path, `${prefix}/${item.name}`);
    else {
      const extension = extname(item.name).toLowerCase();
      const bytes = await readFile(path);
      const binary = [".png", ".ico"].includes(extension);
      assets[`${prefix}/${item.name}`] = { body: bytes.toString(binary ? "base64url" : "utf8"), base64: binary, type: mimeTypes.get(extension) || "application/octet-stream" };
    }
  }
}

await addAssets(publicDir);
globalThis.__STATIC_ASSETS__ = assets;
const { default: worker } = await import("./worker.mjs");
const objects = new Map();
const bucket = {
  async get(key) {
    const value = objects.get(key);
    return value === undefined ? null : { json: async () => JSON.parse(value) };
  },
  async put(key, value) { objects.set(key, value); },
};
const env = {
  BUCKET: bucket,
  ACCESS_CODE_HASH: createHash("sha256").update("synthetic-access-code").digest("hex"),
  PUBLISH_SECRET: "synthetic-publisher-secret-long-value-for-local-development",
};

export const server = createServer(async (incoming, outgoing) => {
  try {
    const chunks = [];
    for await (const chunk of incoming) chunks.push(chunk);
    const body = chunks.length ? Buffer.concat(chunks) : undefined;
    const headers = new Headers();
    for (const [name, value] of Object.entries(incoming.headers)) {
      if (Array.isArray(value)) headers.set(name, value.join(", "));
      else if (value !== undefined) headers.set(name, value);
    }
    const request = new Request(`http://127.0.0.1:${port}${incoming.url}`, { method: incoming.method, headers, body, ...(body ? { duplex: "half" } : {}) });
    const response = await worker.fetch(request, env, {});
    outgoing.writeHead(response.status, Object.fromEntries(response.headers.entries()));
    outgoing.end(incoming.method === "HEAD" ? undefined : Buffer.from(await response.arrayBuffer()));
  } catch {
    outgoing.writeHead(500, { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" });
    outgoing.end("Internal server error");
  }
});

server.listen(port, "127.0.0.1", () => {
  if (process.env.STOPTIME_DEMO) return;
  console.log(`Synthetic local preview listening at http://127.0.0.1:${port}`);
  console.log("This preview uses empty synthetic data; no collector or account is connected.");
});
