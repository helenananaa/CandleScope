import type { AiControlStatus } from "./aiControlTypes.js";

/**
 * Message keys that describe the AI MCP grant. The badge names what is granted now; the scope
 * text and Control consent also cover workflow tools selected for the next Read/Control.
 */
export function aiControlAccessCopy(status: AiControlStatus | null, workflowsSelected: boolean) {
  const mode = status?.mode ?? "off";
  const workflowsGranted = mode !== "off" && !!status?.workflow?.enabled;
  return {
    access: mode === "control" ? (workflowsGranted ? "aiControl.controlWorkflows" : "aiControl.control")
      : mode === "read" ? (workflowsGranted ? "aiControl.readWorkflows" : "aiControl.read") : "aiControl.off",
    scopeReach: workflowsSelected || workflowsGranted ? "aiControl.scopeWorkflows" : "aiControl.scopeChartsOnly",
    grant: workflowsSelected ? "aiControl.grantWorkflows" : "aiControl.grant",
  } as const;
}
