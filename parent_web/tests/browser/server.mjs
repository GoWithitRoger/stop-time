// Offline browser fixture. Only synthetic credentials/data; loopback binding only.
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { readFile } from 'node:fs/promises';
import worker from '../../dist/server/index.js';
if (process.env.TEST_NOW) {
  const now=Date.parse(process.env.TEST_NOW);
  if (!Number.isFinite(now)) throw new Error('Invalid synthetic clock');
  Date.now=()=>now;
}
const sqlite = new DatabaseSync(':memory:');
for (const name of ['0000_push_alerts.sql','0001_viewer_access_reset.sql','0002_scheduled_reminders.sql','0003_latest_snapshot.sql']) {
  sqlite.exec(await readFile(new URL(`../../drizzle/${name}`, import.meta.url), 'utf8'));
}
const statement = (sql, values = []) => ({
  bind(...args) { return statement(sql,args); },
  async first() { return sqlite.prepare(sql).get(...values) ?? null; },
  async all() { return { results: sqlite.prepare(sql).all(...values) }; },
  async run() { return { meta: { changes: Number(sqlite.prepare(sql).run(...values).changes) } }; },
});
const env = {
  DB: { prepare: sql => statement(sql) }, SNAPSHOT_STORAGE:'d1',
  ACCESS_CODE_HASH: createHash('sha256').update('synthetic-browser-code').digest('hex'),
  PUBLISH_SECRET: 'synthetic-browser-publisher-secret-not-a-real-credential',
};
const server = createServer(async (incoming,outgoing) => {
  try {
    const chunks=[];
    for await (const chunk of incoming) chunks.push(chunk);
    const body=chunks.length?Buffer.concat(chunks):undefined;
    const request=new Request(`http://localhost:8789${incoming.url}`,{
      method:incoming.method, headers:incoming.headers, ...(body?{body,duplex:'half'}:{}),
    });
    const response=await worker.fetch(request,env,{waitUntil: promise => promise.catch(()=>{})});
    if (process.env.TEST_REFERRER_POLICY) response.headers.set("Referrer-Policy",process.env.TEST_REFERRER_POLICY);
    if (incoming.url === "/sign-in") console.log(JSON.stringify({path:incoming.url,origin:incoming.headers.origin,fetchSite:incoming.headers["sec-fetch-site"],status:response.status}));
    outgoing.writeHead(response.status,Object.fromEntries(response.headers));
    outgoing.end(Buffer.from(await response.arrayBuffer()));
  } catch(error) {
    console.error(error);
    outgoing.writeHead(500);outgoing.end('Synthetic test server error');
  }
});
server.listen(8789,'127.0.0.1');
