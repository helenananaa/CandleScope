# Deterministic indicator programs

Use an indicator/1 with an input of type candles or a published series field. Opt into the `programs` capability at major 1. The signed input window uses version 2. Existing version 1 windows retain their original semantics. The host interprets a finite typed program. It never imports author Python, fetches data or injects a clock while evaluating it.

## Time and state

- The last instruction produces the scalar result. The primary field supplies `sample`. Candle programs can also name measured OHLCV fields. A series program sees only its authorized scalar column. No access to another asset, another field or an unconfirmed bar is implied.
- By default, evaluate the most recent `length` observations, including the current one, in event order. Seed each such interval independently. A correction to an older event affects a published value only from its availability time. A missing measurement resets the continuous run. Emit gaps until at least `warmup` consecutive valid samples. Missing arguments, non-finite values, division by zero and results outside the safe numeric bound become gaps. Comparisons yield 1 or 0. Branches inspect only the selected result.
- For exact cumulative state on candles, set `anchorMs` to the initial UTC opening time in milliseconds. The first usable candle must open exactly there. Process each new candle once and carry state from the anchor. Do not silently reseed a truncated chart or alert history. BAR research must start at the anchor. For live alerts `length` is the maximum cold history budget, and a missing anchor makes the read unavailable. Moving or changing the anchor is a new formula. Intraday custom sessions and unproven sources have no implicit calendar.
- Ordinary references are zero-based indices of earlier instructions. A `prior` instruction reads a register from the preceding sample, using a specified earlier seed instruction on the first sample after reset. Its first index can name a later instruction of the *previous* sample. No same-sample cycle or future access is possible. `lag` takes one past input at a positive offset. It remains empty until that history exists.
- Recovery checks sample counts, timestamps, snapshot identity, register shape and finite values. Rewind and corrections discard invalid suffixes. Consumption across contexts requires the same initial history, observations, revision cut, version, parameters and end time. A user-defined constant is part of the signed plan. Regenerate the plan and pin a new input to change a constant.

## Cost and compatibility

Hosts validate untrusted graphs before evaluation. Limits apply to instruction count, register and lag storage and work per output. The version 1 fixed windows still cap length at 256. A DSL author can derive a new recurrence without adding an operation to the application. Only the serialized graph is installed. This protocol never turns general Python or TypeScript callbacks into historical code.

## Author walkthrough

Install the matching SDK and tools. Create the data-only sample with `candlescope-plugin scaffold desk --template adaptive-study --plugin-id demo.adaptive --name Adaptive`. Its three indicators cover a bounded EMA, the difference of two EMAs and asymmetric smoothing of the measured high, low and close. They require no data callback or network permission.

In your own build process, replace one input with a recurrence of your own. The SDK builds the plan and reports an invalid graph before packaging.

```python
import json
from pathlib import Path
from candlescope_plugin_sdk.unified.formula import Formula

path = Path("desk/manifest.json")
manifest = json.loads(path.read_bytes())
f = Formula()
price = (f.field("high") + f.field("low") + f.value) / 3
prior = f.previous(initial=price)
weight = (price > prior).choose(0.4, 0.1)
line = prior + weight * (price - prior)
prior.update(line)
manifest["contributions"][0]["configuration"]["input"] = {
    "type": "candles", "field": "close",
    "window": f.compile(line, length=120, warmup=5),
}
path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8", newline="\n")
```

Use `f.value.ema(12)`, `f.value.lag(2)`, arithmetic, `abs`, `.sqrt()`, `.minimum()`, `.maximum()`, comparisons or `.choose()`. The current instruction may read earlier instructions. Bind each `previous` once to an expression from the same builder. Use `candles=False` to compile a projection on a published field. A program has up to 32 steps, 1,024 delay slots and a history setting from 1 to 4,096. Rolling work per output is length times step count. The limit is 4,096 on candles and 1,024 on a published scalar. Anchored candle programs retain registers across steps and avoid replaying their entire history.

## Multiple clocks

Use the same publication index as host scans on already acquired data. Give each source an unambiguous market, instrument and interval key. Epochs are milliseconds. An observation basis requires the actual observed time. Each decision sees the latest eligible event and revision. Empty, withdrawn and expired readings remain gaps. Use a fixed common cutoff. A requested future decision is rejected.

```python
from candlescope_plugin_sdk.unified.alignment import Publication, align, index

fast = index([Publication(1000, 1999, 90), Publication(2000, 2999, 92)], max_age_ms=2000)
slow = index([Publication(0, 2500, 3, observed_ms=2700)], basis="observation", max_age_ms=5000)
grid = align({"venueA/BTC/1s": fast, "venueB/rate/5s": slow}, [2000, 2700, 3000], revealed_ms=3000)
assert [row["venueB/rate/5s"].value for row in grid] == [None, 3, 3]
```

These are pure operations on caller-provided values. Cross-package reads still require explicit grants. Host evaluation of a signed, shared field never sends other inputs to its provider. Strict BAR strategy execution currently binds one dataset and one scalar projection per expression. No author callback can open additional datasets through this interface.
