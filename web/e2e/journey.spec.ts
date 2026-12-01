import { execFileSync } from 'node:child_process';
import { mkdirSync } from 'node:fs';
import type { Page } from '@playwright/test';
import { browserStorageDump, expect, expectAccessible, test } from './fixtures';

/**
 * The owner journey against a real `keyladder serve --demo`:
 * setup → login → add a (fake) credential → reorder the ladder → create project + key (one-time reveal,
 * never stored) → real /v1 request with curl → trace with decision → revoke → request denied.
 * Each step runs axe and fails on any CSP violation (fixtures.ts).
 */
test.describe.configure({ mode: 'serial' });

const USER = 'owner';
const PASSWORD = 'Ladder-rungs-9-copper';
let virtualKey = '';
let requestId = '';
let evalRunId = '';

async function signIn(page: Page, baseURL: string) {
  await page.goto(`${baseURL}/login`);
  await page.getByRole('textbox', { name: /username/i }).fill(USER);
  await page
    .getByLabel(/password/i, { exact: false })
    .first()
    .fill(PASSWORD);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
}

function curlChat(baseURL: string, key: string): { status: number; headers: string } {
  const out = execFileSync(
    'curl',
    [
      '-sS',
      '-D',
      '-',
      '-o',
      '/dev/null',
      '-w',
      'HTTPSTATUS:%{http_code}',
      `${baseURL}/v1/chat/completions`,
      '-H',
      `Authorization: Bearer ${key}`,
      '-H',
      'Content-Type: application/json',
      '-d',
      JSON.stringify({
        model: 'demo',
        messages: [{ role: 'user', content: 'Hello from the E2E test' }],
      }),
    ],
    { encoding: 'utf8' },
  );
  const status = Number(/HTTPSTATUS:(\d+)/.exec(out)?.[1]);
  return { status, headers: out };
}

test('first-run setup with the token from the URL', async ({ page, state }) => {
  await page.goto(`${state.baseURL}/setup?token=${state.token}`);
  await expect(page.getByRole('heading', { level: 1, name: 'Set up Keyladder' })).toBeVisible();
  // The token is removed from the address bar immediately.
  await expect.poll(() => new URL(page.url()).search).toBe('');
  await expectAccessible(page, 'setup');
  await page.getByRole('textbox', { name: /username/i }).fill(USER);
  await page.getByLabel(/^password/i).fill(PASSWORD);
  await page.getByLabel(/confirm password/i).fill(PASSWORD);
  await page.getByRole('button', { name: 'Create owner account' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Demo mode' })).toBeVisible();
  await expectAccessible(page, 'overview');
});

test('sign out and sign in again', async ({ page, state }) => {
  await signIn(page, state.baseURL);
  await page.getByRole('button', { name: /^Account:/ }).click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Sign in' })).toBeVisible();
  await expectAccessible(page, 'login');
  await signIn(page, state.baseURL);
});

test('add a fake credential, then reorder the ladder', async ({ page, state }) => {
  await signIn(page, state.baseURL);
  await page
    .getByRole('navigation', { name: 'Main' })
    .getByRole('link', { name: 'Providers & Credentials' })
    .click();
  await expect(
    page.getByRole('heading', { level: 1, name: 'Providers & Credentials' }),
  ).toBeVisible();
  await expectAccessible(page, 'providers');

  await page.getByRole('button', { name: 'Add credential' }).first().click();
  const drawer = page.getByRole('dialog', { name: 'Add credential' });
  await drawer.getByRole('combobox', { name: /provider/i }).selectOption('mock');
  await drawer.getByRole('textbox', { name: /^name/i }).fill('e2e-fake');
  const secret = 'fake-secret-for-e2e-NOT-REAL-9876';
  await drawer.getByLabel(/api key/i).fill(secret);
  await drawer.getByRole('button', { name: 'Save credential' }).click();
  await expect(drawer.getByText('Fingerprint', { exact: true })).toBeVisible();
  await expect(drawer).not.toContainText(secret);
  expect(await browserStorageDump(page)).not.toContain(secret);
  await drawer.getByRole('button', { name: 'Close', exact: true }).click();

  const ladder = page.getByRole('list', { name: 'Global credential priority' });
  await expect(ladder.getByText('e2e-fake')).toBeVisible();
  const rows = ladder.getByRole('listitem');
  const before = await rows.allInnerTexts();
  expect(before.at(-1)).toContain('e2e-fake');
  await ladder.getByRole('button', { name: 'Move e2e-fake up' }).click();
  await expect(page.getByText('Priority ladder saved', { exact: true }).first()).toBeVisible();
  // Keyboard reordering: the moved item keeps focus and moves again with Enter.
  await expect(ladder.getByRole('button', { name: 'Move e2e-fake up' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByText('Priority ladder saved', { exact: true }).first()).toBeVisible();
  await page.reload();
  const reloaded = page.getByRole('list', { name: 'Global credential priority' });
  await expect(reloaded.getByText('e2e-fake')).toBeVisible();
  await expect
    .poll(async () =>
      (await reloaded.getByRole('listitem').allInnerTexts()).findIndex((t) =>
        t.includes('e2e-fake'),
      ),
    )
    .toBe(before.length - 3);
});

test('create a project and a key: shown once, never stored', async ({ page, state }) => {
  await signIn(page, state.baseURL);
  await page
    .getByRole('navigation', { name: 'Main' })
    .getByRole('link', { name: 'Projects & Keys' })
    .click();
  await expectAccessible(page, 'projects');
  await page.getByRole('button', { name: 'New project' }).first().click();
  const drawer = page.getByRole('dialog', { name: 'New project' });
  await drawer.getByRole('textbox', { name: /^name/i }).fill('E2E agents');
  await drawer.getByRole('combobox', { name: /default route/i }).selectOption('demo');
  await drawer.getByRole('button', { name: 'Create project' }).click();
  await expect(page.getByRole('rowheader', { name: /E2E agents/ })).toBeVisible();

  await page
    .getByRole('row', { name: /E2E agents/ })
    .getByRole('button', { name: 'New key' })
    .click();
  const form = page.getByRole('dialog', { name: 'New virtual key' });
  await form.getByRole('textbox', { name: /^name/i }).fill('e2e-key');
  await form.getByRole('button', { name: 'Create key' }).click();

  const reveal = page.getByRole('dialog', { name: /copy your new virtual key now/i });
  await expect(reveal).toBeVisible();
  virtualKey = (await reveal.getByLabel('New secret value').innerText()).trim();
  expect(virtualKey).toMatch(/^kl-/);
  await expectAccessible(page, 'one-time reveal');
  // Not in localStorage, sessionStorage or IndexedDB (only the theme and request token may be stored).
  const dump = await browserStorageDump(page);
  expect(dump).not.toContain(virtualKey);
  expect((JSON.parse(dump) as { indexedDB: string[] }).indexedDB).toEqual([]);
  // Cannot be dismissed without acknowledging.
  await page.keyboard.press('Escape');
  await expect(reveal).toBeVisible();
  await reveal.getByRole('checkbox', { name: /stored it/i }).check();
  await reveal.getByRole('button', { name: 'Done' }).click();
  await expect(reveal).toBeHidden();
  await expect(page.getByText(virtualKey)).toHaveCount(0);
  expect(await browserStorageDump(page)).not.toContain(virtualKey);
});

test('a real /v1 request with the key appears in Traces with its decision', async ({
  page,
  state,
}) => {
  const res = curlChat(state.baseURL, virtualKey);
  expect(res.status).toBe(200);
  requestId = /x-request-id: (\S+)/i.exec(res.headers)?.[1] ?? '';
  expect(requestId).toMatch(/^req_/);

  await signIn(page, state.baseURL);
  await page
    .getByRole('navigation', { name: 'Main' })
    .getByRole('link', { name: 'Traces' })
    .click();
  await expect(page.getByRole('link', { name: new RegExp(`trace ${requestId}`) })).toBeVisible();
  await expectAccessible(page, 'traces');
  await page.getByRole('link', { name: new RegExp(`trace ${requestId}`) }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Trace' })).toBeVisible();
  await expect(page.getByText(requestId).first()).toBeVisible();
  const chain = page.getByRole('list', { name: 'Ranked candidates in try order' });
  await expect(chain).toBeVisible();
  await expect(chain.getByText('Succeeded')).toBeVisible();
  await expect(page.getByRole('list', { name: `Attempts for ${requestId}` })).toBeVisible();
  await expectAccessible(page, 'trace detail');
});

test('revoking the key denies the next request', async ({ page, state }) => {
  await signIn(page, state.baseURL);
  await page
    .getByRole('navigation', { name: 'Main' })
    .getByRole('link', { name: 'Projects & Keys' })
    .click();
  await page.getByRole('button', { name: 'Actions for key e2e-key' }).click();
  await page.getByRole('menuitem', { name: /revoke/i }).click();
  const confirm = page.getByRole('dialog', { name: /revoke key e2e-key/i });
  await confirm.getByRole('textbox').fill('e2e-key');
  await confirm.getByRole('button', { name: 'Revoke key' }).click();
  await expect(page.getByText('Key e2e-key revoked', { exact: true })).toBeVisible();
  expect(curlChat(state.baseURL, virtualKey).status).toBe(401);
});

test('every main page renders real data accessibly', async ({ page, state }) => {
  test.setTimeout(240_000);
  await signIn(page, state.baseURL);
  const pages: [string, string][] = [
    ['/pools', 'Quota Pools'],
    ['/models', 'Models'],
    ['/routes', 'Routes'],
    ['/limits', 'Limits & Reserves'],
    ['/simulator', 'Simulator'],
    ['/playground', 'Playground'],
    ['/evals', 'Eval Lab'],
    ['/usage', 'Usage'],
    ['/status', 'Health'],
    ['/audit', 'Audit'],
    ['/settings', 'Settings'],
    ['/backup', 'Backup'],
  ];
  for (const [path, title] of pages) {
    await page.goto(`${state.baseURL}${path}`);
    await expect(page.getByRole('heading', { level: 1, name: title })).toBeVisible();
    await expect(page.locator('[aria-busy="true"]')).toHaveCount(0);
    await expect(page.getByText(/Could not load/)).toHaveCount(0);
    await expectAccessible(page, path);
  }
  // The simulator plans the demo route with no upstream call.
  await page.goto(`${state.baseURL}/simulator`);
  await page.getByRole('combobox', { name: 'model', exact: true }).fill('demo');
  await page.getByRole('button', { name: 'Simulate' }).click();
  await expect(page.getByRole('list', { name: 'Candidates in try order' })).toBeVisible();
  await expectAccessible(page, 'simulator result');

  // The playground runs a real request as the demo project (answered by the demo mock upstream).
  await page.goto(`${state.baseURL}/playground`);
  await page.getByRole('combobox', { name: 'Project' }).selectOption({ label: 'DEMO project' });
  await page.getByRole('combobox', { name: 'model', exact: true }).fill('demo');
  await page.getByRole('textbox', { name: 'User message' }).fill('Say hello.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  const traceLink = page.getByRole('link', { name: /^Decision trace req_/ });
  await expect(traceLink).toBeVisible();
  await expectAccessible(page, 'playground result');
  await traceLink.click();
  await expect(page.getByRole('heading', { level: 1, name: 'Trace' })).toBeVisible();

  // Health shows per-deployment state from the gateway.
  await page.goto(`${state.baseURL}/status`);
  await expect(
    page.getByRole('table', { name: 'Deployment health' }).getByRole('row').nth(1),
  ).toBeVisible();
});

test('eval lab: a small run of fast scenarios passes; its detail is accessible', async ({
  page,
  state,
}) => {
  test.setTimeout(240_000);
  await signIn(page, state.baseURL);
  await page.goto(`${state.baseURL}/evals`);
  await expect(page.getByRole('note', { name: /synthetic/i })).toContainText('not real providers');
  for (const id of [
    'policy.paid-disabled-by-default',
    'policy.strict-model-pin',
    'policy.attempt-cap',
  ]) {
    await page
      .locator('li', { hasText: `${id} ·` })
      .getByRole('checkbox')
      .check();
  }
  await expect(page.getByText(/3 scenarios selected/)).toBeVisible();
  await expectAccessible(page, 'eval lab');
  await page.getByRole('button', { name: 'Start run' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Eval run' })).toBeVisible();
  evalRunId = new URL(page.url()).pathname.split('/').pop() ?? '';
  // Polled while queued/running; a passing run shows its gates and per-scenario results.
  await expect(page.getByText('Passed', { exact: true }).first()).toBeVisible({ timeout: 180_000 });
  await expect(page.getByRole('region', { name: 'Gates' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Scenarios' })).toBeVisible();
  await expect(page.getByRole('button', { name: /policy\.attempt-cap/ })).toBeVisible();
  await expectAccessible(page, 'eval run detail');
  // Reports are downloads, never rendered in the page.
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Report .md' }).click();
  expect((await download).suggestedFilename()).toBe(`keyladder-eval-${evalRunId}.md`);
});

test('screenshots (KEYLADDER_SCREENS_DIR)', async ({ page, state }) => {
  test.setTimeout(240_000);
  const dir = process.env.KEYLADDER_SCREENS_DIR;
  test.skip(!dir, 'set KEYLADDER_SCREENS_DIR to write screenshots');
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  await signIn(page, state.baseURL);
  for (const scheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    const shots: [string, string, (() => Promise<void>)?][] = [
      ['overview', '/'],
      ['credentials-ladder', '/providers'],
      [
        'simulator',
        '/simulator',
        async () => {
          await page.getByRole('combobox', { name: 'model', exact: true }).fill('demo');
          await page.getByRole('button', { name: 'Simulate' }).click();
          await expect(page.getByRole('list', { name: 'Candidates in try order' })).toBeVisible();
        },
      ],
      ['trace-detail', `/traces/${requestId}`],
      ['limits', '/limits'],
      ['eval-run-detail', `/evals/runs/${evalRunId}`],
    ];
    for (const [name, path, before] of shots) {
      await page.goto(`${state.baseURL}${path}`);
      await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
      await expect(page.locator('[aria-busy="true"]')).toHaveCount(0);
      if (before) await before();
      await page.waitForTimeout(400);
      // Clip to the page width: Chromium's full-page capture otherwise widens to any scrollable region's content.
      const height = await page.evaluate(() => document.documentElement.scrollHeight);
      await page.screenshot({
        path: `${dir}/${name}-${scheme}.png`,
        fullPage: true,
        clip: { x: 0, y: 0, width: 1440, height },
      });
    }
  }
});
