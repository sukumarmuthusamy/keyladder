import { ArrowDown, ArrowUp, ArrowUpDown } from 'lucide-react';
import { useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { ErrorState } from './ErrorState';
import { Skeleton } from './Skeleton';
import styles from './DataTable.module.css';

export type SortDirection = 'asc' | 'desc';
export interface SortState {
  columnId: string;
  direction: SortDirection;
}

export interface Column<T> {
  id: string;
  header: ReactNode;
  /** Plain-text header for the collapsed (card) layout when `header` is not a string. */
  headerText?: string;
  cell: (row: T) => ReactNode;
  /** Enables sorting on this column. Return null to sort last. */
  sortValue?: (row: T) => string | number | null;
  align?: 'start' | 'end';
  /** CSS width, e.g. '120px' or '20%'. */
  width?: string;
  /** Render this column's cells as <th scope="row"> (the row's name). One per table. */
  rowHeader?: boolean;
  /** Hidden in the collapsed layout (keep it for secondary detail only). */
  hideWhenCollapsed?: boolean;
  /**
   * Hidden while the table is narrower than 960px (and in the collapsed layout), so the columns that
   * matter keep readable widths. Secondary detail only: it must be available elsewhere.
   */
  hideWhenNarrow?: boolean;
}

export interface DataTableProps<T> {
  /** Accessible name; visible above the table unless hideCaption. */
  caption: string;
  hideCaption?: boolean;
  columns: Column<T>[];
  rows: T[] | undefined;
  getRowId: (row: T) => string;
  status?: 'loading' | 'error' | 'ready';
  error?: unknown;
  onRetry?: () => void;
  /** Shown when ready with zero rows. Use an EmptyState with an action. */
  empty: ReactNode;
  /** Controlled sort (server-side); omit for client-side sorting. */
  sort?: SortState | null;
  onSortChange?: (sort: SortState) => void;
  defaultSort?: SortState;
  loadingRows?: number;
  density?: 'compact' | 'comfortable';
  className?: string;
}

function compare(a: string | number | null, b: string | number | null): number {
  if (a === b) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' });
}

/**
 * Table with sortable headers (aria-sort), loading/error/empty rows and a card layout when its
 * container is narrower than 640px (container query; no JS).
 */
export function DataTable<T>({
  caption,
  hideCaption,
  columns,
  rows,
  getRowId,
  status = 'ready',
  error,
  onRetry,
  empty,
  sort: sortProp,
  onSortChange,
  defaultSort,
  loadingRows = 3,
  density = 'compact',
  className,
}: DataTableProps<T>) {
  const controlled = onSortChange !== undefined;
  const [localSort, setLocalSort] = useState<SortState | null>(defaultSort ?? null);
  const sort = controlled ? (sortProp ?? null) : localSort;

  const sorted = useMemo(() => {
    if (!rows) return [];
    if (controlled || !sort) return rows;
    const col = columns.find((c) => c.id === sort.columnId);
    if (!col?.sortValue) return rows;
    const get = col.sortValue;
    const out = [...rows].sort((a, b) => compare(get(a), get(b)));
    return sort.direction === 'desc' ? out.reverse() : out;
  }, [rows, columns, sort, controlled]);

  function toggle(columnId: string) {
    const next: SortState =
      sort?.columnId === columnId && sort.direction === 'asc'
        ? { columnId, direction: 'desc' }
        : { columnId, direction: 'asc' };
    if (controlled) onSortChange(next);
    else setLocalSort(next);
  }

  const colCount = columns.length;
  const label = (c: Column<T>) => c.headerText ?? (typeof c.header === 'string' ? c.header : c.id);

  let body: ReactNode;
  if (status === 'loading') {
    body = Array.from({ length: loadingRows }, (_, r) => (
      <tr key={`s${r}`} className={styles.row}>
        {columns.map((c) => (
          <td key={c.id} className={styles.cell} data-label={label(c)}>
            <Skeleton width={c.align === 'end' ? '40%' : '70%'} />
          </td>
        ))}
      </tr>
    ));
  } else if (status === 'error') {
    body = (
      <tr>
        <td colSpan={colCount} className={styles.stateCell}>
          <ErrorState error={error} title="Could not load this table" onRetry={onRetry} compact />
        </td>
      </tr>
    );
  } else if (sorted.length === 0) {
    body = (
      <tr>
        <td colSpan={colCount} className={styles.stateCell}>
          {empty}
        </td>
      </tr>
    );
  } else {
    body = sorted.map((row) => (
      <tr key={getRowId(row)} className={styles.row}>
        {columns.map((c) => {
          const props = {
            className: cx(
              styles.cell,
              c.align === 'end' && styles.end,
              (c.hideWhenCollapsed || c.hideWhenNarrow) && styles.secondary,
              c.hideWhenNarrow && styles.narrowHidden,
            ),
            'data-label': label(c),
          };
          return c.rowHeader ? (
            <th key={c.id} scope="row" {...props}>
              {c.cell(row)}
            </th>
          ) : (
            <td key={c.id} {...props}>
              {c.cell(row)}
            </td>
          );
        })}
      </tr>
    ));
  }

  const isState = status !== 'ready' || sorted.length === 0;

  return (
    <div className={cx(styles.container, className)}>
      <table
        className={cx(styles.table, styles[density], isState && styles.stateTable)}
        aria-busy={status === 'loading' || undefined}
      >
        <caption className={hideCaption ? 'sr-only' : styles.caption}>
          {caption}
          {status === 'loading' ? <span className="sr-only"> (loading)</span> : null}
        </caption>
        <thead className={styles.head}>
          <tr>
            {columns.map((c) => {
              const active = sort?.columnId === c.id;
              const ariaSort = active
                ? sort.direction === 'asc'
                  ? 'ascending'
                  : 'descending'
                : undefined;
              const Icon = active ? (sort.direction === 'asc' ? ArrowUp : ArrowDown) : ArrowUpDown;
              return (
                <th
                  key={c.id}
                  scope="col"
                  aria-sort={ariaSort}
                  className={cx(
                    styles.th,
                    c.align === 'end' && styles.end,
                    c.hideWhenNarrow && styles.narrowHidden,
                  )}
                  style={c.width ? { width: c.width } : undefined}
                >
                  {c.sortValue ? (
                    <button
                      type="button"
                      className={cx(styles.sortButton, active && styles.sortActive)}
                      onClick={() => toggle(c.id)}
                    >
                      {c.header}
                      <Icon size={13} aria-hidden="true" className={styles.sortIcon} />
                    </button>
                  ) : (
                    c.header
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>{body}</tbody>
      </table>
    </div>
  );
}
