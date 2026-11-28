import { Check, Minus } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { SubmitEvent } from 'react';
import { Navigate, useNavigate } from 'react-router';
import { isApiError } from '@/api/client';
import { useSession, useSetupOwner } from '@/api/session';
import { AuthLayout } from '@/components/shell/AuthLayout';
import { BootScreen } from '@/components/shell/BootScreen';
import { Button } from '@/components/ui/Button';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { PasswordInput } from '@/components/ui/PasswordInput';
import { cx } from '@/lib/cx';
import { checkPassword } from '@/lib/passwordStrength';
import type { Strength } from '@/lib/passwordStrength';
import styles from './auth.module.css';

type Field = 'token' | 'username' | 'password' | 'confirm';
type Errors = Partial<Record<Field, string>>;

const USERNAME_RE = /^[A-Za-z0-9._-]{3,64}$/;
const STRENGTH_TEXT: Record<Strength, string> = {
  'too-short': 'Too short',
  weak: 'Weak',
  fair: 'Fair',
  strong: 'Strong',
};
const FIELD_LABEL: Record<Field, string> = {
  token: 'Setup token',
  username: 'Username',
  password: 'Password',
  confirm: 'Confirm password',
};

/** Reads ?token= once, then removes it from the address bar and history entry. */
function useSetupTokenFromUrl(): string {
  const [token] = useState(() => new URLSearchParams(window.location.search).get('token') ?? '');
  useEffect(() => {
    const url = new URL(window.location.href);
    if (url.searchParams.has('token')) {
      url.searchParams.delete('token');
      window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
    }
  }, []);
  return token;
}

export default function SetupPage() {
  const initialToken = useSetupTokenFromUrl();
  const session = useSession();
  const setup = useSetupOwner();
  const navigate = useNavigate();
  const [values, setValues] = useState<Record<Field, string>>({
    token: initialToken,
    username: '',
    password: '',
    confirm: '',
  });
  const [errors, setErrors] = useState<Errors>({});
  const [setupError, setSetupError] = useState<unknown>(null);
  const [submitted, setSubmitted] = useState(false);
  const tokenRef = useRef<HTMLInputElement>(null);
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  function focusField(k: Field) {
    const ref = {
      token: tokenRef,
      username: usernameRef,
      password: passwordRef,
      confirm: confirmRef,
    }[k];
    ref.current?.focus();
  }
  const summaryRef = useRef<HTMLDivElement>(null);
  // The summary only exists after the render that follows submit, so focus it in an effect.
  const [summaryFocusRequest, setSummaryFocusRequest] = useState(0);
  useEffect(() => {
    if (summaryFocusRequest > 0) summaryRef.current?.focus();
  }, [summaryFocusRequest]);

  const { checks, strength } = checkPassword(values.password, values.username);

  if (session.isPending) return <BootScreen />;
  if (session.data && !session.data.needs_setup && !setup.isSuccess) {
    return <Navigate to={session.data.authenticated ? '/' : '/login'} replace />;
  }

  function validate(v: Record<Field, string>): Errors {
    const e: Errors = {};
    if (!v.token.trim()) e.token = 'Paste the setup token printed in the gateway console.';
    if (!v.username.trim()) e.username = 'Choose a username.';
    else if (!USERNAME_RE.test(v.username.trim()))
      e.username = 'Use 3–64 letters, digits, dots, dashes or underscores.';
    const req = checkPassword(v.password, v.username).checks.filter((c) => c.required && !c.ok);
    if (!v.password) e.password = 'Choose a password.';
    else if (req.length) e.password = `${req.map((c) => c.label).join('; ')}.`;
    if (!v.confirm) e.confirm = 'Type the password again.';
    else if (v.confirm !== v.password) e.confirm = 'Passwords do not match.';
    return e;
  }

  function update(field: Field, value: string) {
    const next = { ...values, [field]: value };
    setValues(next);
    // After the first submit, re-validate live so errors clear as they are fixed.
    if (submitted) setErrors(validate(next));
  }

  function onSubmit(e: SubmitEvent) {
    e.preventDefault();
    setSubmitted(true);
    const found = validate(values);
    setErrors(found);
    const keys = Object.keys(found) as Field[];
    if (keys.length > 0) {
      // Multiple problems → focus the summary; one → focus that field.
      const [only] = keys;
      if (keys.length === 1 && only) focusField(only);
      else setSummaryFocusRequest((n) => n + 1);
      return;
    }
    setSetupError(null);
    setup.mutate(
      { token: values.token.trim(), username: values.username.trim(), password: values.password },
      {
        onError: (e) => {
          // Keep the error, drop the mutation: its variables hold the setup token and password (I4).
          setSetupError(e);
          setup.reset();
        },
        onSuccess: () => {
          setValues({ token: '', username: '', password: '', confirm: '' });
          // Setup signs the owner in (the response carries the request token): go to onboarding.
          void navigate('/', { replace: true });
        },
      },
    );
  }

  const errorKeys = (Object.keys(errors) as Field[]).filter((k) => errors[k]);
  const tokenRejected = isApiError(setupError) && /token/i.test(setupError.code);

  return (
    <AuthLayout
      title="Set up Keyladder"
      intro={
        <>
          Create the owner account for this gateway. You need the one-time setup token that{' '}
          <code>keyladder serve</code> printed to its console on first start.
        </>
      }
    >
      <form className={styles.form} onSubmit={onSubmit} noValidate>
        {errorKeys.length > 1 ? (
          <div
            className={styles.summary}
            ref={summaryRef}
            tabIndex={-1}
            role="alert"
            aria-labelledby="setup-summary-title"
          >
            <p id="setup-summary-title">
              <strong>{errorKeys.length} fields need attention</strong>
            </p>
            <ul>
              {errorKeys.map((k) => (
                <li key={k}>
                  <a
                    href={`#setup-${k}`}
                    onClick={(ev) => {
                      ev.preventDefault();
                      focusField(k);
                    }}
                  >
                    {FIELD_LABEL[k]}: {errors[k]}
                  </a>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {setupError ? (
          <ErrorState
            error={setupError}
            title={tokenRejected ? 'The setup token was not accepted' : 'Setup failed'}
            remedy={
              tokenRejected
                ? 'Copy the token again from the gateway console. Tokens are single-use; restart the gateway to print a new one.'
                : undefined
            }
            compact
          />
        ) : null}

        <FormField
          id="setup-token"
          label={FIELD_LABEL.token}
          required
          error={errors.token}
          help={
            initialToken
              ? 'Filled in from the setup link and removed from the address bar.'
              : 'Shown in the gateway console on first run.'
          }
        >
          <PasswordInput
            ref={tokenRef}
            purpose="secret"
            value={values.token}
            onChange={(e) => {
              update('token', e.target.value);
            }}
          />
        </FormField>

        <FormField
          id="setup-username"
          label={FIELD_LABEL.username}
          required
          error={errors.username}
          help="3–64 characters: letters, digits, . _ -"
        >
          <Input
            ref={usernameRef}
            name="username"
            autoComplete="username"
            autoCapitalize="off"
            spellCheck={false}
            value={values.username}
            onChange={(e) => {
              update('username', e.target.value);
            }}
          />
        </FormField>

        <FormField
          id="setup-password"
          label={FIELD_LABEL.password}
          required
          error={errors.password}
        >
          <PasswordInput
            ref={passwordRef}
            name="new-password"
            purpose="new-password"
            value={values.password}
            onChange={(e) => {
              update('password', e.target.value);
            }}
            aria-describedby="setup-strength"
          />
        </FormField>
        <div id="setup-strength" className={styles.strength}>
          <div
            className={cx(styles.strengthBar, styles[strength === 'too-short' ? 'weak' : strength])}
            aria-hidden="true"
          >
            <span />
            <span />
            <span />
          </div>
          <p className={styles.strengthLabel} aria-live="polite">
            Strength: {values.password ? STRENGTH_TEXT[strength] : 'not set'}
          </p>
          <ul className={styles.checks}>
            {checks.map((c) => (
              <li key={c.id} className={c.ok && values.password ? styles.ok : styles.notOk}>
                {c.ok && values.password ? (
                  <Check size={12} aria-hidden="true" />
                ) : (
                  <Minus size={12} aria-hidden="true" />
                )}
                <span>
                  {c.label}
                  {c.required ? '' : ' (recommended)'}
                  <span className="sr-only">
                    {c.ok && values.password ? ' — met' : ' — not met'}
                  </span>
                </span>
              </li>
            ))}
          </ul>
        </div>

        <FormField id="setup-confirm" label={FIELD_LABEL.confirm} required error={errors.confirm}>
          <PasswordInput
            ref={confirmRef}
            name="confirm-password"
            purpose="new-password"
            value={values.confirm}
            onChange={(e) => {
              update('confirm', e.target.value);
            }}
          />
        </FormField>

        <p className={styles.notice}>
          There is one owner per gateway. If you lose this password,{' '}
          <code>keyladder reset-owner</code> on the gateway host resets it.
        </p>

        <Button
          type="submit"
          variant="primary"
          fullWidth
          pending={setup.isPending}
          pendingLabel="Creating owner…"
        >
          Create owner account
        </Button>
      </form>
    </AuthLayout>
  );
}
