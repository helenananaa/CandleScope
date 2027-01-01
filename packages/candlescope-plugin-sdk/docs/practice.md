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


## Build and inspect a sample

From a checkout with the backend's Python dependencies, run the following
PowerShell commands with fresh output paths. Keep the signing key outside
the project directory. Record the full `result.keyId` returned by key
generation and share it with installers through a trusted, independent
channel. Reuse your existing signing key for subsequent releases.

```powershell
$tool = 'backend/scripts/unified_plugin.py'
$src = Join-Path $HOME 'example-exercise'
$key = Join-Path $HOME 'example-exercise.key'
$pub = Join-Path $HOME 'example-exercise.pub'
$pkg = Join-Path $HOME 'example-exercise.cspkg'
python $tool scaffold $src --template practice-ticket --plugin-id example.exercise --name 'Spot rehearsal'
python $tool keygen --key $key --public $pub
python $tool build $src $pkg --publisher example.author --key $key
python $tool inspect $pkg
python $tool verify-local $pkg --publisher example.author --plugin-id example.exercise --fingerprint $trustedFingerprint
```

Set `$trustedFingerprint` to the independently verified `hybrid1:…` value
before the last command. Verification does not install the package. For an
account-only card use `--template practice-balance` and a different ID.
Omit `--include-python-sdk` for both. Inspect the two complete manifests
for [the read-only template](../../../examples/unified-plugins/practice-balance/manifest.json)
and [the spot template](../../../examples/unified-plugins/practice-ticket/manifest.json).

## Contribution configuration

The [JSON Schema](../schemas/practice-1.json) documents a single contribution.
[Manifest validation](../src/candlescope_plugin_sdk/unified/practice.py) also
checks references, ordering, duplicate assets and numeric limits across the
package. The `view.json` entry in each example contains `{}`. The settings
belong in the signed manifest.

```json
[
  {
    "id": "overview",
    "kind": "practice-account/1",
    "entryId": "card",
    "configuration": {
      "title": "Practice overview",
      "sections": ["funds", "positions", "fills"]
    }
  },
  {
    "id": "spot",
    "kind": "practice-ticket/1",
    "entryId": "card",
    "configuration": {
      "title": "Spot ticket",
      "account": "overview",
      "assets": [{"base": "BTC", "quantity": "0.005"}],
      "sides": ["buy", "sell"],
      "maxNotional": "500"
    }
  }
]
```

- `account` is the contribution ID of the card in this package. A user
  selects an actual account inside the host. Other publishers' grants,
  the main profile and exchange account IDs are out of scope.
- Keep the declaration order shown for sections and sides. A base uses
  2–10 uppercase ASCII letters or digits, beginning with a letter, and
  cannot equal `USDT`. The application lets the user edit the default
  quantity. The author limits the assets, sides and notional. A quantity
  is neither a lot size nor standing authorization.
- Quantity, hypothetical price and notional cap are positive decimal
  strings with at most eight integer digits and eight fractional digits.
  The per-order notional must be between 1 and the smaller of the
  author's cap and 1,000 USDT. The account's UTC-day turnover limit is
  5,000 USDT across publishers. A single simulated fill charges 0.1%.
  Selling requires an existing holding. Buying requires cash for the fee.
- A read grant lasts up to 15 minutes. The optional ticket requires
  funds and positions, a separate five-minute enablement, an unexpired
  preview of up to 60 seconds and a native approval for each fill. A
  preview cannot cross the end of either grant or the UTC day. Stop,
  revocation and restart invalidate pending authority. A committed
  receipt remains accessible in the host activity log after uninstall.

The current test target is an isolated Windows x64 publisher preview with
`--publisher-preview --practice-extensions`. Activation is closed in a
regular profile, development install, marketplace or safe mode. See the
[host guide and verification record](../../../docs/PLUGIN_PRACTICE_zh.md).
There is no plugin API for account callbacks, native decisions, automated
execution or live funds.
