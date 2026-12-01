import { describe, expect, it } from 'vitest';
import { hasChanges, jsonDiff, lineDiff, stableStringify } from './diff';

describe('stableStringify', () => {
  it('sorts keys at every level', () => {
    expect(stableStringify({ b: 1, a: { d: 2, c: [{ z: 1, y: 2 }] } })).toBe(
      stableStringify({ a: { c: [{ y: 2, z: 1 }], d: 2 }, b: 1 }),
    );
  });
});

describe('lineDiff', () => {
  it('marks removed and added lines around common ones', () => {
    expect(lineDiff('a\nb\nc', 'a\nx\nc')).toEqual([
      { kind: 'same', text: 'a' },
      { kind: 'del', text: 'b' },
      { kind: 'add', text: 'x' },
      { kind: 'same', text: 'c' },
    ]);
  });
  it('handles empty sides', () => {
    expect(lineDiff('', 'a')).toEqual([{ kind: 'add', text: 'a' }]);
    expect(lineDiff('a', '')).toEqual([{ kind: 'del', text: 'a' }]);
  });
});

describe('jsonDiff', () => {
  it('ignores key order and reports a changed value', () => {
    const same = jsonDiff(
      { strategy: 'priority', max_attempts: 3 },
      { max_attempts: 3, strategy: 'priority' },
    );
    expect(hasChanges(same)).toBe(false);
    const changed = jsonDiff({ strategy: 'priority' }, { strategy: 'latency' });
    expect(changed.filter((l) => l.kind === 'del').map((l) => l.text.trim())).toEqual([
      '"strategy": "priority"',
    ]);
    expect(changed.filter((l) => l.kind === 'add').map((l) => l.text.trim())).toEqual([
      '"strategy": "latency"',
    ]);
  });
});
