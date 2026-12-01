import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { patchModel } from '@/api/endpoints';
import { qk } from '@/api/queries';
import type { Model, ModelOverrides } from '@/api/types';
import type { CapabilityValue } from '@/api/untyped';
import { Button } from '@/components/ui/Button';
import { DataTable } from '@/components/ui/DataTable';
import { Drawer } from '@/components/ui/Drawer';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { KeyValue } from '@/components/ui/KeyValue';
import { Select } from '@/components/ui/Select';
import { StatusPill } from '@/components/ui/StatusPill';
import { Tabs } from '@/components/ui/Tabs';
import { useToast } from '@/components/ui/Toast';
import { formatPricePerMtok } from '@/lib/domain';
import styles from '../pages.module.css';
import { CapabilityCheck } from './CapabilityCheck';
import { ALL_CAPS, effectiveOf, overridesOf } from './effective';

const STATES: CapabilityValue['state'][] = [
  'verified',
  'documented',
  'inferred',
  'unknown',
  'unsupported',
];

export function ModelDrawer({ model, onClose }: { model: Model | null; onClose: () => void }) {
  return (
    <Drawer
      open={model !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={model ? (effectiveOf(model).display_name ?? model.model_id) : 'Model'}
      description={
        model
          ? `${model.provider_slug}/${model.model_id} · ${model.origin}${model.catalog_version ? ` · catalog ${model.catalog_version}` : ''}`
          : undefined
      }
      width="lg"
    >
      {model ? (
        <Tabs
          label="Model detail"
          items={[
            { value: 'details', label: 'Details', content: <Details model={model} /> },
            {
              value: 'overrides',
              label: 'Overrides',
              content: <OverridesForm model={model} onDone={onClose} />,
            },
            {
              value: 'check',
              label: 'Check capabilities',
              content: <CapabilityCheck model={model} />,
            },
          ]}
        />
      ) : null}
    </Drawer>
  );
}

function Details({ model }: { model: Model }) {
  const e = effectiveOf(model);
  const caps = Object.entries(e.capabilities ?? {}).filter((x): x is [string, CapabilityValue] =>
    Boolean(x[1]),
  );
  return (
    <div className={styles.stack}>
      <KeyValue
        items={[
          { label: 'Context window', value: e.context_window?.toLocaleString() ?? 'unknown' },
          { label: 'Max output', value: e.max_output_tokens?.toLocaleString() ?? 'unknown' },
          {
            label: 'Tier',
            value:
              e.free_tier === true
                ? 'free'
                : e.free_tier === false
                  ? 'paid'
                  : 'unknown (treated as paid)',
          },
          { label: 'Lifecycle', value: e.lifecycle ?? '—' },
          {
            label: 'Price',
            value: e.pricing
              ? `${formatPricePerMtok(e.pricing.input_micro_usd_per_mtok)} in · ${formatPricePerMtok(e.pricing.output_micro_usd_per_mtok)} out — ${e.pricing.source ?? 'no source'}${e.pricing.checked_at ? `, checked ${e.pricing.checked_at}` : ''}`
              : 'unknown — paid routing refuses unknown prices',
          },
          { label: 'Quality tier', value: model.quality_tier ?? 'not set' },
          {
            label: 'Has overrides',
            value: Object.keys(model.overrides).length
              ? Object.keys(model.overrides).join(', ')
              : 'no',
          },
        ]}
      />
      <DataTable
        caption="Capabilities"
        rows={caps}
        getRowId={([k]) => k}
        empty={<p className={styles.muted}>No capability data.</p>}
        columns={[
          {
            id: 'cap',
            header: 'Capability',
            rowHeader: true,
            cell: ([k]) => <code>{k}</code>,
            sortValue: ([k]) => k,
          },
          {
            id: 'state',
            header: 'Evidence',
            cell: ([, v]) => <StatusPill status={v.state} />,
            sortValue: ([, v]) => v.state,
          },
          { id: 'src', header: 'Source', cell: ([, v]) => v.source ?? '—' },
          { id: 'date', header: 'Checked', cell: ([, v]) => v.checked_at ?? '—' },
        ]}
      />
    </div>
  );
}

type Tri = '' | 'true' | 'false';

function OverridesForm({ model, onDone }: { model: Model; onDone: () => void }) {
  const ov = overridesOf(model);
  const qc = useQueryClient();
  const toast = useToast();
  const [display, setDisplay] = useState(ov.display_name ?? '');
  const [ctx, setCtx] = useState(ov.context_window ? String(ov.context_window) : '');
  const [maxOut, setMaxOut] = useState(ov.max_output_tokens ? String(ov.max_output_tokens) : '');
  const [free, setFree] = useState<Tri>(
    ov.free_tier === true ? 'true' : ov.free_tier === false ? 'false' : '',
  );
  const [lifecycle, setLifecycle] = useState(ov.lifecycle ?? '');
  const [priceIn, setPriceIn] = useState(
    ov.pricing ? String(ov.pricing.input_micro_usd_per_mtok / 1_000_000) : '',
  );
  const [priceOut, setPriceOut] = useState(
    ov.pricing ? String(ov.pricing.output_micro_usd_per_mtok / 1_000_000) : '',
  );
  const [priceSource, setPriceSource] = useState(ov.pricing?.source ?? '');
  const [quality, setQuality] = useState(
    model.quality_tier !== null ? String(model.quality_tier) : '',
  );
  const [caps, setCaps] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(ov.capabilities ?? {}).map(([k, v]) => [k, v?.state ?? ''])),
  );
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const priceErr =
    (priceIn || priceOut || priceSource) && !(priceIn && priceOut && priceSource)
      ? 'Give input price, output price and a source.'
      : undefined;

  async function save() {
    if (priceErr) return;
    setPending(true);
    setError(null);
    const today = new Date().toISOString().slice(0, 10);
    const capEntries = Object.entries(caps).filter(([, v]) => v);
    const removedCap = Object.keys(ov.capabilities ?? {}).some((k) => !caps[k]);
    const overrides: ModelOverrides = {
      display_name: display.trim() || null,
      context_window: ctx ? Number(ctx) : null,
      max_output_tokens: maxOut ? Number(maxOut) : null,
      free_tier: free === '' ? null : free === 'true',
      lifecycle: (lifecycle || null) as ModelOverrides['lifecycle'],
      pricing:
        priceIn && priceOut && priceSource
          ? {
              input_micro_usd_per_mtok: Math.round(Number(priceIn) * 1_000_000),
              output_micro_usd_per_mtok: Math.round(Number(priceOut) * 1_000_000),
              source: priceSource.trim(),
              checked_at: today,
            }
          : null,
      capabilities: capEntries.length
        ? Object.fromEntries(
            capEntries.map(([k, v]) => [
              k,
              { state: v as CapabilityValue['state'], source: 'owner', checked_at: today },
            ]),
          )
        : null,
    };
    try {
      // Capability overrides merge server-side; clear them first when one was removed.
      if (removedCap) await patchModel(model.id, { overrides: { capabilities: null } });
      await patchModel(model.id, {
        overrides,
        quality_tier: quality === '' ? null : Number(quality),
      });
      await qc.invalidateQueries({ queryKey: qk.modelsAll });
      toast({ tone: 'success', title: `Overrides saved for ${model.model_id}` });
      onDone();
    } catch (e) {
      setError(e);
    } finally {
      setPending(false);
    }
  }

  const e = effectiveOf(model);
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(ev) => {
        ev.preventDefault();
        void save();
      }}
    >
      <p className={styles.muted}>
        Empty fields inherit the catalog value (shown as placeholder). Catalog updates never touch
        your overrides.
      </p>
      {error ? <ErrorState error={error} title="Overrides not saved" compact /> : null}
      <div className={styles.formRow}>
        <FormField label="Display name">
          <Input
            value={display}
            onChange={(x) => setDisplay(x.target.value)}
            placeholder={
              typeof model.catalog.display_name === 'string' ? model.catalog.display_name : ''
            }
          />
        </FormField>
        <FormField label="Lifecycle">
          <Select
            value={lifecycle}
            onChange={(x) => setLifecycle(x.target.value)}
            placeholder={`inherit (${e.lifecycle ?? '—'})`}
            options={['active', 'deprecated', 'retired'].map((v) => ({ value: v, label: v }))}
          />
        </FormField>
      </div>
      <div className={styles.formRow}>
        <FormField label="Context window (tokens)">
          <Input type="number" min={1} value={ctx} onChange={(x) => setCtx(x.target.value)} />
        </FormField>
        <FormField label="Max output (tokens)">
          <Input type="number" min={1} value={maxOut} onChange={(x) => setMaxOut(x.target.value)} />
        </FormField>
        <FormField label="Tier">
          <Select
            value={free}
            onChange={(x) => setFree(x.target.value as Tri)}
            placeholder="inherit"
            options={[
              { value: 'true', label: 'Free tier' },
              { value: 'false', label: 'Paid' },
            ]}
          />
        </FormField>
        <FormField label="Quality tier" help="Routes can require a minimum.">
          <Input
            type="number"
            min={0}
            value={quality}
            onChange={(x) => setQuality(x.target.value)}
          />
        </FormField>
      </div>
      <fieldset className={styles.fieldset}>
        <legend>Price (USD per 1M tokens)</legend>
        <div className={styles.formRow}>
          <FormField label="Input" error={priceErr}>
            <Input
              type="number"
              min={0}
              step="any"
              value={priceIn}
              onChange={(x) => setPriceIn(x.target.value)}
            />
          </FormField>
          <FormField label="Output">
            <Input
              type="number"
              min={0}
              step="any"
              value={priceOut}
              onChange={(x) => setPriceOut(x.target.value)}
            />
          </FormField>
          <FormField
            label="Source"
            help="Where the price comes from (URL or note); dated today on save."
          >
            <Input value={priceSource} onChange={(x) => setPriceSource(x.target.value)} />
          </FormField>
        </div>
      </fieldset>
      <fieldset className={styles.fieldset}>
        <legend>Capability evidence overrides</legend>
        <div className={styles.formRow}>
          {ALL_CAPS.map((c) => (
            <FormField key={c} label={c}>
              <Select
                value={caps[c] ?? ''}
                onChange={(x) => setCaps({ ...caps, [c]: x.target.value })}
                placeholder={`inherit (${e.capabilities?.[c]?.state ?? 'unknown'})`}
                options={STATES.map((s) => ({ value: s, label: s }))}
              />
            </FormField>
          ))}
        </div>
      </fieldset>
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button type="submit" variant="primary" pending={pending} disabled={Boolean(priceErr)}>
          Save overrides
        </Button>
      </div>
    </form>
  );
}
