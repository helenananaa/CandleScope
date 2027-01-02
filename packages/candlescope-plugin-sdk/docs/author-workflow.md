# Local development and review

The tools for public API 1 work in a project checkout or from the matching author tools wheel. All the commands below use local files. Never put a secret, a report, a package output or an author key in a source directory. Run your own projects or projects you have reviewed.

## Author contract

* `create DIRECTORY` creates a new adaptive candle study with a reproducible default input. Choose another SDK template using `--template`. Override the local ID with `--plugin-id`, the display title with `--name` and the other project's ID with `--peer-id`. The original `scaffold` command remains available. Only explicitly licensed examples include a CycloneDX inventory. Review the actual code, components and licenses before signing.
* `reference` lists templates, requirements and protocol names offline. Filter with a word or write a self-contained HTML page using `--output FILE.html`. The same bindings and checks run in the wheel.
* `doctor PROJECT...` reports the capabilities and environment a project requires. It never runs the plugin. `check PROJECT... --strict` validates the dependency graph and supports `--lock-out` and `--locked`.
* `dev PROJECT...` watches supported sources. Type `r` to replay the last passing version and `q` to exit. The watcher retains one immutable passing revision. Failed saves do not replace it. Restart after a change in service scope. `dev --once` and `test` run one cycle. `--report FILE.html` is available for one-shot previews. The report must be new and outside the projects.
* Pure data-only candle studies use deterministic finalized synthetic bars, with comparison of one pass and resumed evaluation, and no plugin execution. For a single supported sidecar supply an explicit offline `--scenario FILE.json` (use `fixture NAME FILE.json`). For a group of signed-in-the-lab services, pass all source directories. Calls to command widgets require `--commands`. A successful graph checks contracts and teardown. Browser tests check the separate UI. Unsupported profiles are rejected. A static preflight alone cannot pass as an execution test.
* `build PROJECT FILE.cspkg --key KEY --publisher ID` binds the reviewed bytes. For Python sidecars that import the SDK add `--include-python-sdk`.
* `publish FILE.cspkg DIRECTORY --key KEY --display-name NAME` prepares a **local review directory**. For a real index specify the intended artifact URL with `--url`. Without it the result is for offline rehearsal on a reserved example domain. The proposed release binds the same publisher, signature, inventory and archive hash. This command cannot upload, modify the trusted roots, enable a plugin or sign an index. An independent maintainer can inspect the result and process the proposal using `market-index`. Keep both private keys separate.

## Example

```sh
candlescope-plugin create smooth --plugin-id studio.smooth --name "Smooth candle study"
candlescope-plugin doctor smooth
candlescope-plugin dev smooth --once
candlescope-plugin test smooth --report preview.html
candlescope-plugin keygen --key author.key --public author.json
candlescope-plugin build smooth smooth.cspkg --publisher studio --key author.key
candlescope-plugin publish smooth.cspkg review --key author.key --display-name "Studio"
```

The HTML preview contains synthetic outputs. Gaps are intentional. A user of an independently signed file must still verify the fingerprint over a different channel. A verified market release follows its reviewed root and exact artifact digest. Either route can still require an additional permission or service review.

## Pinned TypeScript runtime on Windows x64

A restricted Node module still needs the separately qualified Windows x64 Node.js 24.22.3 runtime. Run `doctor` for the approved binary digest and selected source. An explicit `CANDLESCOPE_PLUGIN_NODE_EXECUTABLE` wins. A desktop bundle, a managed per-user copy, then the fixed system installation are considered in that order. If the chosen file is invalid, the host reports the failure. It never tries PATH, a plugin directory, Electron or another binary. Each launch checks the bytes copied into the isolated worker.

```powershell
candlescope-plugin runtime-prepare .\node.exe --user
candlescope-plugin doctor .\prices
```

The first command requires the exact local executable, does no network access and writes only to a versioned application runtime directory. It grants no plugin permission and never runs the supplied executable. An existing verified copy can be reused. Restart a running application after preparation.

For a desktop build use `runtime-prepare .\node.exe --output .\stage-node --license .\LICENSE` and point `CANDLESCOPE_DESKTOP_PLUGIN_NODE_DIR` at that absolute directory during packaging. The build accepts only the pinned executable and [the matching notice](https://github.com/nodejs/node/blob/v24.22.3/LICENSE), verified again while staging. Other files in the source folder are excluded. Without that build option no Node binary is added. The market still does not admit Node modules. No arbitrary runtime, production trust or sidecar permissions are added by this option.
