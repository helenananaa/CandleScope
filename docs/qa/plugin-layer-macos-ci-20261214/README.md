# 插件层合并后的 macOS 安装版 CI 回执（#819，2026-12-14）

ADR-PLUGIN-001 P1–P5 合入后，macOS 打包应用跑了一遍插件安装版验收，回执原样存在 `macos-arm64/`。
按用户 2026-12-14 对 #819 的决定：CI 验过的算证据，CI 验不了的写"待验/未验"，不当作通过。
这些是 CI 回执，不是手动验收。Windows 的回执由 #906 记录。

## 运行

- 工作流：`.github/workflows/macos-unified-plugin.yml`（PR #907 引入）。
- 运行：[49200601981](https://github.com/helenananaa/CandleScope/actions/runs/49200601981)，第 1 次尝试，`installed (arm64)` 任务通过，2026-12-14 02:50–02:58 UTC。
- 源码：PR #907 的头 `9feafb002fa2323e13b84df0c0d69539e3ef20dc`，基于 main `03de4ab20`。
- 机器：GitHub `macos-15`，darwin arm64。
- 应用：`desktop:package:dir --mac --arm64` 打出的未打包目录 `CandleScope.app`，ad-hoc 签名，`codesign --verify --deep --strict` 通过。

## 每步结果（摘自 `unverified.json`）

| 步骤 | 内容 | 结果 |
| --- | --- | --- |
| `tracker` | Installed process tracker | passed |
| `rust` | Rust aho-corasick build | passed |
| `candidate` | Candidate executor check from the source checkout; the source-level marketplace policy refuses the restricted sidecar without isolation | passed |
| `package` | Unpacked .app, ad-hoc signed; codesign --verify | passed |
| `installed` | Hello Command: install, invoke, full quit, restart, invoke; the bundled Python indicator computes the same values before and after the restart (sent afresh each time); restricted aho-corasick imported locally is refused with the isolation message | passed |
| `takeover` | LOCAL_OFFLINE: startup takeover, startup fault, independent disable, restart, private file unchanged | passed |
| `pine` | Bundled Pine: chart frames, CSV import, queued and native runs, replay snapshot, restart restore, upgrade, rollback, disable, process cleanup | passed |
| `marketplace` | Marketplace install, upgrade, migration from a Platform v2 predecessor, restart, manual and health rollback | passed |
| `predecessor` | Migrated profile reopened in the preceding packaged application | 待验 |

restricted sidecar（macOS 没有隔离运行时，拒绝即 macOS 的结果）：

- 源码层的市场策略：refused（`candidate.json`：`marketplaceWithoutIsolation` 为 `rejected`）。
- 安装版本地导入：refused; still not enabled after a full restart（`installed.json`：`restrictedSidecar`）。
- 安装版市场：待验。

## 回执

| 文件 | 内容 |
| --- | --- |
| `candidate.json` | aho-corasick 候选包摘要；旧二进制的 12 个响应摘要一致；统一执行器调用 1/1 一致；无隔离时市场策略拒绝 |
| `installed.json` | Python 指标拒绝坏脚本、结果 `[22, 24]`、重启后相同（每次重新发送源码）；restricted aho-corasick 显示隔离提示被拒、重启后仍未启用；Hello Command 安装、调用、完全退出、重启后再调用 |
| `takeover.json` | LOCAL_OFFLINE：正常接管、启动故障、独立停用、正常重启四个阶段，私有文件哈希前后一致 |
| `pine.json` | 随包 `candlescope-pine-unified-0.4.0-Darwin-arm64.cspkg`：计算、运行、保存；重启恢复，升级到 0.4.1 再回滚到 0.4.0，停用；停用后重启，保存的运行保留 |
| `marketplace.json` | 从 `de62845ef` 生成的 Platform v2 前任安装迁移，旧文件逐字节不变、旧命令被拦；重启、手动回滚和健康回滚；两次回滚后重启，两边数据都在 |
| `unverified.json` | 每步结果和下面的待验清单 |

## 待验/未验（原样摘自 `unverified.json`）

- `predecessor-reopen`（待验）：Runs only on workflow_dispatch with verify_predecessor.
- `other-architecture`（待验）：This run covers arm64 only; x64 (Intel) needs its own run.
- `dmg-install`（待验）：CI tests the unpacked .app; no DMG is built, mounted or installed.
- `developer-id-signing`（待验）：The app is ad-hoc signed (build.mac.identity "-"); no Developer ID signature exists.
- `notarization`（待验）：The app is not notarized (build.mac.notarize false).
- `gatekeeper-quarantine`（待验）：The app is launched by path without a quarantine attribute; Gatekeeper does not assess it.
- `cross-release-upgrade`（待验）：The desktop app is not upgraded from a previous release; only plugin upgrades within one build run.
- `live-market-data`（待验）：Live market data is not asserted. LIVE-mode steps check no market data (the app may still refresh exchange metadata in the background); only the marketplace step routes network to a closed local proxy.
- `pine-in-chart-windows`（待验）：Pine runs through scripted chart frames and a replay snapshot; it is not mounted in live and replay chart windows across several windows.
- `cmd-q`（待验）：The scripts end the app by closing it, not with Cmd+Q from the menu.
- `live-startup-takeover`（待验）：Startup takeover runs in LOCAL_OFFLINE only; LIVE takeover of the other factories and non-main windows is #496.
- `saved-python-indicator-restore`（待验）：The Python indicator source is sent again after the restart; restoring a saved Python indicator from the workspace is not checked.
- `installed-marketplace-restricted`（待验）：The packaged marketplace step uses theme fixtures; no restricted sidecar package is submitted through the installed app's marketplace.
