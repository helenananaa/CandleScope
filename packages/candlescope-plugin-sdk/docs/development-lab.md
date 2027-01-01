# Offline development lab

Use the [standalone preview CLI](composition.md) or the repository's backend Python.
With the wheels installed, replace `python backend/scripts/unified_plugin.py` with
`candlescope-plugin`. Use `fixture` to copy a scenario outside your project, and
`lab-pair` to rehearse a signed service pair and an optional provider upgrade. An
independent project needs only its public manifest, entry files and a test
scenario outside the package. No installation, credentials or publisher key
are required. This runs the code in a fresh restricted host. It is not a
signature or compatibility certificate.

```sh
python backend/scripts/unified_plugin.py lab examples/unified-plugins/range-channel --scenario examples/plugin-lab/channel.json
python backend/scripts/unified_plugin.py lab examples/unified-plugins/paged-activity --scenario examples/plugin-lab/pages.json --watch
```

The command emits JSON lines. Exit 0 means the checks passed. A failed run
identifies a stage, step and bounded reason code. A successful step includes
the virtual clock, operation, digest, size, selected values and elapsed time.
Raw URLs, headers, credentials, sidecar error text and response bodies are
excluded from the report. Use artificial data only.

## Scenario v1

The root declares `schema` equal to `candlescope.plugin-lab/1`, initial UTC
`nowMs` and 1–64 ordered `steps`. Optionally add `http` (ordered expected
GET responses, each with an https URL, status and JSON body) and
`mockCredentials` (boolean, false by default). This only installs a fixed
dummy key for each declared field in a disposable memory vault.

- `{"op":"advance","ms":5000}` advances publication cutoffs, window bounds
  and TTL. Authentication expiry, quotas, OS time and sandbox watchdogs keep
  their own clocks. Plugin code should use supplied event and request times.
- `{"op":"read","id":"activity","input":{"market":{...}}}` uses the live
  read API for this candidate, with no override for actor, activation or mode.
  Use the normal market, range, close, bars and params payloads.
- `{"op":"stream","exchange":"lab-feed","symbol":"BTCUSDT","interval":"1m",
  "url":"wss://feed.example.com/v1/public","frames":[...],"count":2}`
  replays upstream JSON messages through the host's spot K-line pipeline.
  Initial writes are checked by the WSS gateway. The peer never connects to a
  network. Count is the expected number of normalized events.
- A read or stream may have `expect`, a map of JSON pointers to exact scalar
  values, plus `inspect`, a list of pointers to include in diagnostics.
  Use a final `/#` to inspect the length of an array. Use `error` instead
  of expect/inspect to verify a known refusal. A mismatch fails the candidate.

The host checks request scopes and quotas before consulting fixtures. Missing
mocks cannot fall back to a real transport. Test profiles, publisher approvals,
signing keys and fixture responses are disposable. A missing isolation runtime
blocks execution.

## Save and replay

Watch only the selected source tree and scenario. Keep saves bounded and avoid
links. Related saves settle before evaluation. The first successfully checked
package pins the reviewed declaration for this session. Changing entry points,
capabilities, dependencies or scopes requires restarting the lab. Version and
display name can change. The lab keeps the most recent passing package and
scenario together. Type `r` then Enter to replay them, or `q` then Enter to
exit. Every run starts a fresh sidecar. Reloading does not patch a running
production process. Invalid candidates never overwrite the last passing copy.
