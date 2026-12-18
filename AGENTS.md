# Development policy

## Pyne is retired

Pyne was removed from CandleScope in PR #105. Future development must not
maintain Pyne or provide backward compatibility for old Pyne scripts or runtimes.

- Do not restore Pyne engines, plugins, editors, execution routes, build inputs,
  release bundles, compatibility shims, or automatic migration to another language.
- Reject unsupported legacy Pyne scripts and runtimes explicitly. Do not silently
  relabel or execute them as Pine or Python. Preserve original user data and
  historical QA evidence; retirement does not authorize deleting that evidence.
- When updating or merging older branches, preserve Pyne removal and discard
  obsolete Pyne support instead of resolving conflicts by restoring it.
- Keep shared infrastructure language-neutral. Pine, Python strategies, frontend
  JavaScript indicators, and supported community plugins retain their own contracts.
- Keep regression checks that reject retired Pyne entry points and prevent old
  installed runtimes from starting. These checks enforce removal, not compatibility.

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

- Report a problem only with a concrete trigger (inputs, state, order of events) that the shipped app, CI
  or a build or release script can reach, and the wrong result it causes. Skip style, naming, refactors
  and "what if" cases with no such trigger.
- P0: data loss, a crossed security boundary, or wrong money in normal use. P1: a wrong result, hang or
  lost work that a normal user can hit. P2: the same in an unusual but realistic situation.
- Defensive code is welcome where a value really can be wrong: user input, files, network, plugins,
  concurrent writers, crash recovery. Flag it, and do not ask for it, where callers or types already
  rule the state out, where the same check is repeated down a call chain, or where a broad `except` or
  a fallback value hides a real failure.
- Amounts in `backend/app/simulation`, `backend/app/replay/broker` and `backend/app/trading_accounts`
  stay `Decimal` until they are shown. Flag float arithmetic on them.
- Timestamps are UTC epoch milliseconds in most of the backend, but seconds in chart bars (`BarData.time`)
  and indicator output (`OutputPoint.timestamp`). Check the unit wherever the two meet.
- Whether a range includes its end depends on the type (`TimeRange` in `backend/app/data_engine/history`
  does), so check both sides when ranges cross modules.
- Market history: a temporary failure must never be stored as "no data", and a closed bar must never be
  replaced by a less final one. Refusing a write must not repeat forever while the market streams normally.
- Async code must release locks, slots, leases and waiters on every path, including cancellation.
