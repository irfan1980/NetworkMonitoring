import { useEffect, useState } from 'react';
import { listLocalScripts } from '../services/schedules';
import type { LocalScriptsResult } from '../types/schedules';

export function useLocalScripts(active: boolean) {
  const [data, setData] = useState<LocalScriptsResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    listLocalScripts()
      .then((d) => !cancelled && setData(d))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : 'Could not load local scripts'));
    return () => {
      cancelled = true;
    };
  }, [active]);

  return { data, error };
}
