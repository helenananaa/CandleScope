# Practice accounts and tickets

This contract implements [P8A](https://github.com/helenananaa/CandleScope/issues/1052)
and [P8B](https://github.com/helenananaa/CandleScope/issues/1053) under the
[host decision](../../../docs/adr/ADR-PLUGIN-005-practice-extensions.md).
Use `hostApiVersion: 2` and `trust: "restricted"`. One data-only package
declares one `practice-account/1` and optionally one `practice-ticket/1`
on the same JSON entry. No commands, permissions, executable entries,
dependencies, imports or other contributions. Old hosts reject unknown
kinds. Installing a new package never starts a read or a trade.

- An account card declares a plain text title and a nonempty ordered
  subset of `funds`, `positions`, `fills`. Users select the account and
  may limit access further. Account data stays inside host UI and storage.
- A ticket names that card and requires funds and positions. It declares
  one to eight distinct base assets, a default quantity per asset, allowed
  sides and a maximum notional in USDT. Numbers are positive decimal
  strings. The host validates all terms. The author cannot supply an
  account, a price, a fee, a destination, a credential or an order id.
- Only the isolated rehearsal ledger accepts tickets. A user supplies a
  hypothetical price, reviews one order, then confirms it with the native
  desktop. Cancellation, revocation, expiry, stale revisions and a global
  stop must prevent pending trades. Stored receipts survive recovery
  without restoring authority.

Test with independently signed packages in a fresh preview profile. Compare
decimal amounts, fees and ledger versions against native local practice
matching. Exercise rejection, contention, recovery and revocation. No real
account or exchange credentials are needed.
