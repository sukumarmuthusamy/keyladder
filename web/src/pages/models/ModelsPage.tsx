import { Boxes } from 'lucide-react';
import { useState } from 'react';
import { useModels, useProviders } from '@/api/queries';
import { patchModel } from '@/api/endpoints';
import { qk, useApiMutation } from '@/api/queries';
import type { Model } from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { Switch } from '@/components/ui/Switch';
import { Tabs } from '@/components/ui/Tabs';
import { formatPricePerMtok } from '@/lib/domain';
import styles from '../pages.module.css';
import { CapabilityChip } from './capabilities';
import { effectiveOf } from './effective';
import { CredentialModelOrder } from './CredentialModelOrder';
import { ModelDrawer } from './ModelDrawer';

const KEY_CAPS = ['tools', 'json_schema', 'vision', 'streaming'];

export default function ModelsPage() {
  const providers = useProviders();
  const [draft, setDraft] = useState({
    q: '',
    provider: '',
    enabled: '',
    free_tier: '',
    origin: '',
  });
  const [filters, setFilters] = useState(draft);
  const query = Object.fromEntries(Object.entries(filters).filter(([, v]) => v !== ''));
  const models = useModels(query);
  const [open, setOpen] = useState<Model | null>(null);
  const toggle = useApiMutation((m: Model) => patchModel(m.id, { enabled: !m.enabled }), {
    invalidate: [qk.modelsAll],
    success: (m) => `${m.model_id} ${m.enabled ? 'enabled' : 'disabled'}`,
  });

  const catalog = (
    <div className={styles.stack}>
      <Panel>
        <form
          className={styles.toolbar}
          aria-label="Filter models"
          onSubmit={(e) => {
            e.preventDefault();
            setFilters(draft);
          }}
        >
          <FormField label="Search">
            <Input
              value={draft.q}
              onChange={(e) => setDraft({ ...draft, q: e.target.value })}
              type="search"
              placeholder="model id or name"
            />
          </FormField>
          <FormField label="Provider">
            <Select
              value={draft.provider}
              onChange={(e) => setDraft({ ...draft, provider: e.target.value })}
              placeholder="Any"
              options={(providers.data?.items ?? []).map((p) => ({
                value: p.slug,
                label: p.display_name,
              }))}
            />
          </FormField>
          <FormField label="Enabled">
            <Select
              value={draft.enabled}
              onChange={(e) => setDraft({ ...draft, enabled: e.target.value })}
              placeholder="Any"
              options={[
                { value: 'true', label: 'Enabled' },
                { value: 'false', label: 'Disabled' },
              ]}
            />
          </FormField>
          <FormField label="Tier">
            <Select
              value={draft.free_tier}
              onChange={(e) => setDraft({ ...draft, free_tier: e.target.value })}
              placeholder="Any"
              options={[
                { value: 'true', label: 'Free tier' },
                { value: 'false', label: 'Paid' },
              ]}
            />
          </FormField>
          <FormField label="Origin">
            <Select
              value={draft.origin}
              onChange={(e) => setDraft({ ...draft, origin: e.target.value })}
              placeholder="Any"
              options={[
                { value: 'catalog', label: 'Catalog' },
                { value: 'discovered', label: 'Discovered' },
                { value: 'owner', label: 'Added by owner' },
              ]}
            />
          </FormField>
          <div className={styles.toolbarEnd}>
            <Button type="submit" variant="primary">
              Apply
            </Button>
          </div>
        </form>
      </Panel>
      <Panel padding="flush">
        <DataTable<Model>
          caption={`Models (${models.data?.total ?? 0})`}
          status={models.isPending ? 'loading' : models.isError ? 'error' : 'ready'}
          error={models.error}
          onRetry={() => void models.refetch()}
          rows={models.data?.items}
          getRowId={(m) => m.id}
          defaultSort={{ columnId: 'model', direction: 'asc' }}
          empty={
            <EmptyState
              compact
              level={2}
              icon={<Boxes />}
              title="No models match"
              action={<p>Clear the filters, or discover models from a credential.</p>}
            />
          }
          columns={[
            {
              id: 'model',
              header: 'Model',
              rowHeader: true,
              sortValue: (m) => `${m.provider_slug}/${m.model_id}`,
              cell: (m) => {
                const e = effectiveOf(m);
                return (
                  <button type="button" className={styles.linkButton} onClick={() => setOpen(m)}>
                    <span className={styles.nameCell}>
                      <span>{e.display_name ?? m.model_id}</span>
                      <span className={styles.mono}>
                        {m.provider_slug}/{m.model_id}
                      </span>
                    </span>
                  </button>
                );
              },
            },
            {
              id: 'caps',
              header: 'Capabilities',
              cell: (m) => {
                const caps = effectiveOf(m).capabilities ?? {};
                return (
                  <span className={styles.chips}>
                    {KEY_CAPS.map((c) => (
                      <CapabilityChip key={c} name={c} state={caps[c]?.state} />
                    ))}
                  </span>
                );
              },
            },
            {
              id: 'ctx',
              header: 'Context',
              align: 'end',
              hideWhenCollapsed: true,
              sortValue: (m) => effectiveOf(m).context_window ?? null,
              cell: (m) => effectiveOf(m).context_window?.toLocaleString() ?? '—',
            },
            {
              id: 'tier',
              header: 'Tier',
              cell: (m) => {
                const e = effectiveOf(m);
                return e.free_tier === true ? (
                  <Badge tone="success">free</Badge>
                ) : e.free_tier === false ? (
                  <Badge tone="warning">paid</Badge>
                ) : (
                  <Badge dashed>unknown</Badge>
                );
              },
            },
            {
              id: 'price',
              header: 'Price in / out',
              hideWhenCollapsed: true,
              cell: (m) => {
                const p = effectiveOf(m).pricing;
                return p ? (
                  <span className={styles.nameCell}>
                    <span>
                      {formatPricePerMtok(p.input_micro_usd_per_mtok)} ·{' '}
                      {formatPricePerMtok(p.output_micro_usd_per_mtok)}
                    </span>
                    <span>
                      {p.source}
                      {p.checked_at ? `, ${p.checked_at}` : ''}
                    </span>
                  </span>
                ) : (
                  <span className={styles.muted}>unknown</span>
                );
              },
            },
            {
              id: 'origin',
              header: 'Origin',
              hideWhenCollapsed: true,
              cell: (m) => (
                <Badge tone={m.origin === 'discovered' ? 'info' : 'neutral'}>{m.origin}</Badge>
              ),
            },
            {
              id: 'enabled',
              header: 'Enabled',
              cell: (m) => (
                <Switch
                  checked={m.enabled}
                  onCheckedChange={() => toggle.mutate(m)}
                  label={<span className="sr-only">{m.model_id} enabled</span>}
                />
              ),
            },
          ]}
        />
      </Panel>
    </div>
  );

  return (
    <>
      <PageHeader
        title="Models"
        description="Every model with its capability evidence, limits and dated pricing. Routing only trusts verified or documented capabilities by default."
      />
      <Tabs
        label="Models views"
        items={[
          { value: 'catalog', label: 'Catalog', content: catalog },
          {
            value: 'order',
            label: 'Per-credential model order',
            content: <CredentialModelOrder />,
          },
        ]}
      />
      <ModelDrawer model={open} onClose={() => setOpen(null)} />
    </>
  );
}
