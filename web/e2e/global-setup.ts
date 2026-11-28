import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { STATE_FILE } from './state';

const repoRoot = resolve(import.meta.dirname, '..', '..');

function freePort(): Promise<number> {
  return new Promise((ok, fail) => {
    const srv = createServer();
    srv.once('error', fail);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close(() => ok(port));
    });
  });
}

async function waitFor<T>(
  fn: () => Promise<T | undefined> | T | undefined,
  what: string,
  ms = 60_000,
): Promise<T> {
  const until = Date.now() + ms;
  for (;;) {
    try {
      const v = await fn();
      if (v !== undefined) return v;
    } catch {
      /* not yet */
    }
    if (Date.now() > until) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 250));
  }
}

export default async function globalSetup() {
  if (process.env.KEYLADDER_E2E_BASE_URL)
    throw new Error('This suite starts its own gateway; unset KEYLADDER_E2E_BASE_URL.');
  const port = await freePort();
  const dataDir = mkdtempSync(join(tmpdir(), 'keyladder-e2e-'));
  const logPath = join(dataDir, 'server.log');
  const log = openSync(logPath, 'w');
  const child = spawn(
    'uv',
    ['run', 'keyladder', 'serve', '--demo', '--host', '127.0.0.1', '--port', String(port)],
    {
      cwd: repoRoot,
      env: { ...process.env, KEYLADDER_DATA_DIR: dataDir },
      stdio: ['ignore', log, log],
      detached: true,
    },
  );
  child.unref();
  const baseURL = `http://127.0.0.1:${port}`;
  await waitFor(
    async () => ((await fetch(`${baseURL}/health/live`)).ok ? true : undefined),
    'gateway /health/live',
  );
  const token = await waitFor(
    () => /setup\?token=([A-Za-z0-9_-]+)/.exec(readFileSync(logPath, 'utf8'))?.[1],
    'setup token in log',
  );
  mkdirSync(dirname(STATE_FILE), { recursive: true });
  writeFileSync(STATE_FILE, JSON.stringify({ baseURL, token, pid: child.pid, dataDir, logPath }));
}
