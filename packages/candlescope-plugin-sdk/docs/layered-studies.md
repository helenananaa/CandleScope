# Chart inputs and native layers

An optional extension of `indicator/1`. Older hosts reject unknown fields. Existing
`close` indicators and single field projections keep their wire format and access.
Build against a host that understands the new declaration. See the
[range channel](../../../examples/unified-plugins/range-channel/manifest.json) and
[activity overlay](../../../examples/unified-plugins/paged-activity/manifest.json).

## Live bar calculations

Declare `input` with type `bars`, a window of 1–512 chart bars, an ordered subset
of `timeMs, open, high, low, close, volume, closed` in that order, and `warmup`.
Warmup is the number of initial nulls required in every output. Supply an integer
from 0 to window minus one, or name a bounded nonnegative integer parameter whose
maximum is below the window. More nulls are always allowed. The window is a fresh
calculation, not a persistent stream. Scope `indicator.input/1` to
`{"data":"live-bars","fields":["high","low","close"],"maxBars":512}` using the
exact union of requested fields and largest declared window. A live-close approval
does not cover this. No other permissions, network, credentials or provider entry
may be combined with chart input. There is no chart handle.

The host invokes `indicator.bars` with `bars` and `params`. Each row contains
exactly the declared keys. Times are increasing UTC opening milliseconds.
Volume is nonnegative. Prices must respect any supplied high and low.
`closed` is a boolean. The newest bar may still be forming. Do not infer
finality from wall time. Return `{"outputs":{"value":[...],"upper":[...]}}`.
The SDK's `StudyPlugin.compute_bars(indicator, bars, params)` returns the inner
dictionary. Each array has exactly one finite number or null per bar. Only
declared output IDs are allowed. Missing values are not zeros.

## Layers

The existing plot, color and title describe primary output `value`. A bars
indicator requires `layers`. A series projection may add layers from its own
source. Supply `pane` (`main` or `sub`) and optionally

- `plots` with up to five named lines, histograms or dots. Use id, title, plot
  and #rrggbb color. A series overlay also names its source field in each plot.
- `markers` with up to two sparse outputs. Use id, title, color and shape
  (`arrowUp` or `arrowDown`). A non-null sample draws one marker, including
  zero. Markers require bars and a main pane.
- `fills` with up to three bands. Use id, title, from, to and #rrggbbaa color.
  Reference two distinct line outputs. A fill has no computed array.

IDs are unique across layers. Display switches and colors are local chart
preferences. They are never passed to the calculation. Hidden or removed
studies stop consuming inputs. Calculations on chart bars are live only.
For historical, alert or scanner use, declare a separate single-field projection
or map each published layer using [numericOutputs](composition.md).
Each output needs a verifiable publication time and unit. Layered
series share a read and use the same publication cutoff for all fields.
The host never sends chart data back to an external series provider.

Check warmup and field validation, zero and null values, stale tick suppression,
plugin disable and reactivation, and preference restoration before distributing.
