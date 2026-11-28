import type { EvalScenario } from '@/api/types';
import { estimatedLoad, gateValueText, groupByCategory, selectionToIds } from './evalUtils';

const sc = (id: string, category: string, slow = false): EvalScenario => ({
  id,
  category,
  slow,
  title: id,
  description: '',
  digest: '',
  max_concurrency: 1,
  requests: 2,
  tags: [],
  version: 1,
});
const items = [
  sc('policy.a', 'policy'),
  sc('policy.b', 'policy'),
  sc('reliability.x', 'reliability'),
  sc('reliability.slow', 'reliability', true),
];

describe('eval selection', () => {
  it('groups in the documented category order', () => {
    expect(groupByCategory(items).map(([c]) => c)).toEqual(['reliability', 'policy']);
  });
  it('sends whole categories by name and partial ones by id; skips slow unless asked', () => {
    expect(
      selectionToIds(items, new Set(['policy.a', 'policy.b', 'reliability.x']), false),
    ).toEqual(['reliability.x', 'policy']);
    expect(selectionToIds(items, new Set(['policy.a']), false)).toEqual(['policy.a']);
    expect(selectionToIds(items, new Set(['reliability.x', 'reliability.slow']), true)).toEqual([
      'reliability',
    ]);
  });
  it('estimates load with passes', () => {
    expect(estimatedLoad(items, new Set(['policy.a', 'policy.b']), 2)).toBe(8);
  });
});

describe('gateValueText', () => {
  it('never turns not_measured into a number', () => {
    expect(
      gateValueText({ key: 'k', status: 'not_measured', value: 0, unit: '%', reason: 'no data' }),
    ).toBe('Not measured');
  });
  it('formats percentages, violations and overhead', () => {
    expect(gateValueText({ key: 'k', status: 'pass', value: 100, unit: '%' })).toBe('100%');
    expect(gateValueText({ key: 'k', status: 'fail', value: 2, unit: 'violations' })).toBe(
      '2 violations',
    );
    expect(
      gateValueText({
        key: 'k',
        status: 'recorded',
        value: { measured: true, p50_ms: 1.2, p95_ms: 3.4 },
      }),
    ).toBe('p50 1.2 ms · p95 3.4 ms');
  });
});
