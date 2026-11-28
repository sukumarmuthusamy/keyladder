import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export const STATE_FILE = join(import.meta.dirname, '..', 'test-results', '.e2e-state.json');

export interface E2EState {
  baseURL: string;
  token: string;
  pid: number;
  dataDir: string;
  logPath: string;
}

export function readState(): E2EState {
  return JSON.parse(readFileSync(STATE_FILE, 'utf8')) as E2EState;
}
