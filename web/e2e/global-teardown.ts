import { existsSync, readFileSync, rmSync } from 'node:fs';
import { STATE_FILE } from './state';
import type { E2EState } from './state';

export default function globalTeardown() {
  if (!existsSync(STATE_FILE)) return;
  const s = JSON.parse(readFileSync(STATE_FILE, 'utf8')) as E2EState;
  try {
    // Negative pid: the whole process group (uv + the python server).
    process.kill(-s.pid, 'SIGTERM');
  } catch {
    /* already gone */
  }
  if (!process.env.KEYLADDER_E2E_KEEP) rmSync(s.dataDir, { recursive: true, force: true });
  rmSync(STATE_FILE, { force: true });
}
