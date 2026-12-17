# Development policy

## Pyne retirement

CandleScope retired Pyne in PR #105. Preserve that decision when merging
older branches. Keep Pyne engines, plugins, editors, execution routes, build
inputs and bundles out of the product. Reject legacy Pyne scripts and
installed runtimes explicitly. Preserve original data and QA evidence.
Do not migrate scripts automatically or execute them as Pine or Python.
Keep regression coverage for retired entry points. Shared infrastructure
must respect the separate contracts of supported languages and plugins.

## Code Review Rules

Prioritize findings by real impact. Describe the trigger, evidence and
consequence in the app, CI, build or release process. Distinguish confirmed
defects from plausible risks and optional improvements. Call out failures
hidden by exception handling or fallback values.

- P0 covers data loss, a security boundary violation or incorrect financial
  results in normal use. P1 covers other wrong results, hangs or lost work
  in normal use. P2 covers those issues in unusual but realistic conditions.
- Keep monetary amounts in simulation, replay broker and trading accounts
  as `Decimal` until display. Check time units and interval endpoints across
  modules. Most backend timestamps use UTC epoch milliseconds.
  `BarData.time` and `OutputPoint.timestamp` use seconds.
  The history engine's `TimeRange` includes its end.
- Keep transient failures distinct from missing market data. Preserve
  finalized bars and avoid endless retries after a rejected write.
- Release locks, slots, leases and waiters on every exit, including cancellation.
