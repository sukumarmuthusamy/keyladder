import axe from 'axe-core';

/**
 * Run axe-core against a rendered container. color-contrast is disabled because jsdom
 * cannot compute styles; contrast is verified numerically in tokens.contrast.test.ts.
 */
export async function axeViolations(container: Element = document.body) {
  const result = await axe.run(container, {
    rules: { 'color-contrast': { enabled: false }, region: { enabled: false } },
  });
  return result.violations.map((v) => ({
    id: v.id,
    help: v.help,
    nodes: v.nodes.map((n) => n.html),
  }));
}

export async function expectNoAxeViolations(container: Element = document.body) {
  expect(await axeViolations(container)).toEqual([]);
}
