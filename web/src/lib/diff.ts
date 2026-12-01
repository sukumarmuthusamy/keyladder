/**
 * Small, dependency-free JSON diff for the Routes page (published version vs draft, ADR 0010).
 */

/** JSON with object keys sorted at every level, so equal configs always print identically. */
export function stableStringify(value: unknown): string {
  return JSON.stringify(sortKeys(value), null, 2);
}

function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys);
  if (value !== null && typeof value === 'object') {
    const obj = value as Record<string, unknown>;
    return Object.fromEntries(
      Object.keys(obj)
        .sort()
        .map((k) => [k, sortKeys(obj[k])]),
    );
  }
  return value;
}

export interface DiffLine {
  kind: 'same' | 'add' | 'del';
  text: string;
}

/** Line diff (longest common subsequence). `before` lines missing from `after` are `del`, new ones `add`. */
export function lineDiff(before: string, after: string): DiffLine[] {
  const a = before === '' ? [] : before.split('\n');
  const b = after === '' ? [] : after.split('\n');
  const n = a.length;
  const m = b.length;
  const w = m + 1;
  // lcs[i * w + j] = LCS length of a[i:] and b[j:] (flat table, zero-filled borders)
  const lcs = new Uint32Array((n + 1) * w);
  const at = (i: number, j: number): number => lcs[i * w + j] ?? 0;
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      lcs[i * w + j] = a[i] === b[j] ? at(i + 1, j + 1) + 1 : Math.max(at(i + 1, j), at(i, j + 1));
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n || j < m) {
    const x = a[i];
    const y = b[j];
    if (x !== undefined && y !== undefined && x === y) {
      out.push({ kind: 'same', text: x });
      i++;
      j++;
    } else if (x !== undefined && (y === undefined || at(i + 1, j) >= at(i, j + 1))) {
      out.push({ kind: 'del', text: x });
      i++;
    } else if (y !== undefined) {
      out.push({ kind: 'add', text: y });
      j++;
    }
  }
  return out;
}

/** Diff of two JSON values, printed with sorted keys. */
export function jsonDiff(before: unknown, after: unknown): DiffLine[] {
  return lineDiff(
    before === undefined ? '' : stableStringify(before),
    after === undefined ? '' : stableStringify(after),
  );
}

export function hasChanges(lines: DiffLine[]): boolean {
  return lines.some((l) => l.kind !== 'same');
}
