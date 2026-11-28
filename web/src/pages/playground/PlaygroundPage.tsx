import { Send, TerminalSquare } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import { runPlayground } from '@/api/endpoints';
import { qk, useApiMutation, useProjects, useRoutes } from '@/api/queries';
import type { PlaygroundIn, PlaygroundOut } from '@/api/types';
import { ClientSnippets } from '@/components/shell/ClientSnippets';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { KeyValue } from '@/components/ui/KeyValue';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { Textarea } from '@/components/ui/Textarea';
import { ROUTE_PRESETS } from '@/lib/gateway';
import styles from '../pages.module.css';

interface ChatResponse {
  choices?: {
    message?: { content?: string | null; tool_calls?: unknown[] };
    finish_reason?: string;
  }[];
  usage?: { prompt_tokens?: number; completion_tokens?: number };
  model?: string;
}

/**
 * Sends a real chat completion through the gateway pipeline as a project (POST /admin/api/playground).
 * No virtual key ever reaches the browser. It may call a real provider and counts against limits.
 */
export default function PlaygroundPage() {
  const projects = useProjects();
  const routes = useRoutes();
  const [projectId, setProjectId] = useState('');
  const [model, setModel] = useState('auto');
  const [system, setSystem] = useState('');
  const [prompt, setPrompt] = useState('Say hello in one short sentence.');
  const [maxTokens, setMaxTokens] = useState('256');
  const [freeOnly, setFreeOnly] = useState(true);
  const project = projectId || projects.data?.items.find((p) => p.enabled)?.id || '';
  const names = useMemo(
    () => [
      ...new Set([
        ...ROUTE_PRESETS.map((p) => p.name),
        ...(routes.data?.items ?? []).map((r) => r.name),
      ]),
    ],
    [routes.data],
  );
  const m = useApiMutation((b: PlaygroundIn) => runPlayground(b), {
    invalidate: [qk.tracesAll, qk.limitStatus, qk.usageAll],
    errorToast: false,
  });
  const result: PlaygroundOut | undefined = m.data;
  const response = result?.response as ChatResponse | undefined;
  const choice = response?.choices?.[0];

  return (
    <>
      <PageHeader
        title="Playground"
        description="Send a real request through the gateway as a project, then inspect exactly what it did."
        badge={
          <Badge tone="warning" icon={<Send />}>
            Real request: may reach a provider and counts against limits
          </Badge>
        }
      />
      <div className={styles.stack}>
        <div className={styles.main2}>
          <Panel title="Request">
            <form
              className={styles.form}
              noValidate
              onSubmit={(e) => {
                e.preventDefault();
                const messages: Record<string, unknown>[] = [];
                if (system.trim()) messages.push({ role: 'system', content: system });
                messages.push({ role: 'user', content: prompt });
                m.mutate({
                  project_id: project,
                  model: model.trim(),
                  messages,
                  max_tokens: maxTokens ? Number(maxTokens) : null,
                  overrides: freeOnly ? { free_only: true } : null,
                });
              }}
            >
              <div className={styles.formRow}>
                <FormField
                  label="Project"
                  required
                  help="Runs with this project’s routes, limits and permissions (never its reserve)."
                >
                  <Select
                    value={project}
                    onChange={(e) => setProjectId(e.target.value)}
                    options={(projects.data?.items ?? []).map((p) => ({
                      value: p.id,
                      label: p.enabled ? p.name : `${p.name} (disabled)`,
                    }))}
                    placeholder={projects.data?.items.length ? undefined : 'No projects yet'}
                  />
                </FormField>
                <FormField label="model" required help="A route, a preset or provider/model_id.">
                  <Input
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    list="kl-pg-models"
                    mono
                  />
                </FormField>
                <datalist id="kl-pg-models">
                  {names.map((n) => (
                    <option key={n} value={n} />
                  ))}
                </datalist>
              </div>
              <FormField label="System message" help="Optional.">
                <Textarea rows={2} value={system} onChange={(e) => setSystem(e.target.value)} />
              </FormField>
              <FormField label="User message" required>
                <Textarea rows={4} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
              </FormField>
              <div className={styles.formRow}>
                <FormField label="Max output tokens">
                  <Input
                    type="number"
                    min={1}
                    value={maxTokens}
                    onChange={(e) => setMaxTokens(e.target.value)}
                  />
                </FormField>
              </div>
              <Checkbox
                label="Free deployments only"
                description="Narrows routing for this request so it cannot reach a paid deployment."
                checked={freeOnly}
                onChange={(e) => setFreeOnly(e.target.checked)}
              />
              <div className={styles.formActions}>
                <Button
                  type="submit"
                  variant="primary"
                  iconStart={<Send size={15} />}
                  pending={m.isPending}
                  pendingLabel="Waiting for the gateway…"
                  disabled={!project || !prompt.trim()}
                >
                  Send request
                </Button>
              </div>
            </form>
          </Panel>

          <Panel
            title="Response"
            description={
              result ? undefined : 'The answer, who served it and a link to the full trace.'
            }
          >
            {m.error ? (
              <ErrorState
                error={m.error}
                title="The gateway refused or could not complete the request"
              />
            ) : null}
            {result ? (
              <div className={styles.stack} role="status">
                {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
                <pre className={styles.pre} tabIndex={0} aria-label="Assistant message">
                  {choice?.message?.content ??
                    (choice?.message?.tool_calls
                      ? JSON.stringify(choice.message.tool_calls, null, 2)
                      : '(no content)')}
                </pre>
                <KeyValue
                  items={[
                    {
                      label: 'Served by',
                      value: `${result.served_by.provider ?? '?'}/${result.served_by.model ?? '?'} via ${result.served_by.credential ?? '?'}`,
                    },
                    { label: 'Route', value: result.served_by.route ?? '—', mono: true },
                    { label: 'Attempts', value: result.served_by.attempts },
                    { label: 'Finish reason', value: choice?.finish_reason ?? '—' },
                    {
                      label: 'Tokens in / out',
                      value: `${response?.usage?.prompt_tokens ?? '—'} / ${response?.usage?.completion_tokens ?? '—'}`,
                    },
                    {
                      label: 'Trace',
                      value: <Link to={`/traces/${result.trace_id}`}>{result.trace_id}</Link>,
                    },
                  ]}
                />
              </div>
            ) : !m.error ? (
              <p className={styles.muted}>Nothing sent yet.</p>
            ) : null}
          </Panel>
        </div>

        <Panel
          title="From your own code"
          description="The same request from an app, with a virtual key in KEYLADDER_API_KEY."
          actions={
            <Badge tone="neutral" icon={<TerminalSquare />}>
              snippets never contain a key
            </Badge>
          }
        >
          <ClientSnippets model={model || 'auto'} label="Request snippets" />
        </Panel>
      </div>
    </>
  );
}
