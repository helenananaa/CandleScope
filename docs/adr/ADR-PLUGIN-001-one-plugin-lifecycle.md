# ADR-PLUGIN-001：只留一套插件生命周期，合并插件层

- 状态：Accepted（2026-12-08 用户确认，§6 的 Q1–Q5 全部按提议执行）
- 实施：P1–P5 已合入 main（2026-12-14，`4dcf2c873`），合入记录和与 Q3 的两处不同见[实施记录](../UNIFIED_PLUGIN_IMPLEMENTATION_zh.md) §8；P6 见 #819
- 日期：2026-12-08
- 基线：`main@433f93499`
- 关联：#351（插件迁移收尾：Pine 原生接入与旧插件协议退役）、#182（统一插件体系总议题）、
  #152（统一插件路径每次实时计算都清空增量基础，已并入 #351）、ADR-DATA-002 D6（D6e 等本 ADR）、
  [统一插件实施记录](../UNIFIED_PLUGIN_IMPLEMENTATION_zh.md)
- 不在本 ADR 内：新的插件能力；Pine 引擎和语言语义；Pyne（已退役，见 `AGENTS.md`）。

## 1. 背景

### 1.1 #351 已经做到哪里

[实施记录](../UNIFIED_PLUGIN_IMPLEMENTATION_zh.md) §5 的第 1–9 批都已合入（#475–#480 及之后的 Pine、Python、
可信扩展、市场包迁移）。产品里**执行**插件的只有统一生命周期 `app/plugin_lifecycle/`：

- Pine 和 Python 指标、策略走统一包（`unified-pine.json`、`unified-python.json`），
  调用经 `plugin_lifecycle/script_runtime.py` 的 `ScriptRuntimeHost`（`main.py:477`）。
- 可信扩展（主题、布局、startup 接管）走统一激活。
- 旧格式和旧安装记录留在用户磁盘上，产品只列出来并提示"需要更新"。

#351 剩下两件事没做：**删除旧体系**，和**只留一套生命周期**。

### 1.2 插件层现状

16 个 `backend/app/plugin_*` 包，约 75,600 行 Python。"产品里的状态"按 `main@433f93499`
读代码得出：谁在 `app/` 里 import 它，产品启动时会不会执行它。

| 包 | 行数 | 作用 | 产品里的状态 |
| --- | ---: | --- | --- |
| `plugin_lifecycle` | 4,129 | 统一包存储、激活、执行器、脚本运行时 | **在用**：唯一执行插件的 owner |
| `plugin_host` | 2,814 | 进程宿主、JSON-RPC 帧、监督、Windows Job | **在用**（统一执行器复用） |
| `plugin_security_v2` | 6,774 | 沙箱、授权、信任、原子存储、审计、管理会话 | **在用**（统一生命周期、数据来源凭据、只读账户等） |
| `plugin_core_v2` | 14,531 | Platform v2 组合根和 `/api/v2/plugins/*` | **部分在用**：目录、管理 API、市场桥接；v2 包不执行（见 §1.3） |
| `plugin_installer_v2` | 6,473 | v2 包校验、`platform-registry-v2.json` | 只读：列出旧安装、市场迁移 |
| `plugin_marketplace_v2` | 5,592 | 签名市场 | 默认关（环境变量），发布的 roots 为空；开启后只发统一包 |
| `plugin_platform` | 541 | v2 贡献管理器 | 只经 `plugin_core_v2`，v2 包不执行 |
| `plugin_gateway_v2` | 2,391 | 网络、文件、凭据网关 | **产品里够不着**（只服务 v2 包） |
| `plugin_market_v2` | 2,247 | 行情读取、图表层、图表上下文 | **产品里够不着**：`main.py:767` 把 `DataManagerConsumerPort` 绑给 Platform v2，统一生命周期不 import 它 |
| `plugin_provider_v2` | 1,663 | `symbol-provider`/`market-data-provider` 桥 | **产品里够不着**（D6a、D6b 只有测试能跑到） |
| `plugin_paper_v2` | 1,857 | Paper 交易桥（Phase 11A） | 默认关，且只服务 v2 包 |
| `plugin_live_v2` | 13,796 | 实盘 Broker 基础（Phase 11B WP-A～F） | 默认关。显式开启后，`CorePluginPlatform.start()` 会自己启动 Broker（宿主状态、审计导出），和有没有 v2 插件无关；插件接入部分只服务 v2 包。`app/` 里没有别处 import |
| `plugin_runtime_registry_v3` | 4,044 | 运行时制品供应 | 默认关（`RUNTIME_REGISTRY_ENABLED`） |
| `plugin_github_import_v3` | 3,285 | GitHub 评估和脚手架 | 只有 CLI 和测试用 |
| `plugin_runtime` | 4,570 | v1 脚本运行时：schema-1 包、`runtime-registry.json`、安装器、监督 | 运行时不再执行；产品只用 `errors.py` 和一个路径函数，**桌面构建**还用它的包构建和 wheel 检查（§1.4） |
| `plugin_compat_v1` | 885 | v1 运行时目录桥 | **死代码**：`app/` 里无人 import |

### 1.3 还有两套生命周期，其中一套在产品里关着

- **统一生命周期**（`plugin_lifecycle/store.py`）。清单 `candlescope.unified-plugin/1`，权限只接受空或
  `chart.compute/1`（`store.py:42`、`:284`）。实施记录说明"统一 restricted capability 授权尚未接通，非空声明拒绝"。
- **Platform v2 生命周期**（`plugin_core_v2` + `plugin_installer_v2` + `plugin_platform`）。它有 15 种贡献
  （`plugin_core_v2/contracts.py:22`）：command、settings、notification、event-subscriber、job、chart-layer/1–2、
  view、http-endpoint、symbol/market-data provider/1–2、account-provider、order-executor。
  **产品构建它时传 `allow_legacy_execution=False`**（`plugin_core_v2/bootstrap.py:197`）。结果：
  - `_refresh_static_state` 跳过所有 v2 包（`runtime.py:852`），`_add_live_plugin` 找不到包就返回，
    没有任何 v2 插件进程会启动；
  - v2 安装和启用请求返回 `PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED`（`api.py:109`、`:145`）；
  - 测试直接构造 `CorePluginPlatform`，默认 `allow_legacy_execution=True`，所以测试能跑通。

所以：**这 15 种 v2 能力在已发布的应用里，没有任何插件能用**。统一包能用的只有 command、
`chart.compute/1`、full-trust 入口和私有目录。ADR-DATA-002 的 D6a（provider/2 的序列身份）和 D6b（凭据、额度）
都做在 v2 provider 上，因此在产品里同样够不着，直到 provider 搬进统一生命周期（§3 P3）。

### 1.4 产品不再调用的旧代码

逐个模块用 AST 解析 import（相对 import 也算）统计 `backend/app`、`backend/tests`、`backend/scripts` 里的调用方，
再用 `git grep` 查 `packages/*/scripts`、`frontend/scripts`、`examples/` 和 workflow。产品运行时不再调用下面这些代码，
但有几处构建和测试还依赖它们，删之前要先换掉：

| 代码 | 现在谁用 | 说明 |
| --- | --- | --- |
| `app/plugin_compat_v1/` | 3 个测试、1 个脚本 | v1 目录桥 |
| `app/plugin_runtime/` 的 `installer`、`registry`、`service`、`supervisor`、`bootstrap`、`installer_cli` | `first_party_plugin_bootstrap.py`、测试；`prepare-desktop-plugins.py:291` 只在 `--qualification` 时用 `PluginInstaller` | v1 安装和启动线路 |
| `app/plugin_runtime/bundle.py` | **普通桌面构建**：`prepare-desktop-plugins.py:204`、`:253` 加载两个包的 `scripts/build_bundle.py`，它们在模块加载时 import `bundle`（`inspect_wheel`、`build_plugin_bundle`） | 直接删会让桌面打包在产出统一 Pine/Python 归档之前失败 |
| `plugin_runtime/bootstrap.py`、`registry.py` 用于 Pyne 回归 | `backend/tests/test_pyne_removal.py:16`、`:59`–`:68`（旧运行时自启动用例），`macos-desktop.yml`、`windows-desktop.yml` 都跑这个文件 | 回归要保留，但要改成测当前启动路径 |
| `plugin_runtime/registry.py`、`service.py` 用于 Pine 测试夹具 | `backend/tests/chart_calculation_browser_server.py:37`–`:38`（`browser-suites-python.yml` 启动它），它 import 的 `test_chart_calculation_transports.py` 和其中的 `test_runtime_owned_output.py` 也在模块加载时 import v1 运行时；`qualify_host_contracts.py` 直接收集 transports 测试 | 共享的 Pine 夹具要先改用 `ScriptRuntimeHost` |
| `app/plugin_runtime/errors.py` | `main.py:418`、`indicator/runtime_service.py:32`、`plugin_core_v2/api.py:28` | 产品只用 `PluginHostError`、`PluginRequestError` |
| `plugin_runtime/registry.py` 的 `default_runtime_registry_path` | `indicator/runtime_routes.py:178` | 只用来定位 `plugins/` 目录下的路由文件 |
| `app/first_party_plugin_bootstrap.py`、`app/official-plugin-releases.json` | 2 个测试、`pine-plugin-release.yml:40`、一个 phase0 脚本 | 桌面版改用统一归档后没有调用方 |
| `app/trusted_extensions/api.py`、`runtime.py` | 只有测试；`main.py` 没挂这个路由 | `store.py` 仍被 `plugin_lifecycle/legacy_extensions.py` 用来列出旧安装 |
| `frontend/desktop/trusted-extension-host.mjs` | 只有它自己的测试 | 桌面改用 `unified-entry-host.mjs` |
| 指标路由的 `legacy`、`shadow` 模式和 `legacy_languages` | `indicator/runtime_service.py` | 进程内适配器已删，产品构建时 `legacy_languages` 总是空（`runtime_service.py:972`、`:981`），这两个模式只剩"失败关闭"（`:177`） |

### 1.5 #152：每次实时计算都清空增量基础

`plugin_lifecycle/script_runtime.py:211` 用
`replace(request, bars_stream=None, bars_base=None, output_base=None)` 发送请求，并丢掉已存的输出。
Pine 的统一入口也一样清空（`packages/candlescope-plugin-pine-compat/src/candlescope_plugin_pine_compat/unified_entry.py:93`）。结果：整段输入窗口每次都发给 Pine，`native.result()` 整份渲染后作为快照
发回浏览器（`stream_indicator_payloads.py:877`），即使只变了最后一根。

## 2. 决定

1. **唯一的生命周期 owner 是 `plugin_lifecycle`。** Platform v2 的安装、注册、监督和执行全部退役。
   v2 里能复用的部分改成统一生命周期按激活身份授予的**能力服务**：进程宿主、沙箱、Grant Store、网关、
   provider 桥、行情端口、私有存储、市场签名。它们不再各自决定"哪个版本在运行"。
2. **先删产品不再调用的代码（§1.4），不改行为。** 用户磁盘上的旧文件、旧记录和历史 QA 证据全部保留；
   旧的可执行格式继续明确拒绝并提示更新，不转换、不静默执行。唯一保留的转换是现有的外观迁移：
   旧主题、布局这类纯数据，用户在插件中心点"审核外观迁移"（`/manage/unified/stage-appearance`）后重新打包，
   经审核再启用，旧文件不动。Pyne 拒绝的回归测试保留。
3. **能力只搬有消费者的。** 统一清单加 `contributions`，第一批只搬 provider（`symbol-provider/2` +
   `market-data-provider/2`，含 D6b 的凭据和额度），因为 D6e 等着它，而且 D6a/D6b 已经做好。
   其余 v2 能力见 Q1。
4. **#152 在统一脚本路径里修**：在托管调用之间保留有效的输入和输出基础，普通 forming 更新只发变化区间；
   修正、恢复、换激活身份时仍发快照。
5. **包结构最后整理**（Q3）。删除和合并做完后，剩下的包没有版本后缀，按职责放进一个父包。

## 3. 实施顺序

每步一个 PR，基于 `main`，先本地 Codex 审查再推送。P1、P2 互不依赖。下面列出的依赖来自读代码和四轮本地审查，
不是完整的切换清单；每步的 PR 开工时再完整查一遍调用方（含 `packages/`、`frontend/scripts/`、workflow 和测试夹具）。

| 步 | 内容 | 退出条件 |
| --- | --- | --- |
| P1 删除旧代码 | 先换掉依赖再删 §1.4 的代码和对应测试：桌面构建用到的 wheel 检查和 release lock 校验移到中立的构建 helper，两个包的 `build_bundle.py` 不再 import `plugin_runtime`；`--qualification` 的旧安装探针一起退役或改用统一执行器；`test_pyne_removal.py` 的旧运行时自启动用例改成：当前应用用一个登记了已退役 Pyne 运行时的配置启动，确认它不会被启动（`AGENTS.md` 要求的回归）；共享 Pine 测试夹具（`chart_calculation_browser_server.py`、`test_chart_calculation_transports.py`、`test_runtime_owned_output.py`）改用 `ScriptRuntimeHost`（这样 P2 的 WebSocket 检查也走产品路径）；`PluginHostError`、`PluginRequestError` 移到 `plugin_host/errors.py`；路由文件目录改用普通路径函数；`legacy`/`shadow` 路由在加载时就拒绝，并提示更新路由文件；`pine-plugin-release.yml` 和 phase0 脚本去掉对 bootstrap 的引用（先确认该 workflow 发布的是不是 schema-1 包，是就一起退役） | 产品行为不变：启动、Pine/Python 指标和策略、可信扩展列表、旧包"需更新"提示照旧；**普通桌面打包**（不带 `--qualification`）能产出统一 Pine 和 Python 归档；`pine-host-contracts.yml` 在四个平台上的 `qualify_host_contracts.py` 改为消费统一归档后仍通过（它现在用 `--qualification` 导出 wheel 并读旧 `manifest.json`）；两个桌面 workflow 里的 `test_pyne_removal.py` 通过；`browser-suites-python.yml` 通过；新增 import 边界测试，禁止 `app/`、构建脚本和包脚本再 import 已删模块 |
| P2 #152 | `ScriptRuntimeHost` 保留 `bars_base`/`output_base`，按激活身份和 output stream 失效；Pine 入口接受增量。Pine 对匹配的 `output_base` 会返回 `ok=True`、只有 `output_patch` 没有 `output`，而 `serialize_plugin_runtime_result()` 把缺 `output` 当成 `RUNTIME_EXECUTION_FAILED`：宿主要先把补丁应用到缓存的同一输出上再交给序列化；缓存的基础不在时改要快照。只有当前 sidecar 确认了 `barsRevision` 之后才发缩短的输入窗口：用户回滚到旧的统一 Pine 归档时，它的 `describe` 仍声称支持补丁，但它的入口会丢掉 `bars_base`，只收到尾部就会丢失均线这类指标需要的回看 | 长历史 `plot(close)` 的 forming 更新只发变化区间，用真实 WebSocket 验证第二次 forming 更新的响应；切激活、修正、恢复仍发快照；与全量结果逐点一致；回滚到旧 Pine 归档后结果仍正确 |
| P3 统一能力授权 + provider | 统一清单 `hostApiVersion: 2` 加 `contributions`，**同时继续接受 1**（SDK `unified/manifest.py:218` 现在只接受恰好等于 `MAX_API_VERSION` 的值，随包的 Pine/Python 归档和已签名的统一包都是 1）；Grant Store 绑定 `ActivationIdentity`；sidecar 执行器拿到能力句柄；`plugin_provider_v2`、网关凭据注入接到统一执行器；mock-fx-provider 改成统一包。停用或升级有打开中流的 provider 时，先拒绝新请求、让待处理的 `stream.close` 用旧凭据做完（有上限、可取消），再撤销旧激活：现在的桥就是先排空再注销凭据（`plugin_provider_v2/runtime.py:1117`–`:1157`），而统一运行时在注册表一变就认为旧激活无效（`plugin_lifecycle/runtime.py:96`–`:124`） | 产品里能安装并运行一个统一 provider 包，序列身份、凭据、额度和 D6a/D6b 测试一致；停用、升级时撤销句柄；升级后原有的 v1 包（含随包 Pine/Python）照常加载 |
| P4 退役 Platform v2 生命周期 | `plugin_core_v2` 不再构建 v2 安装器、注册表和监督；删 `allow_legacy_execution` 分支和只服务 v2 包的代码（按 Q1、Q2 的决定）；旧 v2 记录按 Q4 处理。**同一个 PR 里**改插件中心前端：`usePluginPlatformRuntime.ts:225`–`:229`、`:265`–`:276` 同时取 `/catalog` 和 `/ui/snapshot`，任一失败就清空目录，所以下线或改动这两个路由前要先改调用方。市场迁移回滚现在靠 v2 安装器核对前任的激活、授权摘要和归档（`plugin_marketplace_v2/service.py:905`–`:946`），换成一个只读的前任读取器。它同时服务**首次迁移**：`prepare()` 经 `_legacy_review()` 读前任的激活和发布者授权，确认时 `export_marketplace_data()` 复制设置和私有文件，这些也不能再依赖 v2 安装器。`windows-unified-plugin.yml:115`–`:128` 用打包后端跑 `seed_marketplace.py`，它构造 `CorePluginPlatform` 并用 `platform.installer.install()` 造前任：改成用固定版本的前任构建造种子，或使用它留下的夹具，历史 QA 证据不动。前任读取现在并不只读：`capture_activation_state()` 会先恢复挂起的激活/授权事务（`plugin_installer_v2/installer.py:2617`–`:2637`），新读取器要么给出同样恢复后的一致视图，要么遇到中断的事务时停下并说明怎么恢复，不能把签名的后继当成全新安装、跳过设置和私有文件。全新市场安装（没有 v2 记录）也读 `self.installer.host_version`（`service.py:2190`–`:2214`），改为直接传宿主兼容信息。`plugin_platform_v2_management_guard` 现在由 v2 bootstrap 提供（`main.py:498`–`:528`），数据来源和只读账户设置靠它鉴权（`data_sources/api.py:29`–`:35`、`readonly_accounts/api.py:22`–`:27`），要改成独立于 Platform v2 构建 | 只有一个 owner 写"当前启用版本"；设置 → 插件能正常打开、不报加载错误；去掉 v2 执行生命周期后，从一个已有 v2 安装的配置端到端迁移（设置和私有文件带过去，含中断事务的情形），再回滚，全新市场安装也能暂存；设置里的数据来源和只读账户照常可用；`test_platform_marketplace_migration.py` 和 Windows 安装版验收都通过 |
| P5 包结构 | 按 Q3 整理成一个父包，机械移动（同 #784 的做法：逐行核对、懒加载相对 import 守卫）；同一个 PR 里更新 workflow 的路径过滤（`unified-plugin-contract.yml`、`windows-unified-plugin.yml` 等现在匹配 `backend/app/plugin_lifecycle/**` 这类旧路径） | 只改位置；import 边界和架构测试通过；改动新路径下的文件能触发原来那些 workflow |
| P6 收尾 | README、实施记录、#351/#182 勾选项（公开 issue 的改动先列给用户）；macOS 和 Windows 安装版验收按 #351 的规则分别记录 | #351 的关闭条件逐条有证据 |

**和多资产会话的顺序**（2026-12-08 已约定）：D6c、D6d 不碰插件层，可以和 P1–P5 并行；
D6e 改 provider 契约和 SDK `platform_v2`，等 P3 合入后再做，并直接做在统一 provider 上。
P3、P5 移动 `plugin_provider_v2` 或 SDK `platform_v2` 之前，先把带路径的计划发给多资产会话。

## 4. 约束

- 不删、不改写用户数据：`plugin-platform-v2/`、`plugins/runtime-registry.json`、`trusted-extensions-v1/`、
  旧归档和私有目录都留在原处。
- 旧的可执行格式一律明确拒绝并说明怎么更新，不自动迁移成别的语言或别的包格式。
  纯数据的外观迁移照旧由用户审核后进行。
- 安全边界不降级：loopback、Origin、CSRF、用户操作头、Grant Store、AppContainer 隔离、凭据不出网关。
- 历史 QA 和证据文件不为了"零匹配"而改动。
- 每步按 #351 的规则记录源码 SHA、包摘要、运行时版本、平台；源码测试不代替安装版验收。

## 5. 风险

- **P3 是新功能，不是删除。** 统一授权要覆盖撤销、升级和迟到结果，Windows AppContainer 下的 provider
  需要单独验收。
- **P1 碰到构建链。** 桌面打包和两个桌面 workflow 依赖旧模块，P1 必须在本地跑一次普通桌面打包。
- **P4 改的是用户能看到的插件中心。** 前端调用、旧 v2 安装的显示和市场迁移的回滚路径要一起保住（Q4）。
- **P5 改动面大**：105 个测试文件和 28 个脚本 import 插件包。只移动不改逻辑，单独一个 PR，用守卫测试兜底。

## 6. 用户的决定（2026-12-08：全部按提议）

- **Q1 哪些 v2 能力搬进统一生命周期？** 提议：P3 只搬 provider。command 统一包已经有；chart-layer、
  market 读取、settings、notification、event-subscriber、job、view、http-endpoint 现在产品里没人能用，
  P4 删掉，以后有具体需求再按统一授权重新做。备选：全部搬，工作量大约翻倍。
- **Q2 Paper 和实盘 Broker 基础**（`plugin_paper_v2` 1,857 行、`plugin_live_v2` 13,796 行），默认关。
  要分开看两部分：插件接入（只服务 v2 包，产品里够不着）和宿主自己的 Broker 功能（Windows 上显式开启后，
  即使没有 v2 插件也会启动，提供状态和审计导出）。发布版默认不开，但开过的安装会受影响。
  提议：P4 删插件接入部分；宿主 Broker 功能也退役，开过的安装在启动时得到明确提示，
  Broker 状态和审计文件留在磁盘上，设计和证据文档保留，git 历史可找回。
  备选：插件接入删掉，宿主 Broker 功能冻结保留。
- **Q3 包结构**。提议：P5 合并成 `app/plugins/`，子包 `host`、`security`、`lifecycle`、`capabilities`
  （网关、provider、行情端口）、`marketplace`（含 GitHub 导入 CLI）、`runtimes`（运行时供应）、`api`，
  去掉 v2/v3 后缀。备选：不改结构，只删除和合并 owner。
- **Q4 旧 v2 安装记录**。提议：插件中心继续只读列出并提示"需要更新"，保留市场迁移的回滚路径
  （用只读前任校验器，见 P4），不删文件。备选：不再列出（文件仍保留），这样也就不再提供迁移回滚。
- **Q5 GitHub 导入 CLI 的 build 命令**。`backend/scripts/candlescope_plugin.py` 的 `v3 build` 调用
  `plugin_github_import_v3/build.py`，产出的是 Platform v2 包，统一安装器装不了。提议：P4 之前把 build 改成产出统一包；
  脚手架同时改成统一入口协议：现在生成的 Python sidecar 跑 `serve_platform_plugin()`（`plugin_github_import_v3/scaffold.py:369`–`:381`），而统一执行器要求 `candlescope.unified-entry/1` 的激活确认（`plugin_lifecycle/executors.py:279`–`:299`），旧脚手架的输入明确拒绝并提示更新。备选：退役 build 命令，只留评估，脚手架同样要改或退役。
