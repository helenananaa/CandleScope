# Typed methods and native workspaces

An opt-in extension of the unified v2 manifest. Unchanged series links keep
their field projections, independent review and wire format. Older hosts
reject the new kinds. Two separate projects illustrate this protocol,
[provider](../../../examples/unified-plugins/metrics-service/manifest.json) and
[consumer](../../../examples/unified-plugins/metrics-desk/manifest.json).

## Method contracts

Each `service-method/1` is one operation on a restricted Python sidecar. Give
it a title, mode (query, subscription or command), protocol range
`{"min":1,"max":2}`, inputs, outputs, maxRows, an explicit consumer list and
the redistributable license declaration. A `service-use/1` on a data entry
requests the same schema and mode, naming provider, [exact version or stable interval](composition.md)
and method ID in service. The protocol is the highest integer in both
ranges. Units, field order, types, limits, choice lists and subscription
period must match. Optional edges participate in dependency cycle checks.
Each matched method needs separate explicit approval of both active packages.

- Up to four inputs, each with id, type (text, integer or boolean) and
  1–32 distinct, bounded choices. Zero inputs are allowed. Avoid free text.
- One to eight output columns with id, type (also number) and unit.
  Return up to maxRows (1–64) exact records. Numeric gaps are null.
  Text is printable, 1–80 characters. Integers must be safe JSON integers.
- Only subscriptions have intervalMs (1000–60000). These are demand-driven
  snapshots. The host owns a short-lived lease, polls while visible and never
  admits overlapping requests for the same lease. Closing or losing approval
  cancels the active request. An abandoned lease expires.
- Only an explicit foreground action can call a command. Calls have a unique
  request ID. A retry of that ID during the same grant is refused. A lost
  response has unknown effect. Do not automatically repeat the operation.
  Commands here can only change the provider's own isolated state.

Implement `StudyPlugin.service(method, call)`. The authenticated consumer ID,
selected protocol, mode, sequence, and input dictionary are passed in a
`ServiceCall`. Return a list of dictionaries. No platform handle, account,
trading, external network or credential permissions are available. The
provider and client may not combine this profile with privileged entries.

## Workspace

Declare a `workspace/1` on the same data entry as the requests. Each control
adds title and default to an input. Reuse the exact control ID and schema to
link widgets. A widget references a local service-use ID by method, selects
a view (metrics, table, trend or button), and names columns in display order.
Trend uses one numeric column. Only a button may use a command. Only one
widget in a workspace may subscribe to the same method. Store layout and typed
selections under the stable view reference. Do not serialize service handles,
pending calls, output, consent, or the decision to start a subscription.

Verify missing parties, incompatible versions, schema errors, unauthorized
commands, cancellation, stale instances, expiry and restore before release.
Open the workspace from a live chart's extensions menu. Restoring a workspace
does not trigger a command or resume a live subscription.
