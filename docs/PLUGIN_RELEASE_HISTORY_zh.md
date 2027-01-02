# 让历史回放、策略和警报使用同一个插件指标

本页对应 [#1041](https://github.com/helenananaa/CandleScope/issues/1041) 和 [ADR-PLUGIN-003 第 4 节](adr/ADR-PLUGIN-003-public-extension-platform.md)。适用于此分支同步构建的桌面宿主、后端和 SDK。插件仍由统一生命周期安装和停用。这里的 P4 是公共扩展的时点计算阶段。

## 先看数据能做什么

[P7 的历史对比](PLUGIN_SCANNERS_zh.md)用相同的授权、快照和可见性规则比较多个资产。一次查询固定两个端点，在 17 个时刻独立取值。档案覆盖、空值和撤回状态分别判断。扫描窗口不会把历史范围交给数据源执行。

| 数据与执行方式 | 实时图表 | 收盘警报 | 训练回放、复盘 | 严格历史输入与策略 |
| --- | --- | --- | --- | --- |
| 只给统计日期和最终值的 `period-end` | 标明局限 | 不可用 | 拒绝 | 拒绝 |
| 提供发布时间的 `published` 字段投影 | 可用 | 原始行情，本地通知 | 缺独立证据时拒绝 | 缺独立证据时拒绝 |
| 上一行另带已核对的公开历史档案 | 可用 | 同一时间规则 | 在有覆盖且日期公开的轨道可用 | `BAR_APPROX` 固定行情上的宿主表达式 |
| 接收 `live-close` 的自定义代码 | 实时原始图表 | 不可用 | 不可用 | 不可用 |

时间证据和成交精度分开判断。严格指在给定时间点选择可证明的输入并固定计算条件。按 K 线近似成交的报告仍标记为 `APPROXIMATE`。这里没有开放实盘下单、持续跟单、合成坐标、逐笔撮合或策略调用任意插件代码。Python sidecar 可以读取系统时钟，宿主不会把它描述成隔离的历史计算器。

## 试用修订样例

[示例](../examples/unified-plugins/public-releases)使用虚构的公开活动指数和无网络的 Python 入口。BTC 与 ETH 的数据相互独立。所有示例数值均为合成数据。

1. 从仓库根目录按[作者说明](PLUGIN_LOCAL_PUBLISHERS_zh.md)生成密钥。把下面的示例目录打成独立签名包。私钥留在目录外。也可以从脚手架开始。
2. 以 `--publisher-preview` 启动匹配的桌面构建，在「设置 → 插件与扩展」导入，按独立核实的完整发布者指纹批准本次安装。默认正式配置不接纳临时发布者。
3. 在插件卡片展开「发布与修订记录」，核对各资产的来源、时间依据、覆盖区间和凭据。通过可信渠道核对原件和修订完整性后，输入档案文件的 64 位 SHA-256，点击「本次启用期间信任此档案」。签名证明是谁发布了包。档案摘要固定了字节。两者都不能证明供应商没有遗漏修订或填错发布日期。
4. 在普通、日期公开的 BTCUSDT 现货训练图上选择「指标 → 插件 → Activity · as published」。回放只查询已揭示的开盘时点。复盘沿用指标定义，重新按复盘游标取值。选用样例覆盖的品种和时间，历史窗口也须在覆盖范围内。
5. 在策略研究页导入 [176 根合成小时 K 线](../examples/Release-demo-BTCUSDT-1h.csv)。代码选择 `BTCUSDT`，周期 `1h`，时间单位毫秒，时间戳对应 UTC 开盘。选择按 K 线执行，展开「Python 策略包与内置策略 · 插件指标策略」，选择「插件指标策略」和同一指标，输入 `signal - 55` 并运行。此界面的正分目标为做多，非正分目标为空仓。缺值不发指令。在结果面板的「详情 → 载入信号记录（有数量上限）」核对每次变化时的开盘时间 `barOpenMs`、数值 `signal` 和目标 `targetAfter`。
6. 警报编辑器的左右操作数都能选择匹配品种的已公布指标。可用样例试填 `BTCUSDT` 现货警报草稿，切换到不在样例映射内的 `ADAUSDT` 时会提示无法保存。切到 `ETHUSDT` 后原条件可用。保存后由服务端监听收盘事件，无需保持图表打开。实时接口可能消耗供应商额度。2025 年的静态样例在当前行情中已过有效期，验证实时警报请用有当前覆盖的来源或下方的受控测试。

```powershell
$tool = 'backend/scripts/unified_plugin.py'
$source = 'examples/unified-plugins/public-releases'
$package = Join-Path $HOME 'public-releases-1.0.0.cspkg'
$key = Join-Path $HOME 'my-publisher.plugin-signing.key'
python $tool build $source $package --include-python-sdk --publisher example.research --key $key
Get-FileHash -Algorithm SHA256 -LiteralPath "$source/releases.json"
```

若是独立作者，可用 `python backend/scripts/unified_plugin.py scaffold ./my-release-study --template public-releases --plugin-id example.my-study --name "My release study"` 生成新目录。修改后重新计算档案摘要。不要把样例的声明、凭据编号或时间直接用于真实数据。只在确认有权保存并再分发时附带公开记录。

### 预期时间表

所有时间为 2025 年 1 月 UTC。BTC 的第一个统计时点是 1 日 00:00。有效期为 30 天，截止点恰好达到有效期时失效。

| 取值时点 | BTC | ETH |
| --- | --- | --- |
| 3 日 08:29:59.999 | 尚未发布 | 尚未发布 |
| 3 日 08:30 | 60 | 37 |
| 10 日 08:30 | 54 | 44 |
| 回到 5 日 | 60 | 37 |
| 12 日 08:30 | 0，真实读数 | 超出公开档案覆盖 |
| 13 日 08:30 | 明确缺失 | 无覆盖 |
| 15 日 08:30 | 64 | 无覆盖 |
| 16 日 08:30 | 撤回 | 无覆盖 |
| 18 日 08:30 | 59 | 无覆盖 |

小时图 08:00 的开盘发生在公布前。即使在 09:00 收盘后查看，该根 K 线也不改写。09:00 开盘的 K 线才采用新值，收盘策略随后决策。样例的首个观测在 08:31，切换为保守的首次观测口径后，08:30 仍不可见。

## 作者和维护者契约

- [SDK 文档](../packages/candlescope-plugin-sdk/docs/release-history.md)定义 `historyEntry`。它指向同包、已验签的 JSON 数据入口。每个资产有自己的范围、单位、修订、来源和证据。可以同时提供需要密钥的实时接口。历史部分只支持独立核对的公共、允许再分发的档案，禁止在包内分发受限订阅记录和秘密。每个文件最多 256 KiB、4,096 行、16,384 个标量。旧清单继续支持，旧 SDK 拒绝新增字段。
- [统一宿主](../backend/app/plugins/capabilities/series/runtime.py)在激活时构建只读索引。目录仅读取元数据。核对操作需要桌面管理会话、用户操作和 CSRF 校验。停用、升级、回滚或重启都会清除历史授权，旧实例的审批和回放请求失效。档案授权可单独撤回。已经固定并交付给离线计算的公开输入和已完成的运行记录不依赖存活的插件。重新提交或恢复时必须能重新匹配经批准的相同输入。
- [时点选择](../backend/app/plugins/capabilities/series/projection.py)使用 UTC 毫秒，范围两端均包含。前端 `BarData.time` 从秒乘 1,000。发布日期模式按可用时间，首次观测模式还受观测时间限制。先选可见的最新事件，再选该事件可见的最高修订。空值和撤回都清除旧值。历史索引不读取墙上时钟、网络、凭据或随机源。
- [训练边界](../backend/app/replay/training/release_window.py)独立核对运行、会话、轨道、订阅、行情身份、数据版本、已提交时间和源序号。历史读取前后都验证。只发送最多 4,096 个时点及其状态和数值，不传完整修订表给计算插件。每个宿主最多 4 个并行读取、64 个在途或等待请求，单次 8 秒。临时错误最多自动重试两次。切换和回退会取消旧请求，前进仅追加未计算的尾部。隐藏日期时拒绝读取。用户在支持揭晓的训练中主动揭晓后，宿主按回放服务给出的偏移换算 UTC，仍在原图坐标显示。指标不能自行揭晓时间。
- [策略输入](../backend/app/backtest/release_input.py)按实际数据集核对交易所、市场、品种和覆盖区间。普通 CSV 使用既有 `local/spot` 绑定。研究页将右开边界减 1 毫秒后预览和执行。运行的 `config_json.release_input` 保存包与依赖摘要、资产档案摘要、字段、单位、有效期、求值器和运行环境。参数、行情摘要、数据版本及执行规则由回测引擎原有的运行标识固定。工作进程再次核对后，只向 `builtin-release-expression-v1` 交付当前标量 `signal` 或空值。运行跟踪记录前 512 次信号或目标变化，另有决策总数和截断标志。
- [警报](../backend/app/alerts/runtime.py)从与实时图表相同的已公布序列取数，按同一开盘规则对齐。和内置指标共用每条规则 3 个输出的上限。字段绑定到具体制品与本地发布者隔离域。升级后旧规则不会静默改用另一个制品。实例或密钥变化、缺失数据、撤回、超时和失效授权都不能跨缺口触发穿越条件。仅允许本机、浏览器和声音通知。暂不支持把插件指标发送至 Webhook。

## 验证入口

[宿主与 SDK 契约](../backend/tests/test_extension_history.py)、[真实训练数据边界和回测工作进程](../backend/tests/test_extension_consumers.py)、[回放分页和响应顺序](../frontend/src/features/indicators/__tests__/replayExtensionStudies.test.ts)、[桌面授权和浏览器](../backend/tests/test_public_studies_browser.py)分别验证时点、输入固定、显示和撤销。浏览器套件需设置进程变量 `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1`，在 Windows 上安装前端依赖和 Chrome。

## Windows 验收记录

2026-12-31 的 Windows 预览基于提交 `4e33dcfa692dbd1d515eec13befe0cc0c6012cb7`。环境为 Windows 11 x64、Python 3.12.16、Node 24.22.3、Electron 43.3.0 和 Chrome 159.0.8154.113。使用合成行情和签名样例。下表汇总 P4 开发期间分批运行的检查，范围有交集。桌面结果和制品摘要对应上述提交。

| 层次 | 输入和实际结果 |
| --- | --- |
| SDK 和宿主 | SDK 280 项通过。统一插件相关套件 404 项通过、5 项跳过。受限 Python 经 Windows AppContainer 运行。错误档案摘要、缺少发布时间、无证据、越界、资产错配和过期实例均被拒绝。升级后旧输入失效，回滚能恢复相同快照标识，须重新核验 |
| 回放、策略和警报 | 回测、警报、回放等相关套件 803 项通过、13 项跳过。带原生模块的补测 121 项通过、2 项跳过。P4 重点检查 31 项通过。以受控收盘事件驱动真实警报引擎，修正后下穿 55 的历史记录为 54。真实训练存储拒绝隐藏时间的请求，用户执行揭晓后才允许转换成 UTC |
| 离线重算 | 关闭实时取数路径，指定同一已批准快照、同一数据集和 `signal - 55`，分别创建两个运行。两个运行 ID 不同，配置摘要、固定输入记录、信号轨迹以及决策、成交、账本和完整报告摘要一致，对两份报告重新计算摘要也均与存档相符。恢复检查点时，更换快照、替换参数或提供超长轨迹均会失败 |
| Chrome 集成 | 从指标选择器添加到训练副图，越过首次公布、回退再前进，撤销后曲线移除。3 次历史读取、0 次实时读取、2 次档案授权变更。单次观测从点击添加到首个数值可用为 31 ms。另测 8,200 个时点拆成 4,096、4,096、8，覆盖在途取消和第二页短暂失败 |
| 前端 | 6,291 项功能测试和 1 项独立性能测试通过，1 项 POSIX 专用用例跳过。类型检查、变更文件 ESLint、架构和 30 种语言的 5,636 个目录键检查通过 |
| [解包桌面应用](../frontend/scripts/desktop-publisher-smoke.mjs) | P4 的 8 步检查通过。脚手架生成的独立插件由临时发布者签名。插件中心分别核验发布者和档案，预览 BTC、ETH 最新值 59、44。分别在警报左右两侧选择同一指标，触发时机锁定收盘，Webhook 不可选。切至无覆盖的 ADA 时禁止保存，切回有覆盖的 ETH 时保留原条件并恢复保存。资料库导入 CSV，经策略研究运行并从「详情」读取信号记录。重启保留有效发布者授权，档案回到未核对状态。卸载后系统凭据库无对应收据。同一程序另通过 P3 的 13 步分发回归，包括普通配置拒绝、换钥、升级、回滚、撤销与清理 |

两次桌面验证分别使用独立作者按脚手架构建的包和随附的演示包。各自从空白预览配置导入同一份 176 根 BTCUSDT 小时线。信号记录与预期相符。UTC 时间 1 月 3 日 05:00 无信号、无目标，3 日 09:00 读到 60、目标为 1，10 日 09:00 读到 54、目标为 0。两次均成交 2 次，完成 1 笔交易。决策、成交和账本摘要逐项一致。两包的制品标识和输入快照不同，完整报告摘要也不同。

### 时点查询测量

在一个 Python 进程中对样例的 7 条 BTC 修订建索引，从 1 月 1 日零时起每隔 6 分钟查询一次，共 4,096 点，涵盖首发、修正、零、缺失和撤回。首次校验和建索引用时 0.23 ms，首轮查询 1.93 ms。再读 101 轮，结果完全一致，中位数 1.79 ms，P95 为 2.92 ms。使用 `tracemalloc` 观察连续建索引、查询和释放 24 轮，峰值 544,615 字节，回收后剩余 10,455 字节。该测量仅含 Python 内存中的计算。停用回归另行断言宿主清空索引、授权和快照引用。网络、存储、进程总内存与界面渲染均不在此计时内。

### 复测和制品

在 `frontend` 目录运行下列命令。分别传入匹配的桌面可执行文件、可运行作者工具的 Python、已安装的 `playwright-core` 目录和全新输出路径。使用临时目录，核对报告后清理测试配置和签名材料。

```powershell
node scripts/desktop-publisher-smoke.mjs --release-history --executable $application --python $python --playwright-module $playwright --out $newOutputDirectory
```

| 文件或结果 | 本次 SHA-256 |
| --- | --- |
| `CandleScope.exe` | `52d6bbe946b7641a34271ed2b4dcafcf80f9363f9f633835cf63ff5454af8e42` |
| `resources/app.asar` | `d55ff3ed8044217ae5a6fe52bbd3b840cef6288ac6ae4f831443485c0549a191` |
| 独立作者验收包 `independent.public-releases` 0.1.0 | `5cc2f3608df47c9477ff43a4b8c045ea9a96380e705387ea1c0f5398eb065043` |
| 演示包 `example.public-releases` 1.0.0 | `ccaf962095f7ea013e26f14284f828f826739bea946f31535a1b72f352d45eb3` |
| [releases.json](../examples/unified-plugins/public-releases/releases.json) | `cc985f888d1f146e77a4a6674dc7d7e8ccb34c534a0ca95e86b121230a786017` |
| [Release-demo-BTCUSDT-1h.csv](../examples/Release-demo-BTCUSDT-1h.csv) | `12b47531d8fa0b5b1bf9b50afccfd44afc96d32362f08af60e924f67076753c8` |
| 决策 | `37f32f99bd747813376ac33ff85eac215363ecf9b1c81c87eff15b438e14b94f` |
| 成交 | `ffed9a8f7ec7d00395f897ccfed4e07506abb2cf625a38ad11171b3672475933` |
| 账本 | `b5ded03c9aab3e3d3f4a009eb27c72507d32a94711bff8da9ef6bae18f5668a3` |

每次脚手架验收都会生成新的签名身份。表中摘要仅标识本轮产物。Windows 解包应用本身未做代码签名，插件双签名检查保持启用。未测试安装版、macOS、真实第三方服务或在线分发。
