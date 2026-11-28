/**
 * The ONLY browser-storage access in the app. Stores the theme preference and nothing else.
 * Secrets, tokens, CSRF values and session data must never be written to any browser storage.
 */
export type ThemePreference = 'system' | 'light' | 'dark';

const KEY = 'keyladder.theme';

export function readThemePreference(): ThemePreference {
  try {
    // eslint-disable-next-line no-restricted-properties -- sanctioned theme-only storage
    const v = window.localStorage.getItem(KEY);
    return v === 'light' || v === 'dark' ? v : 'system';
  } catch {
    return 'system';
  }
}

export function writeThemePreference(pref: ThemePreference): void {
  try {
    // eslint-disable-next-line no-restricted-properties -- sanctioned theme-only storage
    if (pref === 'system') window.localStorage.removeItem(KEY);
    // eslint-disable-next-line no-restricted-properties -- sanctioned theme-only storage
    else window.localStorage.setItem(KEY, pref);
  } catch {
    /* storage blocked: preference lasts for this page only */
  }
}
