import { useState } from "react";

/**
 * Keeps a key form in step with the saved key. When the saved key changes
 * underneath the form (a change whose request timed out finished after all,
 * or another window made one), the form drops its error and the draft it
 * submitted, but not a key the user has typed since. Returns the function the
 * form calls with its draft as it submits.
 */
export function useSavedKeyChange(
  saved: boolean,
  savedAtMs: number | null,
  setError: (value: null) => void,
  setDraft: (update: (draft: string) => string) => void,
): (draft: string) => void {
  const [submitted, setSubmitted] = useState<string | null>(null);
  const current = `${saved}:${savedAtMs}`;
  const [seen, setSeen] = useState(current);
  if (current !== seen) {
    setSeen(current);
    setError(null);
    setDraft((draft) => (draft === submitted ? "" : draft));
  }
  return setSubmitted;
}
