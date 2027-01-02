# Deterministic window indicators

[Version 2 programs](computation.md) support custom recurrences and explicit seed boundaries.

This optional extension to indicator/1 uses host calculations. Old manifests keep their original behavior. Older hosts must reject an unknown input or transform. See the rolling-channel and release-desk examples.

A restricted, data-only package with no privileges, executable entries or commands may declare this input on an indicator.

```json
{"type":"candles","field":"close","window":{"version":1,"operation":"mean","length":20}}
```

Use open, high, low, close or volume. The host reads measured fields from finalized bars only. No OHLCV leaves the host. For chart and training, use the closed prefix visible in that context. In backtests use immutable, untransformed BAR inputs with the selected dataset and window. Evaluate after each bar closes. For alerts use the canonical closed interval and refuse incomplete or stale inputs. An insufficient prefix produces gaps. The first N − 1 samples of each independent prefix are warm-up. Compare different consumers over the same prefix and market.

A field projection with input type series may include the same window object for a published field. This operates on distinct published events, independent of chart interval. At each decision, take the latest visible revision for each event, then the last N distinct events in event order. Corrections update results only when visible. Retractions and nulls leave gaps until they leave the window. Expiry follows the latest event. Existing approval and data-rights requirements apply to local and explicitly shared signals. A single projection cannot combine layers and a transform.

For version 1 use an integer length between 1 and 256 and an operation from mean, sum, minimum, maximum, change, deviation, upperBand or lowerBand. Change subtracts the oldest input from the newest. Deviation uses the population standard deviation. Bands add or subtract two standard deviations from the mean. Use chronological Neumaier compensated summation for the total and mean with finite binary64 values. Accumulate squared deviations from the mean in chronological order. A missing input or an out-of-budget result is a gap. Outputs retain the input unit. Preset parameters, host algorithm version, input, package and dependency identities are pinned. A different formula or package requires a fresh selection.

The rolling state holds at most N values. A BAR checkpoint binds the pending window and last bar time to the selected input. Restoring a malformed or mismatched window fails. Incremental execution is tested against full recomputation, historical revisions, rewinds, missing values and checkpoint restoration. Custom executable callbacks remain live-only.
