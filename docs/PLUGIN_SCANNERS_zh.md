# P7 指标扫描与历史对比

[公共扩展总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [#1050](https://github.com/helenananaa/CandleScope/issues/1050) · [SDK 契约](../packages/candlescope-plugin-sdk/docs/scanners.md) · [受限 TypeScript 入口](adr/ADR-PLUGIN-004-restricted-typescript.md)

用一个已发布的指标比较多个资产。实时扫描回答哪些资产在同一截止时刻达到阈值。历史对比回答在两个指定时刻分别能知道多少。扫描读取指标数值，列表和趋势图由宿主绘制。进入窗口、切换资产或恢复上次选项不会发起取数。

## 先试两个样例

[Activity scan](../examples/unified-plugins/activity-scan) 提供 Python 和 TypeScript 两个独立实现。它们共用六个资产、分数字段 `score`、单位 `pts`、实时输入和历史发布记录。数据为合成样例，无需账户、API 密钥或付费额度。`binance/spot` 在这里仅用于映射到图表品种。榜单里的分数和变化均不代表币价、收益或真实市场数据。

1. 用本分支的配套程序进入[发布者预览](PLUGIN_LOCAL_PUBLISHERS_zh.md)，在「设置 → 插件与扩展 → 安装插件」选择一个签名包。按可信渠道提供的完整 `hybrid1:…` 指纹核对发布者、插件 ID 和授权范围，再批准本版本。两个样例可独立安装。
2. 从「我的插件 → 指标扫描 · Activity leaders」进入，也可以在「策略研究」选择「指标扫描」。窗口顶部显示扫描名称、插件 ID、版本及入口运行时。安装多个样例后可以在这里切换。
3. 选择「实时」，保留全部资产、`≥` 和 `50`，点「运行扫描」。点「命中」仅显示满足条件的行，点数值表头反转排序。点资产名展开观测时间和修订详情。取消、关闭或更改条件都会丢弃这次运行的旧响应。
4. 选择「历史对比」，展开「发布与修订记录」。核对原始档案、发布依据、每个资产的覆盖区间和许可。输入从独立可信渠道取得的 64 位档案 SHA-256，点「本次启用期间信任此档案」。在默认区间再次运行。相同文件随不同包分发时仍须分别批准。
5. 点资产名查看原始事件时间、首次可见时间、修订号、17 个样本和资产快照摘要。展开「核验记录」查看包、档案和本次结果摘要。撤销档案信任后旧结果清除，再次运行须重新核对。插件启停、重启或恢复旧版本同样不会恢复历史授权。

本仓库示例 `releases.json` 的 SHA-256 为 `8cfd53d18f19b3a45c2757a4e442ead40fc7431097e7ed7c38bea1107afa5d1e`。这仅用于核对本例，不能据此信任其他来源。若自行编辑数据，脚手架原始摘要不再适用。

### 核对结果

下表使用默认条件。历史区间为 2025-01-03 09:00 至 2025-01-19 09:00 UTC，两端都包含。命中看期末的原始值。变化等于期末减期初，单位保持 `pts`。

| 资产 | 实时 | 历史期初 | 历史期末 | 变化 |
| --- | ---: | ---: | ---: | ---: |
| BTC | 72 | 60 | 76 | +16 |
| ETH | 54 | 32 | 59 | +27 |
| SOL | 87 | 63 | 37 | −26 |
| ADA | 0 | 19 | 0 | −19 |
| DOT | 缺值 | 25 | 缺值 | — |
| BNB | 23 | 32 | 已撤回 | — |

实时命中从高到低是 SOL、BTC、ETH，历史期末命中 BTC、ETH。试着把条件改成 `≤ 0`，ADA 会命中，缺值和撤回不会命中。升降序切换时无数值的行都留在最后。

把历史终点移动到 2025-01-10，可以验证两个不同的可见性依据。

| 终点（UTC） | BTC | ETH | 原因 |
| --- | ---: | ---: | --- |
| 08:29:59.999 | 60 | 32 | 尚未发布修订 |
| 08:30:00.000 | 54 | 32 | BTC 根据公开发布时刻选中第二版 |
| 08:31:00.000 | 54 | 48 | ETH 还须等到档案的首次观测时刻 |
| 再退回 08:29:59.999 | 60 | 32 | 重新查询早期切点，后来的修订不会倒灌 |

## 支持矩阵

本表区分作者语言、运行时及宿主计算。历史比较全部由同一宿主在已批准的固定快照内完成，执行入口收不到历史查询或未来样本。

| 平台与来源 | 实时扫描 | 历史对比 | 状态和边界 |
| --- | --- | --- | --- |
| Windows x64，受限 Python `python-module` | 支持 | 本包有档案且已批准时支持 | 已通过签名包、AppContainer 和桌面预览。外部 HTTPS 与凭据另走 [P1 授权](PLUGIN_LIVE_STUDIES_zh.md)。本次演示只用合成数据 |
| Windows x64，受限 TypeScript `node-module` | 支持 | 同上 | `.mts` 样例已在 AppContainer 和桌面预览验证。只支持单个零权限的公开序列入口及可选数据文件。`.mjs` 允许准入，本次未单独做桌面样例。拒绝市场安装 |
| Windows x64，声明式 `data` 入口使用 [P6 导入](PLUGIN_SERVICES_MARKET_zh.md) | 仅在双方有效、共享获批时支持 | 不支持 | 已验证后端真实安装与授权。消费方不需要额外进程。只能用指定字段、单位、市场映射和资产。已有 Funding board 不会自动新增扫描入口 |
| macOS、Linux | 暂未提供本配置所需的受限执行 | 无本次宿主验收 | SDK 测试可独立运行。当前受限进程隔离仅覆盖 Windows。不能据此宣称可安装运行 |
| Windows 其他架构 | 本次未验收 | 本次未验收 | 当前 Node 二进制资格限定 x64 |
| Java、WASM、其他原生运行时 | 无 P7 资格声明 | 无 P7 资格声明 | 保留各自原有边界。Pine 和 Python 脚本引擎未变成通用扫描执行器 |

**分发边界。** 独立作者使用专用预览和本机授权。P6 市场已有的受限 Python 或声明式包仍须满足该渠道的权限、命令、索引和撤销规则。测试市场只在单独的临时验收构建加入公钥。交付预览没有加入该测试市场。没有发布在线索引、安装包或新版 SDK。

**当前不支持**对统计期末估算、任意收盘价计算、任意指定交易对或跨入口数据直接扫描。扫描器不接受运行脚本、回放会话、委托或账户操作。原始指标在其他模式下的资格仍按 [P4 规则](PLUGIN_RELEASE_HISTORY_zh.md)判定。[P8 练习扩展](PLUGIN_PRACTICE_zh.md)单独授权，扫描结果不能提交交易。

## 运行规则与故障处理

- **明确范围。** `scanner/1` 绑定同包、同入口的 `indicator/1` 字段投影。来源是 `published` 的 `series-provider/1` 或获得授权的单字段导入。允许 1–24 个已声明且不重复的资产。用户可选子集，设置 `>`、`≥`、`<`、`≤` 及同单位有限阈值。一个资产的多个市场别名共用一份读取。未知字段、越界资产或自带快照 ID 的请求被拒绝。
- **实时。** 宿主在开始读取前固定 UTC 截止时刻。本轮取数期间才发布的数据，在下一次扫描中才有资格参与比较。若命中来源缓存，实际观测时间可以早于扫描时刻。真实提供方可能计费。每个资产沿用原有缓存、在途请求合并和凭据版本控制，不会因排序、筛选、折叠或展开重复读取。
- **历史。** 使用 UTC 毫秒，终点不晚于当前时间，跨度至少 16 毫秒。在两个端点及中间 15 个等距切点分别查询。不能整除时向下取整到毫秒。每个切点选择已可见的最新事件和该事件的最新修订。按观测时间的档案取发布与观测两者中的较晚时刻。旧事件的迟到修订不能覆盖新事件。数据年龄达到 `maxAgeMs` 即过期。图形仅表达采样点，期间内发生又恢复的事件可能没有落在采样点上。
- **并发和取消。** 宿主最多同时执行 4 次扫描，每个入口实例同时 1 次，每次最多 2 个取数任务。单次来源调用限时 8 秒，整次扫描限时 24 秒。关闭窗口或取消时释放本次等待，共用同一次读取的其他消费者仍可继续。服务撤销或凭据、包、实例变化会使旧请求失效。出现忙碌提示后等待原任务完成再试。
- **区分状态。** 缺值表示已有记录但该字段为空。未发布表示截止时刻尚无可用版本。已撤回、过期或档案未覆盖整段时分别显示原因。来源失败只影响对应的行。遇到限流、缺密钥或认证失败，停止发起新请求，已发出的请求可以结束。其余行标成未请求。确认额度、凭据或授权状态后由用户重新运行。
- **保存与复核。** 桌面宿主按扫描器、字段和单位记住最近成功运行的筛选条件，最多 24 组且不超过 64 KiB。P5 面板引用与其分开保存。偏好中不保存结果、授权、凭据或自动运行命令。历史摘要覆盖包、规则、按请求顺序排列的行、档案和计算版本。重新确认相同档案并使用原包与相同参数，可复核相同结果。升级和跨语言实现的包身份不同，比较时核对行值、时点、状态和修订。相同摘要不能替代激活授权。

## 作者入口

在仓库根目录使用装有后端依赖的 Python 执行 `python backend/scripts/unified_plugin.py scan-support`，检查当前平台、隔离支持和 Node 二进制。命令不运行插件。标准宿主使用系统指定位置或部署者设置的 `CANDLESCOPE_PLUGIN_NODE_EXECUTABLE`，只接受 [ADR-PLUGIN-004](adr/ADR-PLUGIN-004-restricted-typescript.md) 定义的已核验文件。无法核验时不能执行 TypeScript 入口，Python 样例仍可单独使用。

[作者指南](../packages/candlescope-plugin-sdk/docs/scanners.md)给出两条脚手架命令、签名、核对和请求格式。使用 `activity-scan` 或 `activity-scan-ts` 模板。自 [#1063](PLUGIN_COMPOSITION_zh.md) 起可用 `shared-releases-ts` 演练公开字段导出，跨包扫描仍需按许可核对用途和历史档案。TypeScript 脚手架会附带 `candlescope.mts`，无需全局安装开发 SDK。发布时保留签名密钥在包外。新增声明和更换运行时都应作为新版本交付。旧宿主会拒绝未知贡献，旧插件未声明 `scanner/1` 时保持原行为。

- [清单与跨引用校验](../packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/unified/scanners.py)和 [JSON Schema](../packages/candlescope-plugin-sdk/schemas/scanner-1.json)共同说明声明格式。
- [宿主扫描器](../backend/app/plugins/capabilities/series/scanners.py)复用现有来源、授权与时间索引。扫描器本身不产生额外调用句柄或独立注册表。
- [产品对话框](../frontend/src/features/plugins/ScanDialog.tsx)和[响应检查](../frontend/src/features/plugins/scanModel.ts)校验实例、单位、资产顺序、匹配状态和档案引用。窗口不会在来源失效时自动改选其他发布者。

## 2027-01-01 验收记录

### 环境和制品

产品提交 `2ce13113da49a866e2fce01ac9e8b6a93fe1531d`，基线是 P6 的 `6f12649828238eb11a50a5b5b15bca2dec961dd8`。应用版本仍为 1.2.0。使用 Windows 11 x64、Python 3.12.16、Node.js 24.22.3、Chrome 159 和 Electron 43.3.0。桌面端用 Playwright Core 1.56.1 操作实际插件中心和策略研究窗口。

| 本次 Windows 制品 | SHA-256 |
| --- | --- |
| `CandleScope.exe` | `2e09d3e2d9436a0aa99e432f5bd4efd79278aa35992d26eecdb9c75e4ef34f41` |
| `resources/app.asar` | `ddf14c6e7320d7dfd010c1a069f2e3e3376c671cba47fc741a3dbf850fdfeb97` |
| 预览构建的 `official-plugin-trust.json` | `62e781a861d4ef4fda14f44594bbc4ccd83cbe1a55c5fd1a15650d62a59fde60` |
| `node.exe`，93,944,648 字节 | `86fc4785327db5f5c7558dc6156c543b433c313e813a222e088086222ab4afa6` |
| `example.activity-scan` 0.1.0，Python | `8e5c2e4cb981f8568ca8f7445bf99fa68118cc80445274c6b7a5c3e0ed60f2b6` |
| `example.activity-scan-ts` 0.1.0，TypeScript | `efb73f97b65b282a14903f11678d76d06eb7fa4e191d2b862ff31f1832682ca3` |

以上包由本机不同演示身份分别完成 Ed25519 和 ML-DSA-65 双签名。重新生成作者密钥或改变签名会改变包摘要。未在仓库提交私钥、授权收据或运行时二进制。预览构建用既有预览发布者流程核验两个内置运行包。P7 最终目录使用同机已核验的独立 Node 副本，常规产品打包仍未内置 Node 发行版。

### 分层检查

| 层次 | 实际结果 |
| --- | --- |
| 作者和契约 | SDK 414 项通过。JSON Schema 2020-12 验证了示例与拒绝条件。Python 和 TypeScript 处理相同的激活、读取、错误代次、停用和关闭请求。单测还验证 TypeScript 拒绝额外权限、未绑定资产和超量并发。两套脚手架、离线签名核验与 TypeScript 严格类型检查通过 |
| 后端源码 | 49 个文件，883 项通过，5 项因本机测试账户无法创建符号链接跳过，8 条警告，耗时 25 分 05 秒。覆盖签名安装、Pine 和 Python 运行包、授权与撤销、服务共享和 [P7 集成](../backend/tests/test_extension_scanners.py)。另跑 4 项可移植调度和预检测试全部通过。两组按唯一用例合计 887 项通过 |
| Chrome | 5 个真实浏览器场景通过，退出后无残留 Worker。扫描首轮用时 73 ms，连续 20 轮共 1283 ms。总计 22 次扫描含 1 次被刻意延迟的响应，切换资产将其取消。缓存期内底层只有 6 次读取。32 次就地排序未新增读取。连续扫描前、后和停用后的 JS 堆采样分别为 8,701,706、9,299,376、9,358,124 字节。以上是短时观测，未做长时间泄漏评估 |
| 前端 | 6313 项功能测试和 1 项独立性能测试通过。另有一项 POSIX 重定位测试跳过。TypeScript、变更文件 ESLint、插件边界、架构、样式、CSS 分层、30 种语言检查与生产构建通过 |
| 桌面单元测试 | 171 项通过，Windows 上跳过 1 项 POSIX 进程组测试。覆盖宿主分别保存面板和扫描偏好、UTF-8 长度上限、关闭刷盘和重新读取 |
| P7 Windows 解包程序 | 两次独立配置各 8 步通过。最终目录中 TypeScript 首次实时 6 资产 `390 ms`，首次历史对比 `57 ms`，含按钮操作和界面渲染。整个验收发起 3 次实时扫描和 6 次历史比较，未单独调用 `/extensions/read`。未授权、只打开、排序、筛选、重启都未自动执行扫描。两包移除后核验系统凭据库无演示授权 |
| 既有桌面入口 | 同一交付预览中 P3 本机发布者 13 步、P4 历史与策略 8 步、P5 面板与事件 9 步通过。P5 重启恢复视图而不恢复取数。P6 用同一产品提交和单独预置的离线演示市场公钥验证 9 步，包含导入、暂停、重启、版本替换、撤销。6 个单元、8 次读取、0 次远端市场请求。P6 临时构建的 `app.asar` 与预览相同，宿主策略 SHA-256 为 `ae86e0cfba925c9fa91a342bd2f15c8f7cf3bd3675c99658a5a38f3d527ab684` |

[可移植调度测试](../backend/tests/test_extension_scanner_limits.py)还覆盖 24 资产、4 个入口同时扫描、拒绝第 5 个请求、取消时保留其他订阅读取、HTTP 断开后释放任务，以及缓存命中后的可见性与到期边界。两个 P7 测试模块已加入后端插件阶段，本地按该清单可收集 23 个模块的 521 个测试用例，收集数量不计入通过数。未在远程 CI 执行。

使用上表 TypeScript 包及默认历史区间首次计算、回退终点后恢复、切到策略研究重新计算，均得到 `sha256:07ec794ab76f02bd8c5fd48d5633a3301871ffb853429386b82bc6b3942a6e7a`。改动包、资产顺序或阈值后不能复用该摘要。安装后跨语言行值和状态一致。超限批次、重复修订、发布时间早于事件、意外字段均在对应资产上拒绝，其他有效资产仍能返回。切换版本后旧请求失效，回滚到原包并重新授权可重现原历史结果。

**适用范围。** 单机时间只记录这次样例开销。未测试在线供应商的配额、网络时延或大量连续刷新。未发布应用、插件或市场，未做 Windows 安装版、Windows 代码签名、macOS 或 Linux 的桌面验收。这里的证据不代替 [#819](https://github.com/helenananaa/CandleScope/issues/819) 或 [#906](https://github.com/helenananaa/CandleScope/issues/906)。

### 重复验证

1. 在 `packages/candlescope-plugin-sdk` 跑 SDK 测试。[共用消息样例](../packages/candlescope-plugin-sdk/tests/test_unified_scanner_adapters.py)需要 Node 24 或更新版本运行受信任的仓库测试代码。这里检查 JSONL 契约，宿主实际准入仍限定上述摘要。
2. 在 `backend` 运行 [扫描集成测试](../backend/tests/test_extension_scanners.py)和[独立作者测试](../backend/tests/test_local_publishers.py)。Windows 机器要提供符合摘要的 Node 及 AppContainer。运行[浏览器测试](../backend/tests/test_public_studies_browser.py)还需要 Chrome、前端依赖并在本次测试中设置 `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1`。核对跳过的项目。源码环境中多次启停 Python 进程的用例较慢，本次统一扩展升级、回滚与重启测试用时 141 秒。该时间包含多次隔离环境准备和释放。
3. 在 `frontend` 用 `npm test`、`npm run test:desktop`、`npm run typecheck` 和 `npm run check:plugins` 做回归。运行以下命令实测同一提交的解包版，将环境中的各参数指向匹配的应用、后端 Python、Playwright Core 模块和本次专用的空白输出路径。脚本用新配置和临时签名材料完成[真实桌面步骤](../frontend/scripts/desktop-scanners.mjs)。只保留需要的公开包、报告与截图。

```powershell
node scripts/desktop-publisher-smoke.mjs --scanners --executable $application --python $python --playwright-module $playwright --out $newOutputDirectory
```
