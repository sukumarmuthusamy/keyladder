# Keyladder dashboard (`web/`)

React 19 + TypeScript (strict) SPA, built by Vite into `../src/keyladder/static/app/` and served by the
Python gateway on the same origin at `/`. It talks only to `/admin/api/*` with the owner's HttpOnly
session cookie plus the session's request token in `X-CSRF-Token` on **every** request (security fix F14).
Every screen is wired to the real admin API; types are generated from the backend's OpenAPI schema.

## Commands

| Command                           | What it does                                                                                                                              |
| --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `npm ci`                          | Install exact versions from `package-lock.json` (`.npmrc`: `save-exact`, `legacy-peer-deps`, see below)                                   |
| `npm run dev`                     | Vite on http://127.0.0.1:5173, proxying `/admin`, `/v1`, `/health`, `/version` to `KEYLADDER_DEV_GATEWAY` (default http://127.0.0.1:8787) |
| `npm run build`                   | `tsc -b` then `vite build` → `../src/keyladder/static/app/` (git-ignored)                                                                 |
| `npm run lint`                    | ESLint (typescript-eslint strict-type-checked, react-hooks 7, jsx-a11y strict), zero warnings allowed                                     |
| `npm run typecheck`               | `tsc -b`                                                                                                                                  |
| `npm run test`                    | Vitest + Testing Library + axe-core (jsdom)                                                                                               |
| `npm run format` / `format:check` | Prettier                                                                                                                                  |
| `npm run test:e2e`                | Playwright against a real `keyladder serve --demo` it starts itself (run `npm run build` first; see “End-to-end tests”)                   |
| `npm run gen:api`                 | `openapi-typescript ../openapi.json` → `src/api/schema.gen.ts` (refresh the schema with `uv run python scripts/export_openapi.py`)        |

Dev-only component gallery: `npm run dev` → http://127.0.0.1:5173/__gallery (not registered in production builds;
`import.meta.env.DEV` is statically false there, so the chunk is not even emitted).

## Styling decision: CSS Modules + design tokens (not Tailwind)

- **Tokens are the contract.** `src/styles/tokens.css` holds every color/space/type value as CSS variables for
  both themes. Components reference tokens only, so the AA checks in `tokens.contrast.test.ts` cover the whole UI.
- **Readable component APIs.** Props such as `variant="destructive"` map to one class in a co-located
  `*.module.css`; no utility-class strings leak into consumers or need a safelist.
- **CSP-clean and dependency-light.** Plain CSS files emitted by Vite, no runtime CSS-in-JS, no extra build plugin.
  Dynamic geometry (meter widths, waterfall bars) uses React's `style` prop, which is applied through CSSOM and
  allowed under `style-src 'self'`.
- **Container queries** (DataTable card layout) and `@media (prefers-*)` need nothing beyond the platform.

## Themes

- Default follows `prefers-color-scheme`. The theme menu (top bar) sets `light` / `dark` / `system`.
- Browser storage is allow-listed and enforced by ESLint (`no-restricted-globals` / `no-restricted-properties`):
  `localStorage["keyladder.theme"]` (`src/theme/storage.ts`) and `sessionStorage["keyladder.csrf"]`
  (`src/api/csrfStore.ts`, see below). Nothing else, and never IndexedDB.
- `public/theme-init.js` (an external file, not inline) applies the saved theme before first paint.

## Request token (F14): why sessionStorage

The gateway returns the session's request token only once, in the login/setup response, and requires it in
`X-CSRF-Token` on every `/admin/api` request; `GET /session` never returns it. The dashboard keeps it in module
memory and in **sessionStorage** so a reload in the same tab keeps working.

- It is **not a bearer credential**: it is useless without the HttpOnly session cookie, and the cookie is useless
  without it. That pairing is exactly what stops another localhost origin that obtained the cookie (F14).
- sessionStorage is **tab-scoped** and cleared when the tab closes; a new tab signs in again. localStorage would
  share it across tabs and keep it after the browser closes, for no security benefit.
- A missing or rejected token (`token_required`, 401, or 403 `csrf_failed`) clears it and routes to `/login?next=…`.
- Provider secrets and virtual keys are **never** stored anywhere in the browser: secrets are entry-only fields,
  new virtual keys are shown once (`OneTimeSecretReveal`) and dropped from React state on “Done”. The Playwright
  journey asserts that localStorage, sessionStorage and IndexedDB never contain a created key.

## Security / CSP notes

- No inline scripts, no external fonts or CDNs (system font stacks), `assetsInlineLimit: 0` (no `data:` URIs).
- The gateway sends `style-src 'self'` plus a per-response nonce (`<meta name="csp-nonce">`, handed to Radix's
  style injector by `src/lib/cspNonce.ts`). The dashboard does not need the nonce at all: modals use the native
  `<dialog>` element (`ModalShell`; scroll lock is a stylesheet rule, `html:has(dialog[open])`), menus are
  non-modal, selects are native. Dynamic sizes use React's `style` prop (CSSOM, allowed).
- The Playwright suite replaces the gateway's CSP with an even stricter one (no nonce at all:
  `style-src 'self'`, `script-src 'self'`) on every document and fails any test that logs a CSP violation.
- Setup token in `/setup?token=…` is read once and removed from the address bar/history entry.
- Post-login `next` redirects are validated (`src/lib/safeNext.ts`): same-origin paths only.

## End-to-end tests

`e2e/journey.spec.ts` drives the real gateway: `global-setup.ts` starts `uv run keyladder serve --demo` on a free
loopback port with a throwaway `KEYLADDER_DATA_DIR`, reads the setup token from its log, and `global-teardown.ts`
stops it. The journey: setup → sign out/in → add a fake credential → reorder the ladder (buttons + keyboard) →
create project + key (one-time reveal; asserts nothing is stored) → a real `/v1/chat/completions` with curl →
the trace and its decision → revoke → the same request gets 401; then every main page with axe (color contrast
included, in a real browser), the simulator, the playground and health.

```bash
cd web && npm ci && npm run build && npx playwright install chromium   # browser install once per machine
npm run test:e2e
KEYLADDER_SCREENS_DIR=/tmp/keyladder-screens npm run test:e2e          # also write light/dark screenshots
```

Requirements: `uv` and the Python project synced at the repo root (`uv sync --locked`), and `curl`.

## Accessibility

- Every component test runs axe-core (`src/test/axe.ts`; `color-contrast` is disabled in jsdom because it cannot
  compute styles — contrast is checked numerically instead, below).
- One focus ring everywhere (2px `--focus`, ≥ 3:1 on every surface). Skip link, labelled landmarks, `aria-sort`,
  live regions for reorder/copy, focus returned to the opener when dialogs close, focus moved to `<main>` on
  navigation. Status is never color-only: each state has its own icon shape and text (and dashed outlines for
  unknown/disabled; hatching for reserves/uncertain usage).

### WCAG AA contrast (computed from tokens.css; enforced by `src/styles/tokens.contrast.test.ts`)

Text pairs need ≥ 4.5:1, UI/graphics ≥ 3:1. Lowest text ratio: **5.10**; lowest UI ratio: **3.18** (reserve hatch on
the meter track, light). The `prefers-color-scheme` block is asserted identical to `[data-theme=dark]`.
Regenerate with `REPORT_CONTRAST=1 npx vitest run src/styles --silent=false`.

| Foreground on background         | Min | Light | Dark  |
| -------------------------------- | --- | ----- | ----- |
| `text` on `bg`                   | 4.5 | 16.54 | 16.24 |
| `text` on `surface`              | 4.5 | 17.91 | 15.32 |
| `text` on `surface-2`            | 4.5 | 15.68 | 14.26 |
| `text-2` on `bg`                 | 4.5 | 8.32  | 9.67  |
| `text-2` on `surface`            | 4.5 | 9.00  | 9.12  |
| `text-2` on `surface-2`          | 4.5 | 7.88  | 8.49  |
| `text-3` on `bg`                 | 4.5 | 5.38  | 6.40  |
| `text-3` on `surface`            | 4.5 | 5.82  | 6.04  |
| `text-3` on `surface-2`          | 4.5 | 5.10  | 5.62  |
| `text` on `surface-3`            | 4.5 | 14.30 | 12.65 |
| `text-2` on `surface-3`          | 4.5 | 7.19  | 7.53  |
| `accent` on `bg`                 | 4.5 | 6.87  | 8.13  |
| `accent` on `surface`            | 4.5 | 7.44  | 7.67  |
| `accent` on `accent-soft`        | 4.5 | 6.41  | 6.56  |
| `accent-text` on `accent`        | 4.5 | 7.44  | 8.13  |
| `on-ink` on `ink`                | 4.5 | 17.91 | 16.24 |
| `on-ink` on `ink-hover`          | 4.5 | 13.16 | 19.17 |
| `text` on `code-bg`              | 4.5 | 16.10 | 14.57 |
| `text-2` on `code-bg`            | 4.5 | 8.09  | 8.68  |
| `neutral-fg` on `neutral-bg`     | 4.5 | 7.02  | 7.73  |
| `neutral-fg` on `surface`        | 4.5 | 8.31  | 9.12  |
| `neutral-fg` on `bg`             | 4.5 | 7.68  | 9.67  |
| `neutral-solid` on `surface`     | 3   | 4.06  | 4.78  |
| `info-fg` on `info-bg`           | 4.5 | 6.34  | 7.63  |
| `info-fg` on `surface`           | 4.5 | 7.32  | 8.79  |
| `info-fg` on `bg`                | 4.5 | 6.76  | 9.32  |
| `info-solid` on `surface`        | 3   | 5.47  | 6.39  |
| `success-fg` on `success-bg`     | 4.5 | 6.62  | 8.64  |
| `success-fg` on `surface`        | 4.5 | 7.60  | 9.89  |
| `success-fg` on `bg`             | 4.5 | 7.02  | 10.48 |
| `success-solid` on `surface`     | 3   | 4.38  | 6.77  |
| `warning-fg` on `warning-bg`     | 4.5 | 6.56  | 8.93  |
| `warning-fg` on `surface`        | 4.5 | 7.39  | 10.13 |
| `warning-fg` on `bg`             | 4.5 | 6.83  | 10.74 |
| `warning-solid` on `surface`     | 3   | 3.99  | 7.13  |
| `danger-fg` on `danger-bg`       | 4.5 | 5.84  | 7.51  |
| `danger-fg` on `surface`         | 4.5 | 6.75  | 8.19  |
| `danger-fg` on `bg`              | 4.5 | 6.23  | 8.68  |
| `danger-solid` on `surface`      | 3   | 4.95  | 5.31  |
| `violet-fg` on `violet-bg`       | 4.5 | 6.48  | 7.99  |
| `violet-fg` on `surface`         | 4.5 | 7.58  | 8.83  |
| `violet-fg` on `bg`              | 4.5 | 7.00  | 9.36  |
| `violet-solid` on `surface`      | 3   | 5.60  | 5.95  |
| `border-input` on `surface`      | 3   | 3.58  | 3.61  |
| `border-input` on `bg`           | 3   | 3.31  | 3.82  |
| `focus` on `bg`                  | 3   | 6.87  | 8.13  |
| `focus` on `surface`             | 3   | 7.44  | 7.67  |
| `focus` on `surface-2`           | 3   | 6.51  | 7.14  |
| `meter-used` on `meter-track`    | 3   | 8.28  | 8.59  |
| `meter-used` on `surface`        | 3   | 10.37 | 11.15 |
| `meter-reserve` on `meter-track` | 3   | 3.18  | 5.50  |
| `meter-reserve` on `surface`     | 3   | 3.99  | 7.13  |

## Dependency notes

- Exact versions pinned; chosen releases were at least ~2 weeks old at install time (supply-chain hygiene).
- **TypeScript 5.9.3**, not 6/7: `openapi-typescript@7` peers on TS 5 and `typescript-eslint@8` supports < 6.1.
- **ESLint 9.39.5** (marked deprecated upstream): `eslint-plugin-jsx-a11y@6.10.2` does not declare ESLint 10 support.
  Move to ESLint 10 when jsx-a11y does.
- `legacy-peer-deps=true`: npm 10.9's arborist crashes (`Cannot read properties of null (reading 'edgesOut')`) resolving
  vitest's optional peer set. All peers are listed explicitly in `package.json`, so nothing is missing.
- No `vitest-axe` (unmaintained, 2022): a 20-line helper around `axe-core` instead.
- `@playwright/test@1.63.0` matches the preinstalled Chromium build (no `playwright install`).
- Native `<select>` instead of Radix Select: fully accessible, OS picker on mobile, and Radix Select writes an
  inline `<style>` (CSP).
