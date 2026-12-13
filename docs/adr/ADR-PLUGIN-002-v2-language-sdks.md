# ADR-PLUGIN-002：只说 `candlescope.plugin/2` 的语言 SDK、示例和一致性套件怎么处理

- 状态：Accepted（2026-12-14 用户选 A，见 §6）
- 日期：2026-12-14
- 基线：PR #896 的头 `5973ba8e2`（main `c4a1b8aa9` 加 P4c2b；#896 已合入 main `46fd07262`）。下文行号在这些提交上相同，另有说明的除外
- 关联：#897、[ADR-PLUGIN-001](ADR-PLUGIN-001-one-plugin-lifecycle.md)（P4，#817）、ADR-DATA-002 §7.4
- 不在本记录内：删除本身（另开 PR 实施 A）；宿主侧 Java/Node/WASM 运行时供应、隔离和市场支持；Pyne（已退役，见 `AGENTS.md`）。

## 1. 问题

ADR-PLUGIN-001 P4 删掉了 Platform v2 Host（#892、#894、#896）。统一 sidecar 用同一种 JSONL 信封，
但协议是 `candlescope.unified-entry/1`（`backend/app/plugin_lifecycle/executors.py:28`）：宿主发出的第一帧就是
`activate`，没有 `handshake`。

下面这些包只说 `candlescope.plugin/2`，收到 `handshake` 之前的任何请求都回 `HANDSHAKE_REQUIRED`
（Java `Dispatcher.java:103`–`:107`，TypeScript `src/index.mts:778`，Rust `src/lib.rs:728`）。
所以用它们写的 sidecar 在统一宿主上起不来：

| 包 | 内容 |
| --- | --- |
| `packages/candlescope-plugin-sdk-java` | Java SDK，`Dispatcher.java` 673 行 + `Json.java` 572 行 |
| `packages/candlescope-plugin-sdk-typescript` | Node SDK `@candlescope/plugin-sdk-node` 0.1.0，`src/index.mts` 1,340 行，`release/` 里有一个 tgz |
| `packages/candlescope-plugin-sdk-rust-wasm` | Rust 库 `candlescope-plugin-sdk-wasm`，`src/lib.rs` 906 行（JSON 编解码 + v2 服务端） |
| `examples/plugin-platform-native-rust` | Phase 3 native 参考插件，自带协议实现 |
| `examples/plugin-platform-node-typescript` | Phase 7 Node 参考插件，`runtime/sdk.mjs` 是编译好的 Node SDK 副本 |
| `examples/plugin-platform-wasm-rust` | Phase 8 WASM 参考插件，依赖 Rust SDK |
| `packages/plugin-conformance` | `suite.json` + `check.py`：Platform v2 的一致性登记表（`"protocol": "candlescope.plugin/2"`） |
| `backend/scripts/plugin_platform_multi_runtime_phase9.py`、`phase11_{sdk,ta4j,regression,browser_evidence}.py` | 多运行时 Phase 9/11 的门禁和 GA 编排脚本 |

另外，Python SDK 的 `candlescope_plugin_sdk/platform_v2/{chart,market,paper,render}.py`（共 1,683 行）
是 Q1/Q2 已退役的能力（chart-layer、行情读取、Paper、Render IR v2）的 DTO，剩下的示例都不用它们。

## 2. 现在谁在用

没有任何 CI workflow 运行上面这些 SDK 的自测、示例、`plugin-conformance/check.py` 或 Phase 9/11 脚本。
桌面构建（`frontend/scripts/`、`desktop-plugin-sources.json`、`package.json`）也不引用它们。逐项：

| 包 | 仍在用它的地方 |
| --- | --- |
| Java SDK | `examples/plugins/ta4j-elliott-adapter/scripts/build_release.py:22` 把 SDK 源码编进 ta4j 适配器的 jar；`phase11_sdk.py`；`plugin-conformance` 的 `sdkConsumers`；GitHub 导入脚手架 `java-library` 模板的注释（`scaffold.py:386`："Add only the public CandleScope Java SDK"） |
| TypeScript SDK | `phase11_sdk.py`；`plugin-conformance`；Node 示例里的编译副本；脚手架 `node-library` 模板（`scaffold.py:449`）。从没发布过：仓库没有对应的 tag 或 Release |
| **Rust SDK** | **统一插件在用。** `examples/unified-plugins/aho-corasick/Cargo.toml:11` 依赖它，`src/main.rs:3` 用它的 `parse_json`、`Value`、`ProtocolError`、`MAX_MESSAGE_BYTES`，`:14` 用 `include!` 引入旧适配器 `examples/plugins/aho-corasick-adapter/src/main.rs`（那份源码用 SDK 的 `serve` 和 `Plugin`）。`windows-unified-plugin.yml:66`–`:71` 编译旧适配器和统一候选包，再比对两者的输出。旧适配器的 `supply-chain.lock.json:60`–`:76` 按摘要锁定 SDK 的 `Cargo.lock`、`Cargo.toml`、`src/lib.rs`，和今天的字节一致。另有 WASM 示例和脚手架 `wasm-computation` 模板（`scaffold.py:476`） |
| native-rust 示例 | 只有 `backend/tests/plugin_platform_native_testkit.py`，这个 testkit 在 main 上已经没有人 import |
| node-typescript 示例 | 无人 import 的 `plugin_platform_node_testkit.py`；`plugin-conformance` 的 `runtimeTranscripts`；作者指南 |
| wasm-rust 示例 | 无人 import 的 `plugin_platform_wasm_testkit.py`；`phase11_sdk.py`；`plugin-conformance`；作者指南。P4c2a 把 `wasmtime_policy.py` 挪到了它的 `scripts/`，只有它自己的 `build_release.py` 用 |
| `plugin-conformance` | 没有 CI 或测试运行 `check.py`。ADR-DATA-002 §7.4（`:317`）写着 provider 脚本作者"用 `packages/plugin-conformance` 做一致性检查"，那是 ADR-PLUGIN-001 之前的计划，没有建成；登记表里没有 provider 用例 |
| Phase 9 脚本 | `run_gate()` 一进来就报错（`phase9.py:165`–`:170`，Q5 已退役）；`capture_contract()` 读 aho-corasick 旧适配器。它的测试 `backend/tests/test_plugin_platform_multi_runtime_phase9.py` 不在任何 CI 阶段 |
| Phase 11 脚本 | 只有 `docs/PLUGIN_PLATFORM_MULTI_RUNTIME_PHASE11_zh.md` 提到；是 Windows 上手动跑的 GA 编排（调 `javac.exe`、Platform v2 transcript）。同组的 `phase11_support.py` 已在 P4c1 退役 |
| `platform_v2/{chart,market,paper,render}.py` | 对 #896 头的全部 `.py` 做 AST 扫描：`platform_v2` 以外只有 SDK 测试 `tests/test_platform_v2_market_render.py`（5 个测试，在 `unified-plugin-contract.yml` 的 SDK pytest 里跑）import 它们；`scripts/package_smoke.py` 在子进程里 import `PAPER_PROTOCOL_V1`。统一 Pine/Python 入口用的 `MarketContext` 来自 `candlescope_plugin_sdk`（`models.py:368`），是另一个类 |

还有 4 个 testkit 已经没人 import：`backend/tests/plugin_platform_{native,node,wasm,java}_testkit.py`（P4c 删掉了它们的使用者）。

提到这些路径的历史证据不动：`docs/qa/*-20261101/source-package-manifest.json`、
`docs/evidence/plugin-platform-multi-runtime-phase11-*.json`、`docs/PLUGIN_PLATFORM_MULTI_RUNTIME_PHASE*_zh.md`、
`docs/perf-baselines/`。

## 3. 产品里现在能不能跑 Java、Node、WASM 统一包

- 统一清单接受这三种运行时（SDK `unified/manifest.py:47` 的 `RUNTIMES`）。
- 市场拒绝：签名包的 sidecar 只能是 `native-executable` 或 `python-module`（`plugin_marketplace_v2/service.py:1096`）。
- `restricted` 不行：宿主的隔离运行时只为 Python 和 native 准备了运行环境，`v3 build` 拒绝 restricted 的 Java/Node/WASM 包
  （`plugin_github_import_v3/build.py:77`、`:523`）。作者必须在打包前把清单改成 `trust: full-trust`；
  安装时只能确认包里已经声明的信任级别，不能在那一步改。脚手架生成的清单默认是 `restricted`。
- 解释器从后端进程的 `PATH` 找（`executors.py:500`–`:506` 的 `shutil.which`）；受管运行时供应已在 P4c2a 删除。
  打包版上从 `PATH` 找到 `java`/`node`/`wasmtime` 的情况没有验证过。
- 没有测试真的启动过这类 sidecar：`test_unified_plugin_runtime.py:182` 只测"找不到解释器时整包拒绝"。

所以今天唯一的路是：作者手写 unified-entry/1（没有一个非 Python SDK 会说它），清单声明 `full-trust` 后打包，
用户在本地放入 `.cspkg` 并确认完全信任，机器上 `PATH` 里还要有解释器。

## 4. 移植要做什么

统一宿主沿用 Platform v2 的 JSONL 信封和 generation（`plugin_host/transport.py` 的 `PlatformV2Transport`），
变的是帧的顺序和参数：

| 步骤 | Platform v2 | 统一入口，`hostApiVersion` 1（命令） | 统一入口，`hostApiVersion` 2（provider contribution） |
| --- | --- | --- | --- |
| 开场 | generation 0 的 `handshake`，再 `describe` | 没有；第一帧就是 `activate` | 同左 |
| 激活 | `activate`（实例 ID、授权） | `activate` 带 `{protocol, identity, storage}`，信封 generation 等于 `identity.generation`；回复必须恰好是 `{protocol, identity}`，身份原样回显（`executors.py:322`–`:347`） | 同左，另带 `capabilities` 句柄 |
| 调用 | `invoke {contributionId, input, requestContext}` | `invoke {input}`（`:354`–`:361`） | 和 Platform v2 相同，含 `host.call`（`:363`–`:392`） |
| 取消 | `cancel` 帧 | 宿主直接结束进程（`:291` `terminate_on_cancel`），SDK 不用处理 | `cancel` 帧，和 Platform v2 相同 |
| 关闭 | `deactivate`、`shutdown` | 宿主直接结束进程（`transport.close()`），SDK 不用处理 | 先 `deactivate`，成功后用 generation 0 发 `shutdown`（`:403`–`:443`） |
| 其他 | `describe`、`healthCheck`、`prepareUpgrade`、`eventBatch` | 宿主不发 | 宿主不发 |

Python 已经这样做了：`candlescope_plugin_sdk/unified/platform.py`（151 行）用新的 `activate` 代替握手，
其余沿用 v2 分发器。

各 SDK 的移植量（估计，未动手）：

- **Java、TypeScript**：各加一个统一入口模式。新的激活状态机（字段集精确匹配、身份回显、generation 对齐），
  `invoke` 接受没有 `contributionId` 的 `{input}`，JSON 和行读写照用。每个约 150–250 行加自测；
  只做 `hostApiVersion` 1 就够命令类插件用。自测要 JDK 和 Node 24，CI 现在没有对应的 job。
- **Rust**：代码量相同，但 `src/lib.rs` 被 aho-corasick 旧适配器的供应链锁按字节锁定，又被统一 aho-corasick 包
  `include!` 间接使用。要么新开一个 crate 或版本、保持 0.1.0 字节不变，要么重新审核那份锁。
- **示例**：三个示例都要按统一清单重写（manifest、入口、transcript）。
- **一致性套件**：要以 `candlescope.unified-entry-transcript/1`（`v3 build` 已经校验）为准重写。
  这个 transcript 现在不覆盖 provider 类 contribution，所以 provider 一致性检查是新工作，不是移植
  （多资产会话的结论：放在 D6e 或之后）。

SDK 移植本身不大。让 Java/Node/WASM 插件真正能用的是宿主侧的工作：受管运行时（P4c2a 删了）、
这三种运行时的隔离沙箱、市场接受它们（`service.py:1096`）、一个端到端启动测试。这才是要定的产品问题，
本记录不替它做决定。

## 5. 建议

| 包 | 建议 | 理由 |
| --- | --- | --- |
| Java SDK | 退役 | 起不来；从没发布；没有 CI；只移植 SDK 不能让 Java 插件进市场 |
| TypeScript SDK | 退役 | 同上；`release/*.tgz` 只在仓库里 |
| Rust SDK | **冻结** | 统一 aho-corasick 的构建和 Windows 验收要用；字节被锁定。README 标明"冻结，只作 aho-corasick 参考的 JSON 编解码，新插件不要用" |
| native-rust、node-typescript、wasm-rust 示例 | 退役 | 只说 v2；只有无人 import 的 testkit 和 GA 脚本引用；`wasmtime_policy.py` 随 WASM 示例一起走 |
| `plugin-conformance` | 退役 | v2 登记表，没人运行；多资产会话确认 provider 侧不受影响，ADR-DATA-002 §7.4 那句同一个 PR 改掉（或交给多资产会话在 D6e 时改） |
| Phase 9 脚本及其测试 | 退役 | 门禁已经一进来就失败；测试不在 CI |
| Phase 11 脚本（4 个） | 退役 | 手动 GA 编排，针对已删的 v2 运行时；证据 JSON 留在 `docs/evidence/` |
| 4 个无人 import 的 testkit | 退役 | 没有使用者 |
| `platform_v2/{chart,market,paper,render}.py` | 退役 | 对应 Q1/Q2 已退役的能力；多资产会话确认 D6e 不需要它们（D6e 建在 `provider.py` 上）。同一个 PR 必须删掉 `platform_v2/__init__.py` 里对它们的无条件 import 和 `__all__` 名字（不删的话 SDK 一 import 就失败，后端启动时 `plugin_lifecycle` 也会 import 这个包）、`tests/test_platform_v2_market_render.py`、`scripts/package_smoke.py` 里的 `PAPER_PROTOCOL_V1` 和它期望的输出 `candlescope.paper/1`（只删 import 的话，冒烟检查会拒绝正常的 wheel），以及 `docs/protocol-v2.md` 的对应章节 |

随之要处理的三件事：

- **`examples/plugins/ta4j-elliott-adapter`** 的构建把 Java SDK 源码编进 jar，Java SDK 退役后它不能在新的提交上重建。
  `docs/PLUGIN_PLATFORM_TA4J_PROVENANCE_UPGRADE_zh.md` §3 要求它的供应链锁、SBOM、构建回执、语料和对比结果一起保留，
  所以建议整个目录原地冻结、不删，删掉的只是驱动它的 `phase11_ta4j.py`。它的 README 和那份 provenance 指南写明：
  要重放构建，用退役 PR 之前的提交（那时 Java SDK 还在）。
  `examples/plugins/aho-corasick-adapter` 也留着（统一 aho-corasick 依赖它）。
- **脚手架和作者指南**：`java-library`、`node-library`、`wasm-computation` 模板的注释让作者用"公共 SDK"，
  而那些 SDK 不会说 unified-entry/1。建议保留模板、改掉这句，说明作者按 `backend/app/plugin_lifecycle/README_zh.md`
  （帧格式，参考 `examples/unified-plugins/workbench/worker.py`）手写 unified-entry/1，打包前把清单改成 `full-trust`，
  只能本地安装。
- **作者入口**：`README.md:164`、`:278` 和 `README_zh.md:145`、`:249` 把插件作者指向
  `docs/PLUGIN_PLATFORM_AUTHOR_RUNTIME_GUIDE_zh.md`，那份指南的发布步骤会运行 `plugin-conformance/check.py`、
  引用要删的示例清单。同一个 PR 把 README 改指 `docs/PLUGIN_PLATFORM_GITHUB_INTEGRATION_GUIDE_zh.md`
  （统一包的当前步骤，作者指南 §7 自己也这样说），作者指南标成历史文档。

退役时按 `AGENTS.md` 的做法：删除的文件写进 `backend/tests/test_plugin_layer_retirement.py` 的 `RETIRED_FILES`
（每个包写入口文件，如 `Dispatcher.java`、`src/index.mts`、`src/main.rs`、`check.py` 和各脚本），
SDK 模块写进 `RETIRED_MODULES` 前先确认 `plugin-layer-retirement.yml` 的 job 能 import SDK
（现在只设了 `PYTHONPATH: '.'`，不能 import 的模块会让这条检查空过）。`.gitattributes` 里 native-rust 示例那几行一起删，
Rust SDK 的保留。

## 6. 用户的决定（2026-12-14：选 A）

**A**：按 §5 执行。Rust SDK 和 ta4j 适配器冻结，其余退役；脚手架、README 和作者指南改说明。
一个 PR，Mac 上可做（只删文件和改文档，不需要构建工具链）。

没有选的方案：

- **B 移植。** Java、TypeScript、Rust SDK 各加统一入口模式（先做 `hostApiVersion` 1），三个示例和一致性套件按统一协议重写。
  要三到四个 PR 和 JDK、Node、Rust/wasmtime 的 CI job，做完后这类插件仍然只能完全信任本地安装，
  直到宿主侧运行时供应、隔离和市场另有决定。以后要支持这些运行时，从宿主侧的 ADR 开始，SDK 按那时的协议重写。
- **C 全部冻结。** 各 README 标明"只说 v2，统一宿主上跑不起来"，只删 4 个无人 import 的 testkit。
  成本最低，但脚手架继续指向用不了的 SDK，冻结的代码会慢慢和仓库脱节。
