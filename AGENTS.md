# Development policy

## Pyne retirement

CandleScope retired Pyne in PR #105. Preserve that decision when merging
older branches. Keep Pyne engines, plugins, editors, execution routes, build
inputs and bundles out of the product. Reject legacy Pyne scripts and
installed runtimes explicitly. Preserve original data and QA evidence.
Do not migrate scripts automatically or execute them as Pine or Python.
Keep regression coverage for retired entry points. Shared infrastructure
must respect the separate contracts of supported languages and plugins.

## Public extension architecture

Follow [ADR-PLUGIN-003](docs/adr/ADR-PLUGIN-003-public-extension-platform.md)
when changing the plugin host, SDK, distribution or product extension points.
Keep one lifecycle. Use the section 9 checklist for affected contracts, time
boundaries, permissions and product evidence. Treat proposed APIs as design
targets until the product supports them. Resolve conflicts in the linked issue
and record the decision in the ADR before implementing a departure.

## Claiming tasks across machines

CandleScope is developed on a Mac and a Windows machine at the same time. Issue labels say who is
working on what.

- Every task gets a GitHub issue before work starts. The Mac claims its tasks with the `mac` label, on
  the issue and on its PR, and removes the label if it drops the task.
- Before picking up work, check the labels. Do not start or take over an issue or PR that another
  machine has claimed.
- The Mac has limited performance. It does not run desktop packaging or installed-app checks, full test
  suites, benchmarks, cold-load or long native runs, engine builds, or full-repo audits. File such work
  as an issue without `mac`, for the Windows machine or CI. If a Mac task needs one of these steps,
  let CI run it or file that step as its own issue.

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
