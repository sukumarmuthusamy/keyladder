import { formatDuration, formatRelative } from './format';

describe('formatDuration', () => {
  it.each([
    [0, '0 ms'],
    [850, '850 ms'],
    [1240, '1.24 s'],
    [12_500, '12.5 s'],
    [125_000, '2m 05s'],
    [3 * 3600_000 + 12 * 60_000, '3h 12m'],
    [52 * 3600_000, '2d 4h'],
  ])('%d → %s', (ms, out) => {
    expect(formatDuration(ms)).toBe(out);
  });
});

it('formatRelative handles future and past', () => {
  const now = new Date('2026-01-01T00:00:00Z');
  expect(formatRelative(new Date('2026-01-01T03:12:00Z'), now)).toBe('in 3h 12m');
  expect(formatRelative(new Date('2025-12-31T23:56:00Z'), now)).toBe('4m 00s ago');
});
