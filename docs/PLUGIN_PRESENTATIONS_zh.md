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

- **身份与恢复**　同一图表可打开最多 8 个视图。宿主在本机保留最近 48 个图表作用域的选择。记录只含图表作用域和与包、依赖、发布者隔离域、贡献身份绑定的引用。其他包的同名条目不能继承选择。恢复热力图后须主动取数。浏览器存储不可用时，当前会话仍可操作。
- **时间与权限**　[事件读取](../backend/app/plugins/capabilities/series/presentation.py)在服务端按各事件的可用时间裁剪再选最高修订。采用首次观测口径时还要求当时已观测。与 P4 共用读取并发和超时限制，查询前后通过[回放边界](../backend/app/replay/training/release_window.py)核对已提交的运行、会话、轨道、市场、数据代次、源序号和时钟。数据文件不能取得执行句柄。绘制只交给宿主的[独立标记来源](../frontend/src/features/plugins/calendarMarkers.ts)，不写入用户绘图文档。
- **取数与停止**　[热力图](../frontend/src/features/plugins/heatmapData.ts)的每个单元格取同包已声明的一个资产和一个字段。每个面板最多 2 个并行读取，每个渲染进程最多 3 个，等待队列上限 48。后台仍按既有入口、凭据和资产合并请求并执行更高层配额。启用自动刷新时，完成一轮后至少等待一次缓存有效期，失败按类别停止或有限重试。界面显示本批最早观测时间。真实接口首次打开、手动刷新或自动刷新都可能消耗额度。
- **兼容性**　旧清单保持原义。不认识新增贡献的旧宿主会明确拒绝。P5 绘制支持事件时间锚定、形状、上下位置、颜色和标题或值，暂未开放任意脚本绘制、编辑用户图形或跨包服务。行情供应商、应用市场、持续推送事件与实盘交易均不在本阶段范围内。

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
