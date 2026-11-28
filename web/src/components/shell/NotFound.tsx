import { SearchX } from 'lucide-react';
import { Link, useLocation } from 'react-router';
import { EmptyState } from '@/components/ui/EmptyState';
import { PageHeader } from './PageHeader';

export function NotFound() {
  const { pathname } = useLocation();
  return (
    <>
      <PageHeader title="Page not found" />
      <EmptyState
        icon={<SearchX />}
        title="Nothing lives at this address"
        description={
          <>
            <code>{pathname}</code> is not a dashboard page. API paths such as <code>/v1/…</code>{' '}
            and <code>/admin/api/…</code> are not browsable here.
          </>
        }
        action={<Link to="/">Go to the overview</Link>}
      />
    </>
  );
}
