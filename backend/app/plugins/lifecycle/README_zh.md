# 统一插件宿主

公共扩展的事件档案和多面板使用同一包的激活、审批及撤销记录。参阅 [P5 接入与验证](../../../../docs/PLUGIN_PRESENTATIONS_zh.md)。

[P6 服务与签名市场](../../../../docs/PLUGIN_SERVICES_MARKET_zh.md)沿用同一注册表。强制依赖和匹配的可选服务引用一起检查循环。共享仅存在于两个当前实例之间，读取前后都要核对安装、市场和凭据。撤销时仅取消相应读者。

共同 owner 保存唯一的包期望配置，执行器消费同一份验证后的计划。
默认存储位于既有平台 root 的 `unified/`；可用
`CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT` 改平台 root。live/offline 均接入。
本指南覆盖 #349 的执行器和 #350 的可信接管。这是产品里唯一的插件生命周期：Pine、Python 指标、
可信扩展和市场包都经它安装和启停，v1 脚本运行时和 Platform v2 生命周期已按
[ADR-PLUGIN-001](../../../../docs/adr/ADR-PLUGIN-001-one-plugin-lifecycle.md) 删除。

## 构建与使用

安装和运行要求 Ed25519 与 ML-DSA-65 双签名。默认配置要求宿主按插件 ID 和信任级别授权。
[独立发布者预览](../../../../docs/PLUGIN_LOCAL_PUBLISHERS_zh.md)允许在隔离配置中按受限包审批，使用同一注册表、事务日志与执行器。
参阅[签名工具、密钥轮换和迁移步骤](../../../../docs/plugin-signing_zh.md)。下方命令构建和检查
候选包。要生成可安装包，使用文档中的签名和公钥登记流程。

```sh
python backend/scripts/unified_plugin.py build examples/unified-plugins/workbench /tmp/workbench.cspkg
python backend/scripts/unified_plugin.py inspect /tmp/workbench.cspkg
```

在有可信本地管理会话的应用插件中心导入已签名并通过宿主验证的包，核对完整摘要、版本和信任模式，
勾选批准后启用。支持停用、卸载、选择保留历史摘要进行升级或回滚；每次激活使用新 generation。
回滚不回滚用户数据。`private/<plugin-id>/` 与插件产生或修改的运行文件均予保留，
清理只移除仍与校验清单一致的执行文件。

CLI 的 `activate --root ...` 只提交隔离存储的期望配置，没有内置执行器。
元数据 inspector 也不验证完整归档或运行资格；不要把其回执当成应用实际状态。

## 入口契约

所有入口共用 `ActivationIdentity`（pluginId/version/packageSha256/generation），
每个入口实例另有随机 instanceId。依赖先启动、逆序停止；部分启动失败撤销同包其他入口，
未完成核心启动的输出不会对外发布。旧实例的调用、延迟结果、资源票据与状态报告会被拒绝。

| kind | 当前执行方式 | 生命周期接口 |
| --- | --- | --- |
| backend | 独立 Python 模块 namespace，full-trust | 必须 `activate(ctx)`；可返回清理函数；可选 `invoke(ctx, input)`、`deactivate(ctx)` |
| frontend | 当前窗口 ESM，full-trust | `activate(ctx)`，返回清理函数或用 `ctx.track`；可选无参 `deactivate()`；沿用受撤销检查的 UI/commands/events/services SDK |
| desktop | Electron 主进程 ESM，full-trust | 同 JS hook；ctx 含 electron/host、包身份、入口/实例、root/storage、track |
| sidecar | 既有进程监督与 JSON-RPC 传输，新统一协议 | 下述 activate/invoke；停止由宿主管理进程树 |
| sandbox-view | 唯一 opaque iframe 网关 | sandbox allow-scripts、无 same-origin、无宿主 SDK；资源可撤销；挂载前 ready，加载后 running |
| data | 有界 JSON 校验与读取 | ready。主题与布局可在可信扩展页选择 |

Python ctx 暴露 app、identity、entry_id、root、storage、ensure_current、publish、track、task。
`task` 的未处理异常会使包失败；track 资源逆序清理。
JS 插件应使用 SDK-owned 资源或显式 track；原始宿主能力仍属于完全信任应用代码。
异步加载/调用/清理有等待上限，超时撤销采用资格，迟到的清理函数仍会被调用。
同步阻塞或任意全信任副作用不能在进程内强制隔离或保证卸载，因此宿主代码变更需要重启。

sidecar 使用 `candlescope.unified-entry/1`，不是旧脚本协议或旧平台握手的别名。
JSONL 帧沿用 JSON-RPC id/generation；`activate` 参数含 protocol、identity（含 entryId/
instanceId）、storage，响应须精确回显 `{protocol, identity}`；`invoke` 参数另含 input。
stdout 只输出协议，日志写 stderr。示例 `workbench/worker.py` 可直接参考。

Python 模块与 Node 模块、Java JAR、native executable、wasmtime 的启动接线均存在。
受限 sidecar 必须通过对应平台的隔离检查，失败时拒绝启动。[P7 的 TypeScript 序列入口](../../../../docs/adr/ADR-PLUGIN-004-restricted-typescript.md)
使用单独核验的 Windows x64 Node 副本、AppContainer 和零权限配置，与桌面 ESM 权限分开。
解释器来源、版本和清理见 [restricted_node.py](restricted_node.py)。其他执行资格见[支持矩阵](../../../../docs/PLUGIN_SCANNERS_zh.md)。
受限本地包只接受已接通的宿主能力。市场包沿用单独的审核范围。

## 能力与 provider（hostApiVersion 2）

除交易所品种和行情外，统一宿主支持 [`series-provider/1` 和 `indicator/1`](../../../../docs/PLUGIN_LIVE_STUDIES_zh.md)。
前者在受控网关下获取外部数值，后者把字段投影为实时副图或使用明确授权的收盘价窗口。
只有计算入口能接收该窗口，`indicator.input/1` 不生成可转借的网络或密钥句柄。
已公布的外部数值可以用于本地收盘警报。回放和离线策略另需核对公开发布档案，见 [P4 时间与权限契约](../../../../docs/PLUGIN_RELEASE_HISTORY_zh.md)。
`scanner/1` 由宿主消费同入口的字段投影。实时可用本包序列或已批准的导入，历史仅用本包 P4 快照。

`capabilities.py`：版本 2 sidecar 入口的能力句柄（`network.connect`、`secrets.use`），
只在它的贡献调用期间、只在铸造它的激活仍运行时有效，运行期间续期；HTTPS 和 key
注入用 `capabilities/gateway`。`providers.py`：按 `capabilities/provider/contract.py` 校验 provider
贡献，交给 `PluginProviderRuntime`；`_stop_package` 先排空 provider（其他调用的
`host.call` 被取消，`stream.close` 仍可用旧句柄），再停入口。详见 `docs/UNIFIED_PLUGIN_IMPLEMENTATION_zh.md` §1。

## 练习账户和逐笔演练

[P8](../../../../docs/PLUGIN_PRACTICE_zh.md) 复用本机发布者的安装、停用与撤销。账户卡和交易模板只登记在纯数据入口。
宿主在 [PracticeDesk](../capabilities/practice/desk.py) 中复核可用实例与短期授权，按区段读取。普通练习账户始终只读。
桌面主进程另行确认后，[演练账本](../../trading_accounts/rehearsal.py) 才能在一笔事务内写入原生成交和审计。
停止入口不依赖插件元数据。停用会清除对应的临时授权，重启时待确认提案失效，保留已提交回执。
不得从通用命令、`host.call`、交易所行情 provider、扫描或脚本运行时导出确认接口。

## 统一命令

清单可选的 `commands` 最多声明 16 项。每项有包内唯一的 `id`、显示用的 `title` 和同包 backend 或 sidecar 的 `entryId`，可附一个有界的 `exampleInput` JSON 对象供命令面板编辑。

可信桌面会话从 `GET /api/v2/plugins/manage/unified/commands` 发现已运行的命令。调用 `POST /api/v2/plugins/manage/unified/commands/invoke` 时必须有用户操作头，并提交 `pluginId`、`commandId`、`identity`、`instanceId` 和 JSON 对象 `input`。所有者从清单决定执行入口，并复核包版本、摘要、激活代次和实例。停用或升级会撤销旧调用，sidecar 返回的 JSON-RPC 无效参数错误会显示给用户，入口仍可继续接收有效请求。

## 图表计算

统一前端入口通过 `ctx.charts.list()` 获取当前文档的图表身份。按选中的 scope 调用
`ctx.charts.invoke(scope, entryId, input)`，可将该图表的已揭示窗口交给同一激活的
后端或 sidecar。宿主可以通过同一管理入口显式选择执行实例；这要求现有可信管理会话，
且图表必须属于该窗口会话。受限 iframe 没有这些宿主句柄。该入口不增加任意历史查询权限。

`candlescope.unified-chart/1` scope 绑定文档、图表、图表实例、模式、运行、轨道、
序列、品种、粒度、数据修订和 `visibleThroughMs`。实时模式无运行和轨道，回放模式必填。
宿主从各图实际使用的行情投影读取最多 256 根 K 线，同时传 `openTimeMs`、已知截至时间
`observedThroughMs` 和 `closed`，禁止包含超出可见边界的行。回放形成中的最后一根
只能使用当前投影已经揭示的数据。切图、改数据版本、回退或关闭后撤销在途结果。
延迟调用方如要稍后采用回执，应再次调用 `ctx.charts.isCurrent(receipt.scope)`。

后端入口 `compute_chart(ctx, {scope, bars, input})` 和 sidecar 的 `chart.compute` 都返回
`{points: [{timeMs, value}]}`。返回点的时间必须是同次请求中的 K 线开盘时间。
后端计算不得将结果通过通用 `ctx.publish` 发布。图表调用返回活跃执行实例、包身份和
原 scope，调用方只采用身份仍然匹配的回执。示例见 workbench 的 `chart-probe`
命令和 Python worker。

## 桌面内置脚本指标

桌面包从锁定的 Pine 引擎、Python 指标执行器和 SDK 构建统一归档。随包的
`unified-pine.json` 和 `unified-python.json` 声明归档名称、摘要和字节数。
首次启动登记内置脚本运行时。之后每个桌面版本把应用自己选定的那一份换成随包版本；
用户停用时换版后仍是停用，再启用即得到当前随包版本。用户卸载、挑选历史版本或安装其他
归档后，应用不再替换，直到用户重新选回随包版本。回执 `bundled-pine.json` /
`bundled-python.json` 先记下切换目标再激活，进程中途退出时下次启动补完。

图表指标服务通过 `candlescope.unified-entry/1` 的 Pine 入口计算，继续使用现有 Pine
主机数据输入和 Render IR。实时流（`pineSessionId`）在两次调用之间保留两份基线，都只属于
当前激活实例：上一次输出和它的 `outputRevision`，Pine 可以只回 `outputPatch`，宿主先把
补丁套到这份输出上再交给序列化；sidecar 用 `barsRevision` 确认过的输入窗口，之后只发
它还没有的 bar，sidecar 里的 SDK 分发器重建完整窗口再交给 Pine。没确认过 `barsRevision`
的 sidecar 每次都收到完整窗口：回滚到 1.1.0 及更早的统一 Pine 归档时，它的 describe
仍声明补丁，但入口丢掉 bar 基线。换激活、请求失败或释放流后两份基线都丢弃，下一次发完整
窗口、要完整输出；sidecar 已不持有那个窗口时回 `BARS_PATCH_BASE_UNKNOWN`，宿主重发一次
完整窗口。调用方没有这条流的输出时（快照传输的订阅重连后沿用 Pine 会话的第一次更新；
数据修正只把结果放进历史缓存、让浏览器重读，之后的第一次更新；上一次计算失败或没送到
socket）用 `complete_output` 要完整输出，只丢输出基线，Pine 会话和 bar 基线不变。图表计算
传输里，连接着的图表被 HTTP 读取重建后，下一帧发完整快照，sidecar 仍只收变化的 bar。每次响应都检查
激活身份，结果快照只属于当前执行实例。受限 `chart.compute`
使用已揭示 K 线和 `{source, parameters}`，返回与 K 线对齐的单条曲线点序列。完整图形和
跨市场输入走图表指标服务。

Python 图表指标走同一个宿主，沿用声明窗口、只计算已收盘窗口、每批新进程及 line/histogram
渲染契约。Python 策略的执行路径独立。

策略和策略回放从同一激活记录派生执行命令，沿用 Pine 策略、图形和账本接口。
启用新版本或停用 Pine 会撤销旧计算并结束该激活持有的策略进程。可执行策略回放
需要保存时的包摘要，同摘要重启后可以绑定到新的实例。旧运行的记录和输出保留，
需要重新执行旧运行时，可以用原脚本和相同输入在统一 Pine 中重跑。

Pine 观察日志保存在 `private/candlescope.pine-compat/observations-v1.sqlite3`。首次发现旧
日志时通过 SQLite 一致性备份复制，保留原日志。隔离桌面配置可用
`CANDLESCOPE_PINE_JOURNAL` 显式指定自己的迁移源。源码环境可以通过
`CANDLESCOPE_BUNDLED_UNIFIED_PINE` 和 `CANDLESCOPE_BUNDLED_UNIFIED_PYTHON`
指定随包描述符，或用统一管理入口安装对应制品。

应用启动和策略解析只读取统一激活记录。旧 `runtime-registry.json`、旧归档和已保存
脚本留在原地。普通桌面构建使用统一归档，旧的脚本安装命令和应用安装端点会提示更新。
`--qualification` 构建产出同样的统一归档，另外导出 wheel 和引擎测试供宿主契约检查
（ADR-PLUGIN-001 P1b-1）。

## 主题、布局和旧扩展

统一包通过保留 ID 为 `theme` 或 `layout` 的 `data` 入口贡献外观。
主题声明 `candlescope.theme/1`、基础色系和允许的视图 token。布局声明
`candlescope.layout/1` 和完整的宿主槽位顺序，需要完全信任。选择与启用记录同事务保存。
停用、卸载或换成无该贡献的版本会清除对应选择。恢复模式使用默认外观。

可信扩展页列出历史安装供核对。纯外观包和含代码的扩展均需使用发布者提供的双签名新版，审核后重新选择外观。
旧制品、记录及被扩展写入的文件保留。旧加载 API 返回更新提示。

## 管理、状态与恢复

`/api/v2/plugins/manage/unified` 的目录、stage/review/change/invoke 使用既有
LocalManagementGuard；realm/report/check 使用同一会话、Origin/CSRF 的后台授权。
资源使用短期、实例绑定的 bearer 票据，禁用缓存并验证摘要。不要记录或分享资源 URL。

目录分别展示期望版本与各入口实际状态。停用先 pending-stop，JS 清理后仍报告 pending-restart；
后端版本变更同样等待进程重启。断联客户端到期显示 unavailable，不伪装为已停止。
多窗口各有独立实例。核心 owner 持有进程生命周期锁，防止同一 root 被重复执行。

完全信任入口可以在清单声明 `startup` 目标。后端入口的 `prepare(ctx)` 必须调用
`ctx.wrap_factory(target, wrapper)` 注册每个目标，应用随后执行 `wrapper(default, ...)`。
统一期望配置事务拒绝重复目标。宿主在服务构建前拒绝与已加载的旧工厂冲突。
支持的目标是 `data-engine`、`replay`、`alert-delivery`、`indicator-range`、
`market-storage`（市场存储初始化）和 `local-data`（live 的本地数据运行时）。
各目标仍受相应运行模式和功能开关控制。退出先停止消费者，再清理已经注入的资源。
运行中停用立即撤销插件实例的调用和结果，已构建服务持有的依赖要退出后才释放。

已安装包的归档丢失、损坏或与批准摘要不符时，只有这个包和依赖它的包不启动，插件中心
列出各自的原因；其余插件和随包的 Pine/Python 照常运行。未通过验证的字节不会执行。

这个包可以直接停用或卸载（先停用依赖它的包），也可以重新导入同一个包：新字节通过同一摘要
的验证后替换损坏的副本。本次会话里它和依赖它的包要等审核里再次批准才启动；原来的批准仍然
覆盖这些字节，所以取消审核后，下次重启它也会运行，不想运行就停用它。如果恢复它会让正在运行的包停下
（例如启动目标已被别的包占用），导入会被拒绝，需要先停用它。

窗口入口声明 `startup: ["shell"]`，在首次 React 渲染前调用
`ctx.ui.replaceSlot("shell", Component)`。首次渲染之后新启用的根布局要重开窗口。
恢复通知位于可替换布局之外。示例见 [startup-takeover](../../../../examples/unified-plugins/startup-takeover/)。

独立恢复可在完全退出应用后使用原生启动参数。例如 macOS 安装在默认路径时：

```sh
open -na /Applications/CandleScope.app --args --extensions-safe-mode
open -na /Applications/CandleScope.app --args --disable-unified-plugin=example.startup-takeover
```

Windows 将参数传给同一份 CandleScope 安装程序目录里的 `CandleScope.exe`。
`--disable-unified-plugin=ID` 按原子事务停用明确指定的包及它的已启用依赖者，
同时以安全模式启动。完全退出后按常规方式重开。包、脚本和私有数据保留。
后端 startup marker 绑定摘要与 generation，阻止自动重试同一失败激活；通过恢复禁用，
或者明确重新批准后使用新 generation。恢复流程可用于无法进入正常窗口的情况。
完全信任代码含任意进程级副作用，安装版的恢复验收独立于源码与组件检查。

Pyne 已退役：显式拒绝其旧归档和入口，不转成 Pine/Python，不删除原始文件或历史证据。
