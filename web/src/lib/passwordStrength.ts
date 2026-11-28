/**
 * Lightweight password guidance (no dictionary download — keeps the bundle small).
 * The server enforces the real policy; this only guides the owner while typing.
 */
export interface PasswordCheck {
  id: string;
  label: string;
  ok: boolean;
  /** Required checks block submission; advisory ones only affect the rating. */
  required: boolean;
}

export type Strength = 'too-short' | 'weak' | 'fair' | 'strong';

export const MIN_PASSWORD_LENGTH = 12;

export function checkPassword(
  password: string,
  username: string,
): { checks: PasswordCheck[]; strength: Strength } {
  const lower = password.toLowerCase();
  const classes = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter((r) => r.test(password)).length;
  const repeated = /(.)\1{3,}/.test(password);
  const common = /^(password|keyladder|admin|letmein|qwerty|123456)/i.test(password);
  const checks: PasswordCheck[] = [
    {
      id: 'length',
      label: `At least ${MIN_PASSWORD_LENGTH} characters`,
      ok: password.length >= MIN_PASSWORD_LENGTH,
      required: true,
    },
    {
      id: 'username',
      label: 'Does not contain the username',
      ok: username.trim().length < 3 || !lower.includes(username.trim().toLowerCase()),
      required: true,
    },
    {
      id: 'variety',
      label: 'Mixes letters with numbers or symbols, or is a long passphrase',
      ok: classes >= 3 || password.length >= 20,
      required: false,
    },
    {
      id: 'patterns',
      label: 'No obvious patterns (repeats, “password”, “admin”)',
      ok: !repeated && !common,
      required: false,
    },
  ];
  let strength: Strength;
  if (password.length < MIN_PASSWORD_LENGTH) strength = 'too-short';
  else if (checks.some((c) => !c.ok))
    strength = checks.some((c) => c.required && !c.ok) || common ? 'weak' : 'fair';
  else strength = password.length >= 16 ? 'strong' : 'fair';
  return { checks, strength };
}
