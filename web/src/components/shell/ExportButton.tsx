import { Download } from 'lucide-react';
import { useState } from 'react';
import { Button } from '@/components/ui/Button';
import { useToast } from '@/components/ui/Toast';
import { describeError } from '@/components/ui/errorRemedies';
import { saveBlob } from '@/lib/download';

/**
 * Downloads a server export (JSON Lines) through the session; the file goes straight to the browser's
 * download machinery and is never rendered in the page.
 */
export function ExportButton({
  label,
  fallbackName,
  run,
}: {
  label: string;
  fallbackName: string;
  run: () => Promise<{ blob: Blob; filename: string | undefined }>;
}) {
  const [pending, setPending] = useState(false);
  const toast = useToast();
  return (
    <Button
      iconStart={<Download size={15} />}
      pending={pending}
      pendingLabel="Exporting…"
      onClick={() => void save()}
    >
      {label}
    </Button>
  );

  async function save() {
    setPending(true);
    try {
      const { blob, filename } = await run();
      saveBlob(blob, filename ?? fallbackName);
      toast({ tone: 'success', title: `Saved ${filename ?? fallbackName}` });
    } catch (e) {
      const d = describeError(e);
      toast({ tone: 'danger', title: d.message, description: d.code });
    } finally {
      setPending(false);
    }
  }
}
