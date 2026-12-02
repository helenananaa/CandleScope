# UI 与 agent 能力覆盖清单

2026-10-08。已补上上一轮列出的领域入口缺口，实际目录以各窗口的 app_commands 为准。业务能力、授权、文件大小和运行验证仍有边界，不能承诺任意用户操作、任意输入都与 AI 完全等价。

## 已接入领域动作

| UI 范围 / 命令组 | 控制入口 | 保留的条件 |
| --- | --- | --- |
| 桌面页面 | app_open：market/strategy/backtest/replay/local，窗口发现和截图 | 固定同源页面、窗口身份；无任意地址或系统命令 |
| workspace | 工作区 CRUD、启用布局、分拆/关闭/交换/最大化、比例、锁、历史、session、价格轴、链接组、策略模式、窗口拓扑 | 容量/功能开关、布局锁、CAS；通用布局可达启用的 16 图，专用原子 configure 上限四图 |
| chart:<cell> | 标的/周期、刷新/重试/分页、定制周期、图形参数、时间范围/锚点/光标、指标 CRUD/参数/脚本/重算、当前 K 线与缓存状态 | 既有 session/指标能力检查，查询限 500 根；提供数据图表与回放使用各自 runtime |
| indicator-catalog:<id> | 目录、搜索/tab、预设添加、自定义预设保存/删除、市场研究项 | 自定义能力、语言/安全模式与 support 检查；不自动开启 unsafe |
| drawings:<cell> | 规范文档批量创建、几何/样式、删除/清空/排序、选择、历史、工具/显示/偏好及斐波那契默认参数 | pane/scope/session/revision、原子预检、既有发布/保存/历史；回放 review 绘图禁止编辑 |
| panels:<cell>、研究/本地/回放面板组 | 打开延迟加载的指标、设置、提醒、策略、报告等，随后重新发现 | 实例 ID 防止多图同标的面板重名；页面挂载及模式检查 |
| export:<cell> | 打开/关闭预览、导出选项、返回图像文件引用 | 原预览、绘图租约与二次校验；预览完成不等于文件已生成 |
| alerts:<id>、alert-notifications | 目标选择、表达式/草稿/测试/保存、规则开关/删除、历史筛选/确认、通知权限/声音、通知关闭/跳转 | 原规则验证、树深预算、当前目标与确认；浏览器/系统通知策略继续生效 |
| settings、maintenance:<id> | 外观/语言/缓存偏好、代理/路由/测试/保存、交易所诊断、GC 计划/执行、vacuum/修复/缺口扫描/刷新 | 维护需确认；后端 GC 使用原服务重新检查当前策略和引用，并非无条件执行旧预览 |
| data-workbench:<id>、manual-history:<id> | 库存筛选/刷新/分组、起始时间下载草稿、计划/启动/取消/检查、归档、集合保护释放 | 不提供 end_ms；计划哈希、状态、开关、服务端保护，释放需确认 |
| watchlist | 列表/标的 CRUD、次序/布局、等级、价格查询/排序、JSON 导入导出 | 规范标的身份、至少一列表；导入需确认，订阅结果需查服务器 |
| data-library、dataset-management:<id> | CSV/项目导入、库/版本/质量、改名/归档/比较/激活、可恢复垃圾箱、导出 | 数据 epoch、任务取消、原领域验证；完整项目组捕获/恢复设置、绘图、分析事件 |
| local-analysis、analysis-csv | 分析事件编辑/删除/定位/筛选/导出、损坏状态重置、CSV 映射/时间解析/导入 | 数据身份、存储验证、CSV 哈希/去重与时间解析；重置需确认 |
| strategies:<scope>、native:<scope>:<mode> | 策略实例 CRUD、草稿/语言/模式/日期/账户、准备/启动/取消、保真模式、执行数据、附加上下文/库文件、历史选择、导出 | 引擎与数据能力、运行状态、数据 epoch、执行文件验证；ack 不证明引擎成功 |
| 原生报告/比较/回放组 | 比较候选/指标、历史报告、表格分页/选择/图表定位、报告文件、增量回放创建/步进/播放/暂停/seek/快照/恢复 | 已列出的对象、回放 revision、当前模式和状态 |
| host-strategy:<scope>、host-chart-strategy:<scope> | host 草稿/模板/源代码/保存/配置/运行/准备/观察、视图与高级研究；交易结果查询/定位 | 原 draft/session/attachment 归属、诊断、保存和运行生命周期 |
| host-strategy-result:<scope> | 研究页（策略/回测窗口）结果：inspect 的 summary（总收益、净盈亏、已实现盈亏、最大回撤、交易次数、胜率等，按报告原值，比例不换算成百分数）；`tab` 切换概览/交易/详情；只读 `report {section, offset, limit}` 分页读取 trades/fills/orders/rejectedOrders/equity | 只读当前显示的结果和面板自己的标签状态；不运行、不保存策略；失败或未完成时不提供；带 runId、stale 与报告哈希 |
| backtest、backtest-chart、python-studio | Run/Study/revision/review bridge、源/数据/范围/草稿、导出、导航；Python 模板/文件/ZIP/检查/冻结/烟测/信任确认 | READY/advancedEnabled/busy、快照身份；Python 信任独立授权，不通过通用 revision JSON 授予 |
| research、research-panels、local-panels | 来源/模式/数据抽屉、周期与面板 | 当前数据源、提供数据运行时及 capability policy |
| preparation:<id> | 检查/刷新/重试/取消/缓存释放、预算/预取/清理、打开结果 | 状态、STARTING/取消检查、服务端引用与所有权；只有取消可中断在途普通动作 |
| training-hub | 列表/筛选/翻页、严格草稿/计划/创建/删除/继续、库存、GC 计划/确认/执行、rehydrate | setup evaluation、能力、确认、代次与存储保护 |
| replay-initial-market | 目录/过滤/选择、领域生成的降级确认 | 目录 epoch、可用性；先 prepare，不能用自带 confirmed 跳过检查 |
| replay、回放工作区/面板组 | 控制权、播放/暂停/速度/步进/推进/结束、轨道/等级、模拟账户交易/预览/审计、公开历史簿、布局/指标/绘图/周期/侧栏 | ownership、view revision、payload、公开投影；不读取内部未来数据 |
| replay-integrity、replay-results:<id> | 规则/时间揭露/资金/费用/杠杆/funding、标记、review/分叉、训练交易定位、报告 JSON/CSV | 策略/挑战限制、公开投影和披露过滤、事件/状态；账户为模拟账户 |
| plugins:<cell> | 管理/声明命令/设置、市场与版本、安装准备/审查/确认、状态/权限/信任、用户文件、paper kill switch、实盘预览/确认/提交/撤销/核对/审计 | 声明贡献及插件 schema/权限/信任；信任需 app.trust，实盘需 app.live，默认关闭 |

## 协议和产品边界

1. 显式白名单复用 UI/领域动作。没有任意 JavaScript 求值、主机路径访问、凭证录入或系统操作工具。插件声明的命令继续经过插件平台权限和参数检查。
2. 写操作需要 requestId 与当前 contextToken；窗口、输入和对象状态冲突会拒绝。普通操作串行，明确取消可中断。异步结果仍需查询 error/job/state，applied 仅表示入口确认。
3. 文件有 SHA256/长度验证、窗口绑定、32 KiB 分块、32 MiB 单文件、128 MiB 总量、64 个引用和 30 分钟闲置过期。重载/关闭清除。UI 允许更大文件时使用原流程，文件大小并不完全等价。
4. 系统通知权限、浏览器用户手势、外部地址和已有权限仍由平台处理。MCP 不能强行获得系统权限。回放与实盘分属不同命令及授权。
5. 本次补齐上述功能入口，尚未逐项验收所有菜单、视觉手势、功能开关组合与真实后端的产品等价性。新增 UI 功能必须同步增加显式控制契约。

## 验证证据

生产 frontend、真实 Electron 窗口/IPC、官方 stdio MCP 和隔离 profile 的样本验收，报告位于 output/control-desktop/2026-10-07T23-52-42-114Z/report.json（UTC；本地日期为 2026-10-08）。20 个阶段通过，renderer 错误 0，退出凭证删除成功。涵盖四图/八条 EMA 和保存、幂等/旧版本拒绝、主窗口命令组 JSON 状态、默认信任/实盘权限关闭、绘图历史、自选文件往返、延迟面板发现、图表预览/绘图租约/文件哈希、策略草稿、运行取消协议与旧 host 模式草稿、研究/回测/回放窗口、CSV 分块传入 renderer 调用原上传库流程、项目文件返回、截图、重载恢复与文件失效。

行情、导入 job/项目和策略状态使用样本服务。它验证桌面与 MCP 链路、字节和 UI 后置状态，不执行真实策略引擎，不证明 CSV 后端算法、项目包完整语义、交易所、实盘订单或完整训练。成功与失败报告均保留；没有在用户账户上试下单、授予插件信任或执行清理。

相关自动回归包括控制/工作区、桌面、SDK、绘图、研究数据、回测、回放及插件/设置/提醒/导出/工作台。类型、修改文件 ESLint、架构与生产构建也需通过。测试与构建不能替代上述业务验收。

最终验证：1821 项相关自动测试通过；类型检查、修改文件 ESLint、零 allowlist 架构检查和生产构建通过。日志保留在 output/control-complete-*.log。

## 真实后端闭环补充验收

2026-10-08，真实后端报告 output/control-real-backend/2026-10-08T00-33-01-312Z/report.json，9 个阶段通过。使用生产前端、真实 Electron/stdio MCP、实际业务服务和已安装引擎。确定性 CSV/市场样本落入隔离数据库；既有 replay_smoke_fixture 仅负责离线启动、数据准备、网络 guard 和关闭不适用的维护任务，没有替换导入/策略/训练响应。所有业务动作来自 MCP，HTTP 读取独立核对后置状态。

| 流程 | 已验证的实际结果 |
| --- | --- |
| CSV 与指标 | 800 根 OHLCV 逐行一致；真实导入 job 和质量记录；EMA 已计算输出 |
| 完整项目 | 导出后删除指标/绘图/笔记并改主题；重新导入后 800 根数据一致，EMA、线段、分析笔记和 light 主题恢复 |
| 原生策略 | 已安装 candlescope-plugin-pyne 0.3.0 + pyne-runtime 0.4.1；真实引擎 COMPLETED，800 根输入、20 笔订单、10 笔交易；报告与后端记录一致，第二次运行实际 CANCELLED |
| 训练 | 创建、选择 BTCUSDT spot、接管控制、步进、买入、推进、卖出、结束；2 笔订单、2 次成交、1 笔平仓；账户审计 PASS、差异为空、账本 reconciliation_delta=0；JSON 报告与后端一致 |
| 退出 | renderer 错误 0，HTTP 失败 0，后端退出码 0，实例连接凭证删除成功 |

修复了验收发现的绘图就绪/恢复入口、项目保存屏障与活跃图表状态刷新、训练创建导航打断控制回执的问题。训练 createRun 确认提交后，需重新发现新页面并检查领域结果；普通 ack 仍不代表业务任务完成。

本轮 1600 项相关自动测试通过（绘图 769、控制 17、研究/本地 101、回测 183、回放 425、桌面 100、适配器 5），类型、修改文件 ESLint、零 allowlist 架构检查与生产构建通过。原 20 阶段桌面样本验收也再次通过，报告 output/control-desktop/2026-10-08T00-33-51-962Z/report.json。日志在 output/control-real-*.log；[可保留的验收摘要](evidence/agent-control-real-backend-20261008.json) 记录输入、构建、报告和运行身份哈希。

这轮训练采用 BAR_CONSERVATIVE / APPROX_PROXY / ONE_WAY；审计验证模拟账本一致性，没有历史精确账户的外部证据。该模式导出报告的可选 account_audit 为 null，显式 MCP auditAccount 返回单独的 PASS 证据。插件目录中的待提交升级源码不等于本次已安装引擎版本。真实交易所/实盘、历史精确/双向训练、安装包接入和逐菜单全覆盖验收仍未完成；相关发布和权限资格不能从此结果推断。成功与失败产物均保留，未修改用户数据库、授予信任或执行清理。
