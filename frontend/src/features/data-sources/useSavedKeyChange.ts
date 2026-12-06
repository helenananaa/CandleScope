import { useState } from "react";

/**
 * Keeps a key form in step with the saved key. When the saved key changes
 * underneath the form (a change whose request timed out finished after all,
 * or another window made one), the form drops its error and its draft, unless
 * the user has typed since submitting. The form reports typing and
 * submitting; the hook keeps only that flag, never the key itself.
 */
export function useSavedKeyChange(
  saved: boolean,
  savedAtMs: number | null,
  setError: (value: null) => void,
  setDraft: (value: string) => void,
): { typed: () => void; submitted: () => void } {
  const [typedSinceSubmit, setTypedSinceSubmit] = useState(false);
  const current = `${saved}:${savedAtMs}`;
  const [seen, setSeen] = useState(current);
  if (current !== seen) {
    setSeen(current);
    setError(null);
    if (!typedSinceSubmit) setDraft("");
  }
  return { typed: () => setTypedSinceSubmit(true), submitted: () => setTypedSinceSubmit(false) };
}
