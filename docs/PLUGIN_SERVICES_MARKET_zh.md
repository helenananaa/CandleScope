# P6 跨插件共享实时序列与签名市场

> 本页保留 P6 离线版本的验收记录。当前在线仓库补齐、带范围的授权与逐插件自动更新见 [P13 分发与更新](PLUGIN_MARKET_UPDATES_zh.md)。原离线源不会转为在线源。

对应 [ADR-PLUGIN-003](adr/ADR-PLUGIN-003-public-extension-platform.md) 和 [#1046](https://github.com/helenananaa/CandleScope/issues/1046)。使用本分支配套的 Host、SDK 和工具。市场默认关闭。官方地址列表仍为空，当前验收用的是独立的离线演示市场。

## 先看一对能独立安装的包

本页介绍单字段共享。需要有类型的记录、联动控件、按需订阅和用户命令时，参见 [P12 跨插件方法和工作区](PLUGIN_METHOD_WORKSPACES_zh.md)。

[Funding data](../examples/unified-plugins/funding-rates) 每次读取返回最近 42 个八小时结算点，含 `rate` 和 `contracts`。它只向 [Funding board](../examples/unified-plugins/funding-board) 开放六个标的的 `rate`。后者只需数据入口，宿主负责预览、原生柱状副图和热力图。两个包使用不同的发布者和不同的签名密钥，市场维护者另有一把独立密钥。

数据为合成样例，无需供应商账户。每次结算时间对齐 UTC 00、08、16 时。`binance/spot` 是展示用的标的映射。现货图上的资金费率不代表现货产生资金结算，也不证明任何交易所的实际费率。样例会随当前时间移动，不能用来证明历史可知性。

1. 在已配置离线根的独立预览版打开「设置 → 插件与扩展 → 发现插件」。核对市场 ID 和完整公钥指纹，选择「本次启动期间启用市场」。此操作可能恢复同一市场中先前获批的安装，不会批准新的包或共享服务。
2. 在市场卡片点「导入签名索引」，从 `index-1.json` 开始。先在 `example.funding-board` 条目使用「选择离线包」，选 `funding-board-0.1.0.cspkg`。核对版本、发布者、摘要和贡献，点「应用为未激活暂存版本」，再点「激活并观察」并确认。「我的插件」应提示需要 `example.funding-rates@0.1.0`。此时接收包可以保留，尚不能读取该序列。
3. 同样安装 `funding-rates-0.1.0.cspkg`。到「我的插件 → Funding board」检查接收方、提供方、版本、字段、单位和市场列表。展开「数据来源与接收方」核对双方发布者、密钥指纹和包摘要。确认后勾选授权框并点「允许共享」。授权动作本身不发起读取。
4. 点「预览最新值」可看到 BTC 的 `0.012 %`。在币安现货 BTCUSDT 行情图的指标选择器添加 `Funding rate · 8h`。在「图表扩展」选择 `Funding board`。热力图中 ETH 是 `−0.008%`，ADA 是零，DOT 是缺值。XRP 只存在于源包，不属于共享范围。切到 XRPUSDT 时副图不应沿用上一个品种的数据。
5. 在提供方或接收方点「停止共享」。面板和指标结果撤下，原先保存的指标引用可以保留。重新允许后，恢复引用需要重新读取。若恢复了原有热力图的位置，点刷新才会取数。暂停市场会停止市场包并使这次共享失效，其他本地插件继续运行。

## 支持矩阵

| 能力 | 本阶段可用 | 约束与失败行为 |
| --- | --- | --- |
| 导出 `series-export/1` | `restricted` 包，同一 sidecar 的 `series-provider/1`，`published` 时序，单个已声明字段 | 明确声明 `redistributable`、接收插件 ID 和资产。发布者自行核对数据许可。不能转发导入、档案、任意函数或执行句柄 |
| 导入 `series-import/1` | `restricted` 包的数据入口，精确提供包 ID、版本、导出 ID、字段、单位和市场映射 | 只能取请求与发布范围相符的值。每一条映射必须完整匹配。没有通配、单位换算、自动联网或自动安装 |
| 产品消费 | 实时预览、同数据入口的 [P2 指标](PLUGIN_LIVE_STUDIES_zh.md)、[P5 热力图](PLUGIN_PRESENTATIONS_zh.md) 和可选的 [P7 实时扫描](PLUGIN_SCANNERS_zh.md) | 旧声明只支持实时用途。另行声明的警报或历史用途见下方 P16。禁止订单执行。[P4 档案授权](PLUGIN_RELEASE_HISTORY_zh.md) 不会传递给导入方 |
| 市场发布 | 现有统一包验签、安装、观察、回滚、撤销。P6 支持无权限、无命令的受限序列、指标、面板、日历、图层、菜单与共享声明。[P13](PLUGIN_MARKET_UPDATES_zh.md) 增加独立审核的精确权限范围 | 仍需现有平台隔离。原有无贡献包的限制保留。共享本身不授予外网、密钥、交易权限、宿主启动入口或完全信任 |
| P7 的 `scanner/1` | 已符合上述准入要求的受限包可以声明扫描器。未申请跨包历史时导入方只能声明 `live` | `node-module` 不能通过市场安装。独立 TypeScript 演示另走[本机授权预览](PLUGIN_LOCAL_PUBLISHERS_zh.md) |
| 有密钥的来源 | 可按[独立发布者预览](PLUGIN_LOCAL_PUBLISHERS_zh.md)或 P13 市场审核单独批准具备受控网关的来源 | 共享不产生新网关主体。请求只消耗原来源的配额，源凭据变更使共享失效。市场授权与本机来源不共用凭据 |
| 兼容 | `hostApiVersion: 2` 新增可选贡献，现有清单和强制依赖保持原义。旧宿主拒绝未知类型 | 继续保留旧用户数据。无新安装体系，不复活 Pyne 或旧版执行入口 |

完整字段和最小清单见 [SDK 契约](../packages/candlescope-plugin-sdk/docs/services.md)。接收者可只依赖服务。不要把同一提供者同时列入 `dependencies`。所有匹配版本的可选服务边和普通依赖一起做[环路检查](../packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/unified/planning.py)。普通依赖仍需完整且精确匹配，本机独立发布者不能冒充这类依赖。

### 谁决定授权

- [统一生命周期](../backend/app/plugins/lifecycle/runtime.py)拥有当前包、代次、入口、发布者和市场状态。[共享服务](../backend/app/plugins/capabilities/series/services.py)只在内存中保留两端当前实例的决定。不会把新开关写入工作区、数据文件或另一份启停表。市场试运行阶段禁止共享。
- [桌面管理接口](../backend/app/plugins/lifecycle/api.py)通过 `/api/v2/plugins/manage/unified/extensions` 返回可审核的配对。`POST /api/v2/plugins/manage/unified/extensions/service` 只接受 `pluginId`、`id`、`reviewId`、`approved`。服务端从清单和当前安装记录还原范围。审批标识轮换后重放旧请求会失败。
- 读取前后分别核对源和接收者的身份、安装授权、市场状态及源凭据代次。单次校验共用同一版安装记录。数据返回前按字段裁剪，保留资产、观测时间以及各点的事件时间、可用时间和修订。时间均为 UTC 毫秒。接收端无法读取源凭据、凭据标识、HTTP 响应头、其他字段或订阅句柄。
- 同一源实例、凭据代次和资产的直接读取与共享读取合用 [P1 缓存](../backend/app/plugins/capabilities/series/runtime.py)。每个共享关系最多 8 个在途读者，合计最多 64 个，仍受源侧并发和超时限制。超过上限返回 `BUSY`。一个消费者离开只释放自己的等待，最后一位离开才取消源查询。缓存命中也要检查授权。
- 停用、卸载、替换、回退、重启、凭据轮换、市场失效或主动撤销后，旧实例、旧令牌和迟到结果不能用于新的激活。提供者缺失会使相应的消费入口不可用，接收包的其他功能可以保留。

| 提示或状态 | 建议处理 |
| --- | --- |
| `SERVICE_UNAVAILABLE` | 检查来源是否启用，所需导出是否存在，市场是否暂停、撤销、过期或仍在观察 |
| `SERVICE_VERSION` | 安装相互匹配的版本。提供方升级后，接收方应发布固定新版本的清单 |
| `SERVICE_SCOPE` | 对照白名单、字段、单位、资产和完整映射。扩大范围需要两方声明和重新审批 |
| `SERVICE_APPROVAL`、`ACTIVATION_CHANGED` | 刷新当前目录，再核对双方身份。不要重发旧的审批或读取令牌 |
| 图表无覆盖 | 切换到已声明的交易所、市场和品种。无覆盖不会请求数据，也不沿用旧值 |
| 索引顺序无效 | 从第 1 份开始，按序号和前一份的摘要连续导入。相同序号不能替换内容。不要删除本机记录绕过检查 |

## 发布者与市场维护者

下面以离线导入为例。使用已安装后端开发依赖的 Python，在仓库根目录指定新的工作目录 `$work`。各命令均不下载、不授信、不安装，输出文件须尚未存在。示例把三个角色写在一起方便复现，实际使用时每个角色独立保管自己的私钥。只交换签过名的制品、提案和公钥信息。

```powershell
$tool = (Resolve-Path 'backend/scripts/unified_plugin.py').Path
$base = (Resolve-Path 'backend/app/official-plugin-trust.json').Path
$origin = 'https://plugins.candlescope.invalid'
$market = 'demo.public'
Set-Location -LiteralPath $work

# 提供方
python $tool keygen --key rates.key --public rates.pub
python $tool scaffold rates --template funding-rates --plugin-id example.funding-rates --peer-id example.funding-board --name 'Funding data'
python $tool build rates funding-rates-0.1.0.cspkg --publisher studio.funding-rates --key rates.key --include-python-sdk
python $tool market-release funding-rates-0.1.0.cspkg --key rates.key --display-name 'Funding data' --url "$origin/artifacts/funding-rates-0.1.0.cspkg" --output rates.json

# 接收方
python $tool keygen --key board.key --public board.pub
python $tool scaffold board --template funding-board --plugin-id example.funding-board --peer-id example.funding-rates --name 'Funding board'
python $tool build board funding-board-0.1.0.cspkg --publisher studio.funding-board --key board.key
python $tool market-release funding-board-0.1.0.cspkg --key board.key --display-name 'Funding board' --url "$origin/artifacts/funding-board-0.1.0.cspkg" --output board.json

# 市场维护者
python $tool keygen --key curator.key --public curator.pub
python $tool market-root --market-id $market --index-url "$origin/index.json" --public curator.pub --offline-only --output roots.json
```

发布者签名覆盖统一包以及追加到索引的发布声明。`market-release` 从已签名制品提取清单、CycloneDX 清单、许可和制品摘要。维护者必须通过独立渠道核对两个发布者的身份与完整指纹。下例的 `$ratesId`、`$boardId` 只用于刚生成且已经核对的样例，生产流程不要直接相信对方提案自带的指纹。

```powershell
$ratesId = (Get-Content -Raw -LiteralPath rates.pub | ConvertFrom-Json).keyId
$boardId = (Get-Content -Raw -LiteralPath board.pub | ConvertFrom-Json).keyId
python $tool verify-local funding-rates-0.1.0.cspkg --plugin-id example.funding-rates --publisher studio.funding-rates --fingerprint $ratesId
python $tool verify-local funding-board-0.1.0.cspkg --plugin-id example.funding-board --publisher studio.funding-board --fingerprint $boardId
python $tool market-index --roots roots.json --market-id $market --key curator.key --days 90 --add rates.json example.funding-rates studio.funding-rates $ratesId --add board.json example.funding-board studio.funding-board $boardId --output index-1.json
python $tool market-verify index-1.json --roots roots.json --market-id $market
```

[发布工具](../backend/scripts/plugin_market.py)写入单制品索引，从第一条开始记录透明日志和前序摘要。双签名沿用 [Ed25519 与 ML-DSA-65 的现有策略](plugin-signing_zh.md)。有效期默认 30 天，最长 90 天。`market-verify` 只核对给定索引和根。客户端另行核对内置授权、已接受的序号、前序摘要、历史不可变性和撤销记录。多平台索引继续沿用已有读取与验证规则。

### 部署和启用

- 构建者在隔离的构建目录内用 `python $tool policy $base preview-host-policy.json --add-market curator.pub` 生成待审核策略。只将审核后的策略放入对应宿主构建的 `backend/app/official-plugin-trust.json`。测试密钥和临时策略仅供隔离预览。`market-root` 和用户导入的索引都不能在运行时增加宿主信任根。
- 启动该构建时将 `CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS` 设为 `roots.json` 的绝对路径。根配置的 `offlineOnly: true` 同时限制宿主和界面，不提供远程刷新或下载。HTTPS 地址仍作为签名来源参与校验。每份索引上限 8 MiB，每份离线制品上限 16 MiB。`.invalid` 是本例占位域名。普通行情和其他插件仍按各自原有策略运行。
- 未设置 `CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED` 时，由用户在本次进程中启停有预置信任根的市场。若部署显式设为 `true` 或 `false`，由部署配置控制，没有临时覆盖按钮。启停请求必须持有当前访问标识及桌面管理授权。暂停后，即使本机有有效的索引和包，也不能继续执行市场版本。下次启动默认暂停。
- 离线主机只能执行已收到的撤销和有效期规则，无法获知尚未导入的新撤销。怀疑来源有问题时应先暂停市场。索引到期后不能继续运行。新配置需要从可验证的首份索引开始，不能只交付最后一份增量或伪造前序状态。演示索引有固定期限，不承担长期在线仓库引导。

### 升级、撤销与恢复

升级前同步修改 `manifest.json` 和 `sbom/cyclonedx.json` 中的包身份与版本。示例消费者使用精确版本，提供方升级后须同步更新并重新发布。已[明确声明兼容区间](PLUGIN_AUTHOR_TOOLS_zh.md)且仍满足协商条件的使用方可保持原包，切换后需重新授权。保持相同发布者、同一市场和兼容主版本。按上面的打包与发布步骤生成新的提案，用 `market-index --previous index-1.json` 加上完整的 `--add` 参数和新的输出名，追加下一份索引。相同版本不能覆盖。更新索引只改变可用性，安装候选版本仍须由用户确认。

撤销时从已核对的发布记录中取精确的 `sha256:…` 制品摘要。下面演示在首份索引后**直接撤销**，与验收包先升级接收者再撤销的索引序号不同。

```powershell
$release = (Get-Content -Raw -LiteralPath index-1.json | ConvertFrom-Json).releases |
    Where-Object { $_.pluginId -eq 'example.funding-rates' -and $_.version -eq '0.1.0' }
python $tool market-index --roots roots.json --market-id $market --key curator.key --previous index-1.json --revoke-release $release.artifact.sha256 --reason WITHDRAWN --output withdrawn-2.json
python $tool market-verify withdrawn-2.json --roots roots.json --market-id $market
```

[市场服务](../backend/app/plugins/marketplace/service.py)在导入索引、激活和执行时检查撤销。命中时隔离候选并撤下受影响的运行实例。正常的试运行失败仍走[统一回滚](UNIFIED_PLUGIN_IMPLEMENTATION_zh.md#统一市场包)，不能靠回放旧索引复活已撤销的制品。恢复要发布新制品并重新审核。撤销共享、暂停市场和撤销指定制品是三种独立操作。

## Windows 验收记录

2027-01-01，Windows 11 x64，应用 `1.2.0`，实现提交 `d32351104dc3d9daab91fca066b64bdbfc1f49b0`。桌面运行的是 `win-unpacked`，独立用户目录和离线预览市场。预览构建另加一枚演示市场公钥。[桌面预览打包器](../frontend/scripts/desktop_plugin_signatures.py)照常为两个内置脚本运行时产生仅适用该构建的签名身份。正式宿主策略和空的默认根列表原样保留。应用未做 Authenticode 代码签名，统一包、发布声明和市场索引的双签名照常验证。没有发布线上市场。本节不覆盖安装器、macOS、真实供应商服务或真实成交。

### 如何复现

- [SDK 用例](../packages/candlescope-plugin-sdk/tests/test_unified_services.py)检查清单边界、强制与可选依赖混合成环、版本、许可及精确映射。前面的 17 条作者与维护者命令在新目录中实际跑通。[英文文档](../packages/candlescope-plugin-sdk/docs/services.md)的三段 JSON 与样例一起经 SDK 解析和配对。
- [共享用例](../backend/tests/test_extension_services.py)和[签名市场用例](../backend/tests/test_public_extension_market.py)使用隔离目录、真实双签名、统一宿主和 Windows AppContainer。[浏览器测试](../backend/tests/test_public_studies_browser.py)在具备 Chrome、Node、前端依赖和原生数据模块的 Windows 环境设置 `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1`。浏览器通过受保护的 HTTP 接口驱动实际指标选择器和图表。
- [桌面验收](../frontend/scripts/desktop-services.mjs)由 [desktop-publisher-smoke.mjs](../frontend/scripts/desktop-publisher-smoke.mjs) 运行。传入 `--executable`、后端开发环境的 `--python`、`--playwright-module`、尚不存在的 `--out` 和 `--service-market` 演示目录。每次使用独立的临时输出和空配置。测试市场须与构建内的公钥匹配。其他三轮依次改用 `--presentations`、`--release-history` 和不指定模式，每轮另用新目录。

演示目录保存 `roots.json`、四份连续的索引和下表中的五个包。按表内顺序创建发布记录。升级时同时更新 CycloneDX 主组件版本。撤销只追加记录。演示中 `index-1.json` 至 `index-4.json` 的截止时间依次为 `2027-04-01T02:59:07Z`、`02:59:10Z`、`02:59:11Z`、`02:59:15Z`，后面三项同为 4 月 1 日 UTC。过期后要用新的独立密钥、演示市场和测试构建复现。

| 索引 | 操作 | 应观察到的结果 |
| --- | --- | --- |
| 1 | 发布 `funding-rates` 和 `funding-board` 的 0.1.0，实际先装看板 | 提供方缺失时明确降级。两包激活后需另行批准，原本的本机均线插件正常运行 |
| 2 | 追加看板 0.1.1，仍请求来源 0.1.0 | 暂存不切换当前版本，观察通过后再批准。暂停或重启后旧批准不能复用 |
| 3 | 按制品摘要撤销来源 0.1.0 | 旧版本隔离，共享不可用，退回 2 失败 |
| 4 | 先替换为来源 0.1.1，再升级到固定此版本的看板 0.1.2 | 先显示版本不符。更新双方并批准后可读。卸载来源或接收者均清除其共享关系 |

### 实际结果

- **宿主**　同时直接读取源和通过接收包读取，只产生一次源调用。撤去接收者后，另一位读者仍能完成。8 位共享读者共用一次调用，第 9 位被拒绝，取消后释放等待名额。循环依赖在写入注册表前拒绝。市场审批、共享审批和索引更新分别覆盖篡改、重放、过期及撤销。
- **跨渠道**　独立发布者的联网来源使用受控的模拟 HTTP 传输，接收包从签名市场激活。试运行阶段不能批准。通过观察后仅允许取 `mentions`。宿主只向来源获准的请求注入密钥。接收包拿不到 `sentiment` 和密钥，也没有注册网关主体。暂停市场后本机来源仍能直接读取。重新启用再撤销来源时，看板仍在，旧读取失败。上述流程合计 1 次模拟上游请求。另测源凭据轮换和无关密钥变更。
- **Windows 桌面**　[热力图](../frontend/src/features/plugins/heatmapData.ts)首次六格完成用时 359 毫秒，直接使用交付目录的包重测为 392 毫秒。两轮均通过 9 个场景。每轮共 8 次前端读取，含两次预览和六个格子。导入和授权未触发额外读取。渲染端向演示域名发出的请求数为 0，后端另验离线根拒绝远程刷新与下载。撤销后不再显示旧数据。测试结束后核对系统凭据库，未留下测试批准。
- **前序兼容**　同一个程序另通过 P3 的 13 项安装与密钥轮换、P4 的 8 项历史档案与研究、P5 的 9 项多面板与标记操作。P4 两次模拟成交，P5 的 5 个标记移除后为零。加上 P6 的 9 项共 39 项，不重复计算重测。桌面输出另有各次操作记录，预览程序和测试私钥不进入仓库。
- **结算边界**　另用签过名的测试清单给 BTC 追加一条合约图映射。现货和合约图读取同一份 42 点序列，共用一份缓存。未列明的拼接映射被拒绝。结算前 1 毫秒仍可见上一期，结算时刻切换到新值。若无下一期，恰满 8 小时即过期。
- **Chrome**　原生柱状副图共 42 点，首次显示 48 毫秒。1,000 次行情更新耗时 93 毫秒，期间没有额外请求。切换 BTC、ETH、未授权 XRP、BTC 和重新批准后的 BTC 共 4 次读取，XRP 不读。JS 堆在行情更新前、更新后、停用后依次约为 12.56、14.73、15.77 MiB。取样包含图表切换和界面分配，未强制垃圾回收。结束时无遗留工作线程、共享读者或在途调用。数据来自单次合成输入，未做长时内存验证。
- **回归**　SDK 368 项通过。前端 6,306 项功能测试、1 项性能门槛通过，跳过 1 项只适用于 POSIX 的打包测试。类型、改动文件 ESLint、架构和 30 种语言的目录检查通过。后端 48 个相关测试文件在最终串行复测中通过 870 项，跳过 5 项当前账户无法创建的符号链接测试。运行时描述文件来自同次桌面构建。
- **复测说明**　一次并行验证中，历史插件启动时控制通道提前关闭。该用例单独重新运行通过，完整串行复测也通过，未确定最初原因。桌面脚本改成等待离线文件选择器恢复可用后再导入，并保留失败请求的路径。修正后连续两次从交付目录启动均通过完整流程。

### 本地制品 SHA-256

本轮使用临时签名身份。重新生成时摘要会不同。以下记录供核对同一份验收制品。

| 文件 | SHA-256 |
| --- | --- |
| `CandleScope.exe` | `15546b889180cef5af148b860098e74782125247033c960fb3561b927d90c876` |
| `resources/app.asar` | `869eabfa1cde9017fc505c0796f3c367036c785c51a4d0150f439cab05b815d4` |
| `resources/backend/app/official-plugin-trust.json` | `29d71fa6ddfbce5f6d787ac2e148ee9e92a3f5aea66c0baf06c4f06b1794994f` |
| `roots.json` | `bea7e55f7967c55669fe608e0b4673edacdb9883331486db7ac4a5c6f953a274` |
| `index-1.json` | `574d95ae0067c089812a355c5db48d053feb6b5071889bcdf8b958355a5738b0` |
| `index-2.json` | `31c4173cdc008106276a97d9ad1e1c058c6af2d5fe0345fd16adb3950b8c1f10` |
| `index-3.json` | `519facbd403909c153e110f22d70db58247a940355e7612797b540a88d131c6e` |
| `index-4.json` | `55456ec9d6ec5425ffe30e9f1bd33abd2e72a7028d0baab5739b3f88d1c7d04d` |
| `funding-rates-0.1.0.cspkg` | `bf68f37543ec9e7c1e21526cd5d6ecd6a33c1eb264926778ff4234e847e66dca` |
| `funding-board-0.1.0.cspkg` | `ab26e4f80174cb83ebb4ca977642e42a80cb29248979040e267652f9f2e0e24c` |
| `funding-board-0.1.1.cspkg` | `79a3999f4283c04275ae4a09eafb79074e68a493407c4bd44a7293f36d51b821` |
| `funding-rates-0.1.1.cspkg` | `3c86b38fa60dd14314c530b7e729c91b71537a643dddf871a38702e656266bf9` |
| `funding-board-0.1.2.cspkg` | `e388f036715f79d616d5201a2b27354e0e668fd1796f395f5a07907215679e67` |

## 可选的警报与历史用途

[提供方](../examples/unified-plugins/shared-releases/manifest.json)与[使用方](../examples/unified-plugins/release-desk/manifest.json)是两个独立项目。在 CLI 中按名称使用模板，分别传入对方的插件 ID 作为 `--peer-id`。两者都在字段的共享配置中声明 `"additionalModes": ["alert", "history"]`。只申请一项也可。省略这个字段时权限不变。使用方不能请求对方没有提供的用途。导入方须为具体的市场、资产、字段和单位声明绑定，不能转导出。

1. 在插件中心分别核验签包。在使用方卡片确认该字段列出的实时、收盘警报和历史用途。旧客户端提交的仅实时决定不会启用新用途。
2. 在提供方单独核对历史档案。确认后使用方才可选择回放、历史扫描和策略。宿主保留双方制品、依赖和档案的证据，给使用方单独签发本次读取标识。过程中不向使用方提供原始档案。
3. 撤销档案批准后，已批准的实时和警报读取仍可继续。任一方停止共享会关闭整个连接。失效的读取标识不能在重新授权后继续使用。

在单包实验室以外，可用 `lab-pair shared-releases release-desk` 验证当前实时读取。实验室决定不会给真实安装授予历史权限。
