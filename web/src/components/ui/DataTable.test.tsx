import { screen, within } from '@testing-library/react';
import { ApiError } from '@/api/client';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { DataTable } from './DataTable';
import type { Column } from './DataTable';

interface R {
  id: string;
  name: string;
  priority: number;
}
const rows: R[] = [
  { id: '1', name: 'beta', priority: 2 },
  { id: '2', name: 'alpha', priority: 10 },
  { id: '3', name: 'gamma', priority: 1 },
];
const columns: Column<R>[] = [
  { id: 'name', header: 'Name', rowHeader: true, cell: (r) => r.name, sortValue: (r) => r.name },
  {
    id: 'priority',
    header: 'Priority',
    align: 'end',
    cell: (r) => r.priority,
    sortValue: (r) => r.priority,
  },
];
const names = () => screen.getAllByRole('rowheader').map((c) => c.textContent);

describe('DataTable', () => {
  it('marks hideWhenNarrow columns (header and cells) for the narrow-container rule', () => {
    renderUi(
      <DataTable
        caption="Requests"
        columns={[
          ...columns,
          { id: 'extra', header: 'Extra', cell: () => 'x', hideWhenNarrow: true },
        ]}
        rows={rows}
        getRowId={(r) => r.id}
        empty={null}
      />,
    );
    expect(screen.getByRole('columnheader', { name: 'Extra' }).className).toMatch(/narrowHidden/);
    const cells = screen.getAllByText('x');
    expect(cells).toHaveLength(3);
    for (const c of cells) expect(c.className).toMatch(/narrowHidden/);
    expect(screen.getByRole('columnheader', { name: /Priority/ }).className).not.toMatch(
      /narrowHidden/,
    );
  });

  it('sorts client-side with aria-sort and keyboard-operable headers', async () => {
    const { user, container } = renderUi(
      <DataTable
        caption="Credentials"
        columns={columns}
        rows={rows}
        getRowId={(r) => r.id}
        empty={null}
      />,
    );
    expect(screen.getByRole('table', { name: 'Credentials' })).toBeInTheDocument();
    expect(names()).toEqual(['beta', 'alpha', 'gamma']);
    const priorityHeader = screen.getByRole('columnheader', { name: /priority/i });
    await user.click(within(priorityHeader).getByRole('button'));
    expect(priorityHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(names()).toEqual(['gamma', 'beta', 'alpha']); // numeric, not lexical
    within(priorityHeader).getByRole('button').focus();
    await user.keyboard('{Enter}');
    expect(priorityHeader).toHaveAttribute('aria-sort', 'descending');
    expect(names()).toEqual(['alpha', 'beta', 'gamma']);
    expect(screen.getByRole('columnheader', { name: /name/i })).not.toHaveAttribute('aria-sort');
    await expectNoAxeViolations(container);
  });

  it('controlled sort only emits changes', async () => {
    const onSortChange = vi.fn();
    const { user } = renderUi(
      <DataTable
        caption="T"
        columns={columns}
        rows={rows}
        getRowId={(r) => r.id}
        empty={null}
        sort={null}
        onSortChange={onSortChange}
      />,
    );
    await user.click(screen.getByRole('button', { name: /name/i }));
    expect(onSortChange).toHaveBeenCalledWith({ columnId: 'name', direction: 'asc' });
    expect(names()).toEqual(['beta', 'alpha', 'gamma']);
  });

  it('renders loading, error and empty rows', async () => {
    const { rerender, container } = renderUi(
      <DataTable
        caption="T"
        columns={columns}
        rows={undefined}
        getRowId={(r) => r.id}
        status="loading"
        empty={<p>Nothing yet</p>}
      />,
    );
    expect(screen.getByRole('table')).toHaveAttribute('aria-busy', 'true');
    expect(screen.getByRole('table', { name: /\(loading\)/ })).toBeInTheDocument();
    await expectNoAxeViolations(container);

    const onRetry = vi.fn();
    rerender(
      <DataTable
        caption="T"
        columns={columns}
        rows={undefined}
        getRowId={(r) => r.id}
        status="error"
        error={new ApiError({ code: 'http_500', message: 'x', status: 500, requestId: 'req_t' })}
        onRetry={onRetry}
        empty={null}
      />,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('req_t');

    rerender(
      <DataTable
        caption="T"
        columns={columns}
        rows={[]}
        getRowId={(r) => r.id}
        empty={<p>Nothing yet</p>}
      />,
    );
    expect(screen.getByText('Nothing yet')).toBeInTheDocument();
  });

  it('cells carry data-label for the collapsed layout', () => {
    renderUi(
      <DataTable
        caption="T"
        columns={columns}
        rows={rows.slice(0, 1)}
        getRowId={(r) => r.id}
        empty={null}
      />,
    );
    expect(screen.getByRole('cell', { name: '2' })).toHaveAttribute('data-label', 'Priority');
  });
});
