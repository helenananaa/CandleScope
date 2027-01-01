# P8 练习账户与逐笔演练

[公共扩展总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [账户与交易决策](adr/ADR-PLUGIN-005-practice-extensions.md) · [P8A 只读账户](https://github.com/helenananaa/CandleScope/issues/1052) · [P8B 交易演练](https://github.com/helenananaa/CandleScope/issues/1053) · [SDK 契约](../packages/candlescope-plugin-sdk/docs/practice.md)

**可以试什么**　插件作者可以声明账户卡和现货演练模板。用户选择本次要显示的账户与栏目，手动输入假设成交价。应用负责读取、计算、逐笔确认、记账和展示。插件本身没有可执行入口，拿不到余额、持仓、密钥或确认凭据。

| 账户来源 | 可查看 | 可写入 |
| --- | --- | --- |
| 本机预览配置中新建的普通练习账户 | 选中的资金、持仓或成交 | 无。即使选择带交易模板的插件也保持只读 |
| 该配置的专用隔离演练账户 | 同上。首次创建有 10,000 模拟 USDT | 单独开启模拟下单，每笔经系统确认后才能改变演练账本 |
| 手工账户、归档账户、其他配置、远端或实盘账户 | 不列入选择器 | 无 |

## 试用

Windows x64 解包版使用专门的发布者预览配置。首次使用时选择一个**尚不存在**的目录，以后使用同一路径可查看同一账本。下面的 PowerShell 命令从可执行文件所在目录运行。关闭该应用并退出这个 PowerShell 会话后，常规启动仍使用原有配置。

```powershell
$env:CANDLESCOPE_PLUGIN_PREVIEW_ROOT = Join-Path $env:LOCALAPPDATA 'CandleScope Exercise Preview'
.\CandleScope.exe --publisher-preview --practice-extensions
```

使用配套的本地便携预览时，直接打开 `CandleScope P8 Preview.lnk` 或 `Launch P8.cmd`。二者都指向同级 `p8` 程序和单独的 `p8-profile`。首次启动才会创建这个配置。运行新预览前先退出正在使用同一预览配置的窗口。

1. 在「设置 → 插件与扩展 → 安装插件」选择一个签名包。按照[独立发布者审批步骤](PLUGIN_LOCAL_PUBLISHERS_zh.md)核实发布者、插件 ID、完整指纹和授权范围。两份样例可单独安装。外部安装包的指纹必须通过独立可信渠道核实。
2. 在「我的插件」打开「练习交易台」。[只读样例](../examples/unified-plugins/practice-balance)可先只勾选「资金」，点击「允许读取 15 分钟」。查看可用资金后撤销，检查旧数据消失。要换账户或修改栏目，先撤销再选。选中普通练习账户时不会出现下单表单。
3. 打开[交易模板样例](../examples/unified-plugins/practice-ticket)。选择「隔离演练账户」，至少勾选「资金」和「持仓」并授权。点击「开启 5 分钟模拟下单」。选中买入和 BTC，数量填 `0.005`，假设成交价填 `60000`，点击「核对订单」。
4. 初始账本应预览成交额 300 USDT、手续费 0.3、合计支出 300.3，预计可用资金从 10,000 变为 9,699.7。当日剩余额度预计为 4,700。预览期间左侧账户仍是原值。若改用 `120000`，金额超过样例的单笔上限，不能进入确认。
5. 点击「打开系统确认框」，先取消一次，账户应保持原值。再重新核对一笔，检查发布者、交易方向、数量、假设价格、费用、账户、有效期和提案编号。默认按钮为取消。选择「确认演练成交」后才有一条模拟成交和 0.005 BTC 持仓。余额与权益为 9,999.7，持仓占用 300，可用 9,699.7。
6. 点「暂停全部演练」可使待确认提案失效，并关闭该配置所有作者的下单权限。暂停跨重启保留。解除暂停后需要重新开启下单。已成交记录不会回滚。关闭或卸载插件后仍可从插件中心的「练习交易台 → 操作记录」查看已提交结果。

**结果不明确时先查记录。** 超时、断线、窗口关闭或应用意外退出后，先核对提案编号和订单号。不要根据余额暂时未更新就立即再下一笔。系统不会自动重发。存储错误会阻止继续下单，须保留原文件并恢复本地存储，重启后再核对。切勿通过删除账本或重装插件处理未确认状态。

## 支持矩阵

| 环境 | 行为 |
| --- | --- |
| Windows x64 正式打包路径的本地解包预览，独立配置和练习开关同时生效 | 支持本机独立发布者的纯数据包。宿主、系统凭据库和后端管理会话都须可用 |
| 仅开启普通发布者预览 | 可以查看安装审核，不能启用练习扩展 |
| 常规启动、安全模式、开发包、市场安装、单独网页、未配套桌面主进程 | 不提供执行权。浏览器在测试宿主取得管理会话也无法直接确认 |
| macOS、Linux、Windows ARM64 | 本阶段未开放，未做这些环境的原生确认验收 |
| 交易所账户、实盘、自动下单、外部撮合、杠杆、卖空与挂单 | 不支持。旧 Paper/Live Broker 持续退役 |

本次本机预览的主程序没有 Windows 代码签名。插件包使用独立的双签名审批，与程序代码签名分开。宿主界面走应用语言目录，系统确认框对中文使用中文，其他语言使用英文。演练无须交易所密钥、真实账户、外部报价或付费额度。应用现有的行情功能仍可能联网。

## 宿主契约

- **包与身份**　每包恰好一张 `practice-account/1`，至多一个 `practice-ticket/1`，共用同一 JSON 数据入口。激活绑定独立发布者、签名指纹、版本、制品摘要、代次和实例。禁止代码、权限、命令、依赖、服务拼装和跨包调用。切换授权、停用、撤销、升级或重启后旧授权不能继续使用。恢复旧版本也须重新取得有效授权。
- **数据范围**　读授权最长 15 分钟，仅限选定账户和栏目。一次读取使用同一原生账本快照和估值观测。展示 UTC 截止时间、计价币种、资金，最多 32 条持仓和最近 20 条成交。缺失估值用空缺表示，普通账户标示陈旧或不可用状态。演练账户使用本地最后一次假设成交价。后台每 2.5 秒复核状态摘要，聚焦也会检查。该请求不返回账户明细，失去授权、账本修订变化或服务不可用时清除过期结果。打开页面不自动读取资金。
- **授权与额度**　下单最长 5 分钟，提案最长 60 秒，不能跨授权截止或 UTC 日界。使用 UTC 毫秒和单调时钟同时限制期限。数量和价格为正十进制字符串，整数和小数各最多 8 位。每笔名义金额至少 1、至多 1,000 USDT。作者可以收紧上限，样例为 500。每个独立账本每日累计成交额上限 5,000 USDT，买卖均计入，不含手续费。按 0.1% 收费，滑点为零，禁止借贷，买入需要覆盖费用，卖出需要足额持仓。所有插件共享演练账本和额度。
- **预览与确认**　[宿主](../backend/app/plugins/capabilities/practice/desk.py)复核授权后在 SQLite 保存点内调用[原生练习撮合](../backend/app/trading_accounts/rehearsal.py)，预览回滚，保留提案。UI 用定点整数复核经济条款。[桌面主进程](../frontend/desktop/practice-confirmation.mjs)向受管理的本机后端重新取回提案，按 SDK 规范重算摘要。渲染器只传提案引用和语言，不能指定系统窗口文案、收款方或成交参数。额外的确认凭据不下发渲染器。
- **提交与恢复**　确认时重新验证签名授权、实例、提案、时限、账户、额度及账本修订，重新撮合并核对条款。账本和回执同事务提交。重复确认同一已提交提案只返回原回执。失效、取消、替换、暂停或已被其他成交推进的提案不能提交。新后端接管后旧的未成交提案标记为中断。审计按每页 20 条、序号倒序读取，不含会话秘密。
- **存储与并发**　专用账本位于预览配置的 `platform/unified/rehearsal/practice.sqlite3`，普通账户位于 `data/trading-accounts.sqlite3`，两者独立。常规队列最多 8 个在途或等待请求，另给紧急暂停保留一个名额。暂停不等待发布者元数据检查，在最终提交检查前到达时可撤销暂定的撮合。已提交交易只能查阅。管理请求体上限 4 KiB。HTTP 请求取消时，先等待后台事务结束再释放生命周期锁。

**分批卖出的现金核对**　专用现货账本从初始入金和每笔成交的实际收支、费用重算可用现金。数量与价格各 8 位小数，费率为千分之一，现金最多 19 位小数。分摊持仓成本可能出现循环小数，因此只在核对原生估值时将派生值量化到该精度。成交现金、风险检查和手续费保持精确的 `Decimal`，不使用浮点容差。相差一个最小现金单位也会拒绝并回滚。普通练习账户继续使用自身的核算方式。

下表的内部接口都位于 `/api/v2/plugins/manage/unified/extensions/practice` 下。仅宿主使用，不属于插件 SDK 可调用的方法。

| POST 入口 | 作用 | 额外要求 |
| --- | --- | --- |
| 主入口 | `open`、`grant`、`read`、`revoke`、`arm`、`disarm`、`prepare`、`discard`、`stop`、`resume`、`history` | 本地管理会话、来源、CSRF 和用户动作。读和下单分别验证授权 |
| `/status` | 变更摘要、暂停状态和控制修订号 | 受管理的后台检查，空请求体对象 |
| `/decision` | `inspect`、`decline`、`confirm` | 额外的桌面确认凭据，只接受已生成的提案 ID 和摘要 |

`PRACTICE_NATIVE_REQUIRED` 表示没有合格的系统确认路径。遇到 `PRACTICE_STALE`、`PRACTICE_EXPIRED` 或 `PRACTICE_GRANT` 应刷新并重新核对。`PRACTICE_LIMIT`、`PRACTICE_DAILY_LIMIT` 或原生资金、持仓不足会拒绝本次请求。`PRACTICE_STORAGE` 和 `PRACTICE_UNCERTAIN` 必须先查记录，禁止自动重试。


## Windows 验收记录

本机程序对应 `8b7f13d3d21fb2dc0dc0918c3ed0d6088b411ad6`，从 P7 的 `e8084b08a80ae896b5c38d5b161c5a0fe5a24f4f` 接续。产品版本仍是 1.2.0。环境为 Windows 11 x64、CPython 3.12.16、Node.js 24.22.3、Electron 43.3.0、Chrome 159.0.8154.113 与 Playwright Core 1.56.1。校验过打包版本号、13 个变更 Python 文件和预览策略。没有上传、合并、签发正式程序或连接真实交易账户。

| 交付物 | 本次 SHA-256 |
| --- | --- |
| `CandleScope.exe` | `613b910c8ebd9956814a0b3e501d4d02083212ab7017d0a28e22cfc231dabdda` |
| `resources/app.asar` | `9dbc5f6fe6d46baab792b8243a986e83cfecd0b18bdf0e48d30668dcf4148262` |
| 交付版宿主信任策略 | `d0cbc89afa976e5d041097a263e7a84501dc30e8afd12e74e08853b96192fbfd` |
| `practice-balance-0.1.0.cspkg` | `0e45acf50a143ccce30434a37cfea2883b64baf987c2fc0b47d467b03cba09ec` |
| `practice-ticket-0.1.0.cspkg` | `4d1c3c2d84846838afbc6be64c7aac2d2eec53a089bbe934adb175c9a873d7c2` |

### 桌面与独立签名

先使用 [独立发布者验收脚本](../frontend/scripts/desktop-publisher-smoke.mjs)的 `--practice` 模式生成两组临时密钥，分别构建和核实对应样例。打包修订后使用固定摘要的原验收记录和同一对安装包重验。测试配置与供用户试用的目录不同。私钥不随包分发。重做测试会产生新的临时发布者，文件摘要也会改变。

- 在交付目录上完成 [12 步实机检查](../frontend/scripts/desktop-practice.mjs)。仅打开发布者预览时禁止激活。分别批准两个作者时不读账户，不会生成提案。只读卡只授予资金后看不到持仓与成交，撤销后余额消失。
- 在同一独立配置另建资金为 4,321.12 USDT 的普通练习账户、一个手工账户和一个已归档账户。只有前者出现在普通账户选择中。带模板的卡显示只读。测试结束后直接查询该普通账本，保留唯一的初始资金流水，没有订单或成交。
- 隔离演练账户先拒绝 600 USDT 的超限提案。再按上述 300 USDT 例子核对预览，通过 [Windows 原生窗口](../frontend/scripts/desktop-practice-prompt.ps1)先取消、再确认一笔新提案。自动化只对该测试进程和对应提案执行操作。第一次余额不变，第二次恰有一笔成交，手续费和可用资金符合预期。另一个未确认提案被全局暂停作废。重启后仍暂停且无自动读取。卸载后可以查看回执，已核实系统凭据库没有遗留本次发布者许可。
- 本轮共 7 次账户读取、4 次提案请求，含拒绝请求。实测从点击模板读授权到余额显示 512 毫秒，首次成功核对至显示提案 63 毫秒。两者都是单次 UI 观测，不构成性能承诺。
- [源码集成](../backend/tests/test_extension_practice.py)中的固定种子 `1053` 对三个合成资产做 18 个模拟日、252 次提案。用独立整数参考模型逐笔核对，234 笔成交、18 次取消。重复确认 234 次均返回原回执。重启核实 15 页操作记录。再用交付目录中的交易服务、练习宿主和 SDK 对照独立 Decimal 计算，同样得到总手续费 `13.6483705276232197432` USDT、可用现金 `9389.1395771092815402568` USDT。另测 `1 × 97` 和 `2 × 102` 分批买入、卖出 `1 × 102` 后再按 61 卖出 1 单位，可用现金从 `9800.597` 变为 `9861.536` USDT。篡改一个最小现金单位的故障注入会回滚。

### 兼容性与复核

- 在同一解包目录上复测 [P3](PLUGIN_LOCAL_PUBLISHERS_zh.md) 13 步、[P4](PLUGIN_RELEASE_HISTORY_zh.md) 8 步、[P5](PLUGIN_PRESENTATIONS_zh.md) 9 步与 [P7](PLUGIN_SCANNERS_zh.md) 8 步，分别覆盖作者审批及恢复、发布历史、共存展示、Python 和 TypeScript 的扫描与时点对比。P7 复测使用已核验的 Windows x64 Node，发生 3 次实时扫描、6 次历史查询、0 次单项回退查询。练习包本身没有 Node 依赖。
- [P6](PLUGIN_SERVICES_MARKET_zh.md) 离线市场 9 步通过，6 个展示单元、8 次读取、0 次远程请求。另建同一提交的临时测试程序，主程序和 `app.asar` 均与交付版逐字节一致，单独加入离线测试市场公钥的宿主策略 SHA-256 为 `bbab3e9b1fd71c428c416cba8d70cde606f9b175b89d017b85143e6041d1facd`。交付程序没有此测试市场公钥。共 47 步先前阶段的桌面复测，和 P8 的 12 步分开计数。
- 前端 6,318 项功能检查和单独的性能测试通过，跳过 1 项 POSIX 迁移用例。桌面进程测试 174 项通过，跳过 1 项 POSIX 进程组用例。两套 TypeScript 配置、变更文件 ESLint、插件边界、前端架构、30 种语言、样式与级联层检查通过。SDK 470 项通过。
- 最终相关后端复测 228 项通过，含 27 项 P8 专项检查、账户与模拟、独立发布者脚手架、权限与账本故障、Chrome 集成及退役回归。将资源泄漏和无法上报的异常警告视为错误后通过，另有 Starlette 与 FastAPI 的 4 条弃用提示。独立 Chrome 检查中只有一次预览，直接确认返回 HTTP 403，暂停时中断迟到的读取。单次首次显示账户为 49 毫秒、首次显示提案为 18 毫秒。停用后无可用授权，原生账本没有新增订单或成交。
- 程序目录外同级 `p8-demo` 中保留两份签名包、指纹核对说明、账户和按字段授权的截图、提案、成交及操作记录截图。桌面步骤与兼容性明细分别在 `Windows-QA.json` 和 `Windows-compatibility.json`。这些都是本机产物，不随源码提交。

### 如何重验

1. 安装本分支后端和前端测试依赖。运行 [SDK 清单测试](../packages/candlescope-plugin-sdk/tests/test_unified_practice.py)、[宿主测试](../backend/tests/test_extension_practice.py)、[界面模型测试](../frontend/src/features/plugins/__tests__/practiceModel.test.ts)与[桌面确认测试](../frontend/desktop/practice-confirmation.test.mjs)。后端的 `plugins` CI 阶段已包含练习扩展测试。
2. 在具备 Chrome 与 Node 的 Windows 测试环境，仅对本次测试进程设置 `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1`，运行 [浏览器测试](../backend/tests/test_public_studies_browser.py) 的 `test_browser_practice`。未打开该测试开关时此项会跳过。浏览器不注入模拟系统确认。
3. 在交互式 Windows 桌面准备本分支打包的 `CandleScope.exe`、后端 Python 和 `playwright-core@1.56.1`。从 `frontend` 运行下方命令，传入绝对路径，输出目录必须尚不存在。测试会自动核对并操作它自己创建的两次系统确认。仅在专用测试配置执行。

```powershell
node scripts/desktop-publisher-smoke.mjs --practice --out $freshOutput --executable $exe --python $python --playwright-module $playwright
```

需要沿用原测试包时，可追加 `--practice-receipt $previousReport --practice-receipt-sha256 $pinnedDigest`。传入上次通过验收的 JSON 报告、独立保存的报告 SHA-256 小写十六进制值，并把相应的两份签名包留在原报告同一目录。脚本仍会核对原发布者、指纹和两个摘要。不要使用来自未知发布者的验收记录。
