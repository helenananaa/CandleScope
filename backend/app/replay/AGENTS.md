# Replay requirements

Replay is a local trading practice and review tool. Keep future market data
hidden during training. Users control their own local files. Validate imported
and restored state for corruption and mismatched inputs. Avoid adding work to
the trading path solely to prevent local edits.

## Correctness and recovery

- Preserve execution order, event stop times, order interactions, fills,
  balances, margin and liquidation behavior. Process simultaneous events
  consistently across markets. Preserve path-dependent results such as
  drawdown using the actual order of portfolio valuations.
- Keep review history, charts and curves consistent with the committed
  revision, source time grid and revealed range. Shared market data must
  remain independent of account and run state.
- Make account changes, history and recovery positions durable together.
  Publish only committed results. Preserve rollback, cancellation, recovery
  after an interrupted write and idempotent command retries.
- Define compatibility when changing storage. Check financial outcomes,
  review reconstruction and recovery across supported versions. A versioned
  redesign may change the byte representation.

## Performance

Keep multi-market BAR interval acceleration enabled by default with an
explicit off switch. Retain exact ordered execution whenever acceleration
cannot preserve the applicable risk, timing or accounting semantics.

Measure actual work and elapsed time for the affected stages. Separate
indexing and startup, first and warm advances, deferred curve reads and
browser updates. Report browser responsiveness only from browser evidence.

For context on older checkpoints, batching and caching, see the
[implementation history](../../../docs/replay-design-history.md).
