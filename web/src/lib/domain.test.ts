import type { Credential } from '@/api/types';
import {
  credentialHealth,
  formatMicroUsd,
  formatPricePerMtok,
  hasDemoData,
  nextPriority,
  reasonText,
} from './domain';

const base = {
  enabled: true,
  expires_at: null,
  health_state: 'unknown',
  cooldown_until: null,
  name: 'x',
  priority: 1,
} as unknown as Credential;
const now = new Date('2026-11-27T10:00:00Z');

describe('credentialHealth', () => {
  it('orders disabled > expired > quarantined > cooldown > state', () => {
    expect(credentialHealth({ ...base, enabled: false }, now).status).toBe('disabled');
    expect(credentialHealth({ ...base, expires_at: '2026-11-01T00:00:00Z' }, now).status).toBe(
      'expired',
    );
    expect(credentialHealth({ ...base, health_state: 'quarantined' }, now).status).toBe(
      'quarantined',
    );
    expect(credentialHealth({ ...base, cooldown_until: '2026-11-27T10:05:00Z' }, now)).toEqual({
      status: 'cooldown',
      detail: 'ends in 5m 00s',
    });
    expect(
      credentialHealth(
        { ...base, cooldown_until: '2026-11-27T09:00:00Z', health_state: 'healthy' },
        now,
      ).status,
    ).toBe('healthy');
    expect(credentialHealth(base, now).status).toBe('unknown');
  });
});

it('formats money and prices without hiding small amounts', () => {
  expect(formatMicroUsd(0)).toBe('$0');
  expect(formatMicroUsd(12)).toBe('$0.000012');
  expect(formatMicroUsd(25_000)).toBe('$0.0250');
  expect(formatMicroUsd(3_500_000)).toBe('$3.50');
  expect(formatMicroUsd(null)).toBe('—');
  expect(formatPricePerMtok(150_000)).toBe('$0.15 / 1M');
});

it('explains reason codes', () => {
  expect(reasonText('missing_capability:tools')).toBe('Model does not support tools');
  expect(reasonText('capability_unknown:vision')).toBe('Support for vision is unknown');
  expect(reasonText('cooldown')).toMatch(/cooldown/i);
  expect(reasonText('something_new')).toBe('something_new');
});

it('detects demo data and next priority', () => {
  expect(hasDemoData([{ ...base, name: 'DEMO-mock' }], [])).toBe(true);
  expect(hasDemoData([base], [])).toBe(false);
  expect(
    nextPriority([
      { ...base, priority: 4 },
      { ...base, priority: 2 },
    ]),
  ).toBe(5);
  expect(nextPriority(undefined)).toBe(1);
});
