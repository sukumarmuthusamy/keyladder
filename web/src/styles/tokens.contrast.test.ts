// @vitest-environment node
/// <reference types="node" />
/**
 * WCAG 2.2 contrast checks for every text / status / UI token pair, in both themes.
 * Reads tokens.css directly so the numbers in README.md can be regenerated with
 * `npm run test -- tokens.contrast` (the table is printed with REPORT_CONTRAST=1).
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const css = readFileSync(fileURLToPath(new URL('./tokens.css', import.meta.url)), 'utf8');

function block(selectorStart: string, from = 0): Record<string, string> {
  const start = css.indexOf(selectorStart, from);
  if (start < 0) throw new Error(`missing block ${selectorStart}`);
  const open = css.indexOf('{', start);
  const close = css.indexOf('}', open);
  const vars: Record<string, string> = {};
  for (const m of css.slice(open + 1, close).matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6,8})\s*;/g)) {
    vars[m[1]!] = m[2]!.toLowerCase();
  }
  return vars;
}

const light = block(":root,\n[data-theme='light']");
const dark = block("[data-theme='dark']");
const darkMedia = block(
  ':root:not([data-theme])',
  css.indexOf('@media (prefers-color-scheme: dark)'),
);

function luminance(hex: string): number {
  const n = hex.replace('#', '').slice(0, 6);
  const [r, g, b] = [0, 2, 4].map((i) => parseInt(n.slice(i, i + 2), 16) / 255) as [
    number,
    number,
    number,
  ];
  const lin = (c: number) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function contrast(a: string, b: string): number {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (l1 + 0.05) / (l2 + 0.05);
}

const TEXT = 4.5;
const UI = 3;
const tones = ['neutral', 'info', 'success', 'warning', 'danger', 'violet'];

/** [foreground, background, minimum] */
const pairs: [string, string, number][] = [
  ...['text', 'text-2', 'text-3'].flatMap((fg) =>
    ['bg', 'surface', 'surface-2'].map((bg) => [fg, bg, TEXT] as [string, string, number]),
  ),
  ['text', 'surface-3', TEXT],
  ['text-2', 'surface-3', TEXT],
  ['accent', 'bg', TEXT],
  ['accent', 'surface', TEXT],
  ['accent', 'accent-soft', TEXT],
  ['accent-text', 'accent', TEXT],
  ['on-ink', 'ink', TEXT],
  ['on-ink', 'ink-hover', TEXT],
  ['text', 'code-bg', TEXT],
  ['text-2', 'code-bg', TEXT],
  ...tones.flatMap((t) => [
    [`${t}-fg`, `${t}-bg`, TEXT] as [string, string, number],
    [`${t}-fg`, 'surface', TEXT] as [string, string, number],
    [`${t}-fg`, 'bg', TEXT] as [string, string, number],
    [`${t}-solid`, 'surface', UI] as [string, string, number],
  ]),
  ['border-input', 'surface', UI],
  ['border-input', 'bg', UI],
  ['focus', 'bg', UI],
  ['focus', 'surface', UI],
  ['focus', 'surface-2', UI],
  ['meter-used', 'meter-track', UI],
  ['meter-used', 'surface', UI],
  ['meter-reserve', 'meter-track', UI],
  ['meter-reserve', 'surface', UI],
];

describe.each([
  ['light', light],
  ['dark', dark],
])('%s theme contrast', (name, vars) => {
  const rows = pairs.map(([fg, bg, min]) => {
    const a = vars[fg];
    const b = vars[bg];
    if (!a || !b) throw new Error(`${name}: missing token ${!a ? fg : bg}`);
    return { fg, bg, min, ratio: Math.round(contrast(a, b) * 100) / 100 };
  });

  if (process.env.REPORT_CONTRAST) {
    console.log(
      `\n${name}\n` +
        rows.map((r) => `${r.fg} on ${r.bg}: ${r.ratio.toFixed(2)} (min ${r.min})`).join('\n'),
    );
  }

  it.each(rows)('$fg on $bg ≥ $min', ({ ratio, min }) => {
    expect(ratio).toBeGreaterThanOrEqual(min);
  });
});

it('prefers-color-scheme dark block matches [data-theme=dark] exactly', () => {
  expect(darkMedia).toEqual(dark);
});
