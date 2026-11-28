import { useRef, useState } from 'react';
import type { SubmitEvent } from 'react';
import { Navigate, useNavigate, useSearchParams } from 'react-router';
import { isApiError } from '@/api/client';
import { useLogin, useSession } from '@/api/session';
import { AuthLayout } from '@/components/shell/AuthLayout';
import { BootScreen } from '@/components/shell/BootScreen';
import { Button } from '@/components/ui/Button';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { PasswordInput } from '@/components/ui/PasswordInput';
import { safeNext } from '@/lib/safeNext';
import styles from './auth.module.css';

interface Errors {
  username?: string;
  password?: string;
}

export default function LoginPage() {
  const [params] = useSearchParams();
  const next = safeNext(params.get('next'));
  const session = useSession();
  const loginMutation = useLogin();
  const navigate = useNavigate();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [errors, setErrors] = useState<Errors>({});
  // Kept outside the mutation, which is reset at once: its variables hold the password (I4).
  const [err, setErr] = useState<unknown>(null);
  const userRef = useRef<HTMLInputElement>(null);
  const passRef = useRef<HTMLInputElement>(null);

  if (session.data?.needs_setup) return <Navigate to="/setup" replace />;
  if (session.data?.authenticated && !loginMutation.isPending)
    return <Navigate to={next} replace />;
  if (session.isPending) return <BootScreen />;

  function onSubmit(e: SubmitEvent) {
    e.preventDefault();
    const found: Errors = {};
    if (!username.trim()) found.username = 'Enter your username.';
    if (!password) found.password = 'Enter your password.';
    setErrors(found);
    if (found.username) {
      userRef.current?.focus();
      return;
    }
    if (found.password) {
      passRef.current?.focus();
      return;
    }
    setErr(null);
    loginMutation.mutate(
      { username: username.trim(), password },
      {
        onSuccess: () => {
          loginMutation.reset();
          setPassword('');
          void navigate(next, { replace: true });
        },
        onError: (e) => {
          setErr(e);
          loginMutation.reset();
          setPassword('');
          passRef.current?.focus();
        },
      },
    );
  }

  const badCredentials =
    isApiError(err) && (err.status === 401 || err.code === 'invalid_credentials');
  const throttled =
    isApiError(err) &&
    (err.status === 429 || err.code === 'rate_limited' || err.code === 'login_throttled');

  return (
    <AuthLayout
      title="Sign in"
      intro="Owner access to this Keyladder gateway."
      footer={
        <>
          Forgot the password? Run <code>keyladder reset-owner</code> on the machine running the
          gateway.
        </>
      }
    >
      <form
        className={styles.form}
        onSubmit={onSubmit}
        noValidate
        aria-describedby={err ? 'login-error' : undefined}
      >
        {err ? (
          <div id="login-error">
            {badCredentials ? (
              <p className={styles.formError} role="alert">
                Username or password is incorrect.
              </p>
            ) : throttled ? (
              <ErrorState
                error={err}
                title="Too many sign-in attempts"
                remedy="Wait a minute before trying again."
                compact
              />
            ) : (
              <ErrorState error={err} title="Sign-in failed" compact />
            )}
          </div>
        ) : null}
        <FormField label="Username" error={errors.username} required>
          <Input
            ref={userRef}
            name="username"
            autoComplete="username"
            autoCapitalize="off"
            spellCheck={false}
            value={username}
            onChange={(e) => {
              setUsername(e.target.value);
            }}
            // eslint-disable-next-line jsx-a11y/no-autofocus -- single-purpose sign-in screen
            autoFocus
          />
        </FormField>
        <FormField label="Password" error={errors.password} required>
          <PasswordInput
            ref={passRef}
            name="password"
            purpose="current-password"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
            }}
          />
        </FormField>
        <Button
          type="submit"
          variant="primary"
          fullWidth
          pending={loginMutation.isPending}
          pendingLabel="Signing in…"
        >
          Sign in
        </Button>
      </form>
    </AuthLayout>
  );
}
