import { useState } from "react";

/**
 * Calls `reset` while rendering when the saved key changes underneath a key
 * form: a change whose request timed out finished after all, or another window
 * made one. The form then drops an error and draft that no longer fit the key.
 */
export function useSavedKeyChange(saved: boolean, savedAtMs: number | null, reset: () => void): void {
  const current = `${saved}:${savedAtMs}`;
  const [seen, setSeen] = useState(current);
  if (current !== seen) {
    setSeen(current);
    reset();
  }
}
