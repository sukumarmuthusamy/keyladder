import { defineConfig, devices } from '@playwright/test';

/**
 * E2E against the REAL gateway: global-setup starts `uv run keyladder serve --demo` on a free loopback
 * port with a throwaway KEYLADDER_DATA_DIR (the dashboard must be built first: `npm run build`), reads
 * the first-run setup token from its log, and global-teardown stops it.
 *
 *   npm run build && npm run test:e2e
 *
 * Set KEYLADDER_SCREENS_DIR to also write light/dark screenshots of the main screens.
 */
export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI ? [['github'], ['list']] : 'list',
  globalSetup: './e2e/global-setup.ts',
  globalTeardown: './e2e/global-teardown.ts',
  use: {
    trace: 'retain-on-failure',
    // CSP stays enforced in tests (never bypassCSP); e2e/fixtures.ts additionally tightens style-src.
    bypassCSP: false,
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } },
    },
  ],
});
