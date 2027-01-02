# 用图表扩展显示经济事件和市场热力图

本页对应 [#1044](https://github.com/helenananaa/CandleScope/issues/1044) 与 [ADR-PLUGIN-003 第 5、8 节](adr/ADR-PLUGIN-003-public-extension-platform.md)。P5 在统一插件的 `hostApiVersion: 2` 上增加可组合的菜单项、面板和事件标记。使用本分支配套的桌面宿主、后端与 SDK。两份样例均使用合成数据，无需供应商账号或 API 密钥。

## 试用两个独立插件

1. 在[独立发布者预览](PLUGIN_LOCAL_PUBLISHERS_zh.md)的「设置 → 插件与扩展」依次安装签名的[经济日历](../examples/unified-plugins/economic-calendar)与[市场热力图](../examples/unified-plugins/market-heatmap)。分开核对各自的发布者、插件 ID 和完整指纹。正式配置的信任范围保持不变。
2. 在日历卡片展开「发布与修订记录」。核对数据来源、授权范围和修订证据，再从独立可信渠道取得 `events.json` 的 64 位 SHA-256，输入并点击「本次启用期间信任此档案」。真实档案还要核查原始发布时间和完整性。签名或哈希无法单独证明这些事实。重启、停用或更换版本后须重新审核。
3. 在币安现货 BTCUSDT 或 ETHUSDT 的行情图打开「图表扩展」。较窄窗口可找拼图图标。菜单按发布包列出贡献，支持方向键、Enter 和 Escape。分别打开 **Economic calendar**、**Release flags**、**Market heatmap**。面板和标记各有开关。关闭列表仍可保留标记，点击标记可打开对应列表。收起面板保留运行状态，关闭则释放本面板的读取与刷新定时器。
4. 要看到 2025 年 1 月的事件标记，可在「策略研究 → 打开本地资料库」导入[示例小时线](../examples/Release-demo-BTCUSDT-1h.csv)。品种填 `BTCUSDT`，周期 `1h`，时间单位毫秒，时区 UTC。保持原始时间坐标，在图上打开日历和标记。这 176 根 K 线覆盖示例中的事件。首个标题靠近左侧时，用滚轮缩小一级。点击金色方块会展开日历并定位到对应事件。没有对应 K 线的事件保留在列表，不把标记贴在缺口前后。
5. 在时间公开、品种匹配、处于档案覆盖区间内的回放训练或复盘中，前进并回退，按下表核对。行情图和本地资料库显示截至档案末尾的最终已知版本。它们用于事后查阅。需要当时可知的信号时，使用回放或 [P4 严格策略输入](PLUGIN_RELEASE_HISTORY_zh.md)。

| 2025 年 UTC 时点 | 日历和标记的预期变化 |
| --- | --- |
| 1 月 3 日 08:29 | Activity index 事件已发生，尚未公布，不显示 |
| 1 月 3 日 08:30 | 首发 60，预期 55。标在 08:29 所属的 K 线上，小时图为 08:00 |
| 1 月 4 日 14:00 | Price change 为 0，保留数值 |
| 1 月 6 日 09:00 | Factory orders 缺少实际值，仍可查看预期 |
| 1 月 7 日 11:00 | Initial claims 撤回，列表保留撤回记录，图上移除标记 |
| 1 月 10 日 08:30 | Activity index 修正为 54，仍锚定原事件 |
| 回到 1 月 5 日末 | Activity index 恢复 60，Initial claims 恢复首发 213 |

事件标记说明事件发生在哪根 K 线上。用户实际看到它的时间受公布时刻和回放游标限制。例如 08:29 的事件在 08:30 公布后才能标出。按开盘输入的小时策略最早在 09:00 使用该次公布。图上标记和列表均不作为策略、警报或撮合输入。

## 支持范围

| 功能 | 行情图 | 本地 CSV 研究图 | 训练与复盘 |
| --- | --- | --- | --- |
| 图表菜单和日历 | 已批准档案 | 已批准档案，普通 `local/spot` 映射 | 只给已揭示部分。隐藏日期时拒绝，用户主动揭晓后由回放服务换算时间 |
| 事件绘制 | 原始时间轴 | 原始时间轴 | 符合上述时间限制的原始时间轴 |
| 多品种热力图 | 手动快照及可选自动刷新 | 不启动 | 不启动 |

- **身份与恢复**　同一图表可打开最多 8 个视图。宿主在本机保留最多 48 个图表作用域的选择。记录只含图表作用域和与包、依赖、发布者隔离域、贡献身份绑定的引用。其他包的同名条目不能继承选择。恢复热力图后须主动取数。从 [P7](PLUGIN_SCANNERS_zh.md) 起，桌面端通过宿主配置保存面板引用，按 UTF-8 限制为 64 KiB，与扫描偏好分开存放。存储不可用时，当前会话仍可操作。
- **时间与权限**　[事件读取](../backend/app/plugins/capabilities/series/presentation.py)在服务端按各事件的可用时间裁剪再选最高修订。采用首次观测口径时还要求当时已观测。与 P4 共用读取并发和超时限制，查询前后通过[回放边界](../backend/app/replay/training/release_window.py)核对已提交的运行、会话、轨道、市场、数据代次、源序号和时钟。数据文件不能取得执行句柄。绘制只交给宿主的[独立标记来源](../frontend/src/features/plugins/calendarMarkers.ts)，不写入用户绘图文档。
- **取数与停止**　[热力图](../frontend/src/features/plugins/heatmapData.ts)的每个单元格取同包已声明的一个资产和一个字段。每个面板最多 2 个并行读取，每个渲染进程最多 3 个，等待队列上限 48。后台仍按既有入口、凭据和资产合并请求并执行更高层配额。启用自动刷新时，完成一轮后至少等待一次缓存有效期，失败按类别停止或有限重试。界面显示本批最早观测时间。真实接口首次打开、手动刷新或自动刷新都可能消耗额度。
- **兼容性**　旧清单保持原义。不认识新增贡献的旧宿主会明确拒绝。P5 绘制支持事件时间锚定、形状、上下位置、颜色和标题或值，暂未开放任意脚本绘制和编辑用户图形。后续 [P6](PLUGIN_SERVICES_MARKET_zh.md) 允许实时热力图引用同一数据入口已获批的 `series-import/1`。事件档案及其授权仍不跨包传递。

### 遇到空白或错误时

热力图的 `…` 表示仍在读取，`—` 表示无法给出当前有效值，`!` 表示请求失败。悬停可查看详情。已返回的零保留为零。供应商限流、拒绝访问、缺凭据或入口失效时，该面板会终止本批剩余请求，并保留已成功的格子。其他面板独立运行。连续三轮暂时性故障后停止自动刷新。图表停用或切入不支持的模式，再恢复面板时要主动刷新。

日历读取失败时，超时、服务暂时不可用、繁忙或回放状态变化最多自动重试两次。排除问题后可点「刷新」。进入有记录的时间范围后会重新查询。若提示需要档案授权，回到设置重新核对该插件的档案。切换市场、回退或撤销授权时，先清空不再适用的结果，再等待新的有效数据。

## 作者入口

[SDK 字段规范](../packages/candlescope-plugin-sdk/docs/presentations.md)及[公开校验器](../packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/unified/presentation.py)定义 `event-source/1`、`panel/1`、`chart-layer/1` 和 `menu-item/1`。每项菜单只切换同包同入口的面板或图层。日历使用只读数据入口，热力图绑定已有 `series-provider/1`。宿主保留样式、无障碍、交互、权限和清理的控制权。

在仓库根目录运行下列示例。使用已安装后端依赖的 Python 和自己单独保管的签名密钥。示例中的作者 ID 与目录应改为实际值。若是两个不同发布者，应各自使用独立密钥。

```powershell
$tool = 'backend/scripts/unified_plugin.py'
$key = Join-Path $HOME 'my-publisher.plugin-signing.key'
$calendar = Join-Path $HOME 'my-calendar'
$heatmap = Join-Path $HOME 'my-heatmap'
python $tool scaffold $calendar --template economic-calendar --plugin-id example.events --name 'My calendar'
python $tool scaffold $heatmap --template market-heatmap --plugin-id example.heatmap --name 'My heatmap'
python $tool build $calendar "$calendar.cspkg" --publisher example.studio --key $key
python $tool build $heatmap "$heatmap.cspkg" --publisher example.studio --key $key --include-python-sdk
Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $calendar 'events.json')
```

只随包分发确认有权再分发的公开档案。修改数据后必须重新打包、签名和核对摘要。联网数据源仍需独立声明目的地和凭据范围。菜单、面板和图层不能持有凭据或向宿主发起任意命令。

## 验证入口

[SDK 拒绝用例](../packages/candlescope-plugin-sdk/tests/test_unified_presentations.py)、[宿主与训练集成](../backend/tests/test_extension_presentations.py)、[标记、背压与恢复](../frontend/src/features/plugins/__tests__/presentations.test.ts)、[真实浏览器验收](../backend/tests/test_public_studies_browser.py)和[解包桌面验收](../frontend/scripts/desktop-presentations.mjs)覆盖不同层次。浏览器测试需要 Windows、Chrome、前端依赖和进程范围变量 `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1`。

桌面验收在 `frontend` 下运行。提供相匹配的解包程序、Python 和 `playwright-core` 模块目录。使用全新的临时输出目录，测试将生成临时签名身份、演示包和配置。只保留所需的公开制品、截图和报告。

```powershell
node scripts/desktop-publisher-smoke.mjs --presentations --executable $application --python $python --playwright-module $playwright --out $newOutputDirectory
```

## Windows 验收记录

2027-01-01 在 Windows 上验收的产品提交为 `9ffe5c807fca2eba8b4162c3198ce0129c6e4b4e`。解包程序沿用项目版本号 1.2.0。环境为 Windows 11 x64、Python 3.12.16、Node 24.22.3、Electron 43.3.0、Chrome 159.0.8154.113。验证均使用合成数据，以下分层记录有交集。

| 层次 | 输入与实际结果 |
| --- | --- |
| SDK 与作者工具 | SDK 328 项通过，涵盖同包引用、字段、单位、修订顺序、重复证据、公开许可和记录上限。两个作者分别从公开脚手架生成、签名、核验，再通过桌面插件中心独立安装 |
| 宿主与集成 | 统一插件、发布档案、消费、独立发布者和浏览器相关套件共 228 项通过。当前 Windows 测试账户无法建立符号链接，跳过 5 项。拒绝超前时钟、隐藏时间、错配身份、未授权和读取中撤销。停用后档案、授权和引用清空。热力图与普通序列读取共享同一在途结果 |
| 前端 | 6,303 项功能测试通过，其中 12 项覆盖面板和事件行为，跳过 1 项仅适用 POSIX 的重定位检查。独立性能门槛通过。类型检查、变更文件 ESLint、架构检查和 30 种语言的 5,645 个文案键检查通过 |
| Chrome | 真实受保护 HTTP、训练存储、受限 Python 进程和图表组件。隐藏日期时零次事件请求，公布时显示 60，回退后立即清空，前进后恢复。切换行情图后看到修订 54，撤回事件不显示标记。关闭或折叠日历后再次选中同一标记能展开并定位。日历共 3 次回放读取和 1 次行情读取。首个事件约 27 ms，12 格热力图约 233 ms，单面板读取并发峰值 2 |
| Windows 解包程序 | 隔离配置下 9 个步骤全部通过。日历仅有 JSON 数据入口，热力图作者使用独立受限入口。安装、审核和仅展开菜单均未读取面板数据。打开两个面板和标记后共 12 次格子读取、1 次日历读取，操作菜单到整张热力图完成用时 868 ms。保留图层时重新打开日历未增加读取。重启恢复选择，档案须再审，热力图须主动刷新。卸载后菜单、面板与两份系统授权收据均移除 |
| 研究图 | 从桌面资料库导入 176 根 UTC 小时线。6 条事件中有 1 条已撤回。直接检查画布识别到 5 个金色方块，点击首个后定位到 Activity index 的第 2 版，关闭图层后画布上的方块数降至 0 |
| 既有版本回归 | 同一解包程序通过 P3 的 13 步和 P4 的 8 步桌面验收。正式配置拒绝本地演示发布者，预览拒绝被篡改的包、错误指纹和未批准的权限扩大。升级、回退、密钥轮换、撤销、重启与恢复按预期工作。P4 离线策略回测仍为 2 次成交、1 笔完整交易，决策、成交和账本摘要逐项匹配 [P4 验收记录](PLUGIN_RELEASE_HISTORY_zh.md) |

### 连续读取和资源回收

- **日历**　同一 Python 进程校验合成档案的 8 条修订用时 0.207 ms。自 1 月 1 日零时起每 6 分钟查询一次，共 4,096 个时点。首轮 14.988 ms，随后 101 轮逐项一致，中位数 14.022 ms，P95 为 19.508 ms。另用 `tracemalloc` 观察 24 轮逐点查询并释放结果，跟踪峰值 15,956 字节，回收后剩余 1,552 字节。这组计时和内存只覆盖 Python 内存中的档案校验与投影。
- **热力图**　在 Node 中以异步模拟读数驱动实际请求池。8 个面板各读 24 个资产，192 格均成功。32 个面板同时竞争时，768 格中 551 格成功，其余 217 格明确返回繁忙。峰值为每个面板 2、全局 3，等待上限 48。另做 6,000 轮，每轮完成一批 8 个面板的读取并取消一批 24 个面板的读取。取消后没有迟到写回，每轮结束在途计数为 0。每 500 轮强制回收后采样，Node 堆占用约 16.6–18.6 MB。该压力测试不包含网络、供应商或图表绘制。
- **验证范围**　界面耗时均为本机单轮样例，受机器和调度影响。桌面程序未作 Windows 代码签名。演示插件分别通过 Ed25519 和 ML-DSA-65 双签名校验。未验证 macOS、安装版、真实供应商额度、在线市场或跨插件服务。

### 本轮解包预览制品

试用包直接取自上述 Windows 解包程序验收。每次验收生成新的临时签名身份，表中 SHA-256 只标识此轮制品。仓库中的模板版本与脚手架初始版本各自独立。

| 制品 | SHA-256 |
| --- | --- |
| `CandleScope.exe` | `7f2f74fe44a5baa97d1a8b4391cee0e22fff5585d205c0f21a44b9b93735d759` |
| `resources/app.asar` | `fa442fff9742aa00502a211f65b78d9571eb12ad2438aef84e49a2045bb5d1e2` |
| `example.economic-calendar` 0.1.0 | `8605a41db4ccdcab72fc30b1ed1b0af6f911b818d021df0f65653b0eec9a5340` |
| `example.market-heatmap` 0.1.0 | `e8c05a0a80a85389cf3779b1af3523c1ac05ca9ef40a34fd3c5b144095acf1cc` |
| [events.json](../examples/unified-plugins/economic-calendar/events.json) | `00aa2912b957f773b9805eb40978aa1eaa30446e760b1ca4a923c63e5d933d94` |
| [Release-demo-BTCUSDT-1h.csv](../examples/Release-demo-BTCUSDT-1h.csv) | `12b47531d8fa0b5b1bf9b50afccfd44afc96d32362f08af60e924f67076753c8` |
