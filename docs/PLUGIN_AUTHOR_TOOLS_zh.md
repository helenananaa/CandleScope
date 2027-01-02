# 公共扩展作者工具与兼容性

本页适用于 [#1064 公共扩展本地预览](PLUGIN_PUBLIC_API_zh.md)，保留 [#1063](PLUGIN_COMPOSITION_zh.md) 和 #1058 的已有工作流。仓库仍使用 `hostApiVersion: 2` 和 `candlescope.unified-plugin/1`。应用版本号相同的两个构建可能支持不同的可选字段。安装前用目标构建的工具复核。正式市场、正式签名和用户配置的信任设置均保持原样。

## 在空目录开始

构建者在完整的 Git 检出中执行 `python backend/scripts/build_plugin_tools.py dist/plugin-tools`。输出目录必须是新目录。构建器只选择已纳入 Git 的文件，检查 SDK 版本，并为两个 wheel 写入元数据、许可证和逐文件摘要。两者的预览版本均为 `0.2.1+extensions.1064`。不需要上传到包索引。

作者只需取得经核对的两个 wheel。以下命令在 Windows PowerShell 运行。当前目录只有这两个 wheel，示例中的 `python` 指向符合本版隔离要求的 64 位 Python 3.12。第一次安装需要能取得依赖。已有本地依赖目录时可向 pip 传入 `--no-index --find-links`。

```powershell
python -m venv .venv
$python = ".\.venv\Scripts\python.exe"
$wheels = @(Get-ChildItem -File -Filter "candlescope_plugin_*-0.2.1+extensions.1064-py3-none-any.whl" | ForEach-Object FullName)
& $python -m pip install @wheels
& $python -m pip check
$cli = ".\.venv\Scripts\candlescope-plugin.exe"
```

## 先验证一个新指标

上面安装步骤结束、`$cli` 指向作者工具后即可运行。命令不需要账户、API 密钥或正式行情。默认模板自带三个指标，报告会列出输入、缺值、输出摘要和断点恢复情况。

```powershell
& $cli create smooth --plugin-id studio.smooth --name "Smooth candle study"
& $cli doctor smooth
& $cli dev smooth --once
& $cli test smooth --report preview.html
& $cli reference --output reference.html
```

用浏览器打开 `preview.html` 查看结果，打开 `reference.html` 找接口与示例。省略 `--once` 可以持续监视保存，输入 `r` 重放最近通过的版本，输入 `q` 退出。报告须使用源码目录以外的新文件名。修改递推公式、时间锚点与多来源时点对齐可参考[计算图示例](../packages/candlescope-plugin-sdk/docs/computation.md)。严格历史只接受经核验的固定输入和有界计算。

### 签包和交审

核对作者、组件、许可和清单后，在项目目录外生成并妥善保管自己的作者密钥。示例中用空闲文件名交审刚创建的 `smooth`，不要提交或分发私钥。

```powershell
& $cli keygen --key author.key --public author.json
& $cli build smooth smooth.cspkg --key author.key --publisher studio
& $cli publish smooth.cspkg review --key author.key --display-name "Studio"
```

`publish` 在本地建立独立审核目录，默认使用保留的示例域名。它不会上传、签署市场索引、写入应用信任设置或自动授予权限。独立维护者以另一身份审查。市场仍不接收隔离作者页面或 Node 模块。作者直接分发的签名包需要用户核对指纹。详见[发布流程](../packages/candlescope-plugin-sdk/docs/author-workflow.md)。

### 两个插件组成研究工作台

```powershell
& $cli create source --template research-source --plugin-id lab.signals --peer-id lab.ranking
& $cli create ranking --template research-board --plugin-id lab.ranking --peer-id lab.signals
& $cli check source ranking --strict --lock-out sources.lock.json
& $cli check source ranking --strict --locked sources.lock.json
& $cli test source ranking --commands --report research.html
```

前四条命令创建两个项目、固定组合并复核原始内容。最后一步在具备受限运行环境的 Windows x64 上执行服务、命令与撤权。源码和签名制品各有独立的锁。查看实际界面时使用两个独立身份签包，给 `source` 的构建加入 `--include-python-sdk`。进入发布者预览，按顺序安装、核对指纹、分别批准所需方法。打开实时图表的视图菜单，选择 **Cross-market lab**，在排行和时间图上分别启动视图。收起再展开面板应保留当前筛选与订阅，停止订阅后须由用户再次启动。见[隔离视图](../packages/candlescope-plugin-sdk/docs/isolated-views.md)。

## 分页数据场景

以下示例需要通过校验的 Windows x64 Node.js 24.22.3。运行 `doctor` 检查所选来源和摘要。有对应本地文件时可用 `runtime-prepare .\node.exe --user` 准备用户副本。

```powershell
& $cli scan-support
& $cli scaffold --help
& $cli scaffold activity --template paged-activity-ts --plugin-id demo.activity --name "Activity"
& $cli fixture pages pages.json
& $cli check activity --strict
& $cli lab activity --scenario pages.json
```

换用 `--template paged-activity` 可生成同一契约的 Python 入口。初始读取应为 5 页和 30 条，推进一个 UTC 日后增量读取 1 页，越界请求应返回 `INVALID_RANGE`。`lab`、`lab-pair` 和 `lab-graph` 会在实验室内真正启动示例入口。`lab --watch` 支持连续保存、用 `r` 重放最近一次通过的包、用 `q` 退出。场景文件、签名密钥和输出包必须留在作者项目目录外。实验室不会使用用户的供应商凭据。

## 两个项目如何一起升级

```powershell
& $cli scaffold service --template metrics-service --name "Metrics" --plugin-id demo.metrics --peer-id demo.desk
& $cli scaffold desk --template metrics-desk --name "Desk" --plugin-id demo.desk --peer-id demo.metrics
& $cli check service desk --strict
& $cli lab-pair service desk
```

`check` 可同时接收多个源码目录、清单或 `.cspkg`。目录会经过实际打包器的路径和大小检查，目录和制品还会校验数据、主题布局、历史档案和日历。单独传清单时，`manifestOnly` 会列出无法核验入口文件的包。`activationOrder` 是加载顺序，`links` 说明协商协议和失败原因。可选服务不可用时输出 `incompatible`。使用 `--strict` 会同时返回退出码 2。强制依赖缺失或循环始终失败。静态预检不能替代进程启动、宿主授权或供应商验收。

复制 `service` 为 `service-next`，只把新目录的清单版本改成 `0.1.1`。此时 `desk` 仍要求精确版本 `0.1.0`。先确认预检给出 `SERVICE_VERSION`。确认新实现保持原业务语义后，给 `desk/manifest.json` 内每个 `service-use/1` 的 `configuration` 都补上 `"beforeVersion": "0.2.0"`，保留原 `version`。再运行以下命令。

```powershell
& $cli check service-next desk --previous service --strict
& $cli lab-pair service desk --upgrade-to service-next
& $cli lab-pair service desk --commands
```

- `--previous` 按从旧版到候选版的方向列出能力变化、增加、移除和修改的贡献 ID。授予者和实际使用方仍由宿主核对。
- `lab-pair` 仅接受受限、零额外权限、无硬依赖的 Python 或合格 TypeScript 提供包与声明式消费包。每次使用两个一次性发布者签名、独立临时目录、内存收据和真实服务调度。`--upgrade-to` 只演练同一提供者的更高兼容版本，复用桌面的试运行和回退路径。出现新实例时原审批失效，实验室重新审批并执行同一组调用。默认不执行命令。`--commands` 会额外执行模拟工作区中明确声明的测试命令，不连接交易账户。
- 示例协商协议 2。使用 `--upgrade-to` 且未开启命令时，旧授权失效数为 3。`calls` 与 `upgrade.calls` 可比较行数和结果摘要。退出前检查订阅、任务、等待者和进程都已释放。`funding-rates` 和 `funding-board` 模板可用同样方法联调单字段实时分享。
- 精确版本的旧包保持原匹配规则。可选范围是 `[version, beforeVersion)`，仅允许稳定三段版本，不能跨主版本。发布破坏性变化时提高服务协议或更换导出 ID，并收窄或结束原范围。版本满足还需核验双方身份、输入输出、单位、资产、授权范围和协议交集。硬依赖继续使用精确版本。更换制品必须重新确认。重启产生新实例后只可按[仍有效的只读决定](PLUGIN_COMPOSITION_zh.md)重新授权，原连接票据不会复用。

## Linux 下的离线预检

从安装了两个 wheel 的独立虚拟环境运行以下命令。预检可以在不启动宿主的情况下完成。即使静态检查通过，涉及进程和系统权限的功能仍需在目标桌面验证。

```bash
.venv/bin/candlescope-plugin scaffold service --template metrics-service --name Metrics --plugin-id demo.metrics --peer-id demo.desk
.venv/bin/candlescope-plugin scaffold desk --template metrics-desk --name Desk --plugin-id demo.desk --peer-id demo.metrics
.venv/bin/candlescope-plugin check service desk --strict
```

## 构建并验证签名包

```powershell
& $cli keygen --key demo.plugin-signing.key --public demo.pub
& $cli build service service.cspkg --key demo.plugin-signing.key --publisher demo.author --include-python-sdk
& $cli inspect service.cspkg
& $cli check service.cspkg desk --strict
```

仅对 Python 入口使用 `--include-python-sdk`。TypeScript 模板自带适配器。私钥只由作者保存，使用独立可信渠道向安装者提供发布者身份和 `hybrid1:…` 指纹。`inspect` 和 `check` 不写入信任。真实安装仍需从桌面[独立发布者预览](PLUGIN_LOCAL_PUBLISHERS_zh.md)逐包审批。组合安装时可以同时选择各个签名包和相应的制品锁文件，在同一窗口分别核对后确认。模拟签名或实验室的审批不具备安装效力。

## 图表和数字输出

参考[双曲线样例](../examples/unified-plugins/layered-releases/manifest.json)与[英文契约](../packages/candlescope-plugin-sdk/docs/composition.md)。`numericOutputs` 显式把 `value` 和每个图层的绘图 ID 映射到包内唯一的贡献 ID。它只适用于同一入口持有的、声明了实际发布时间的本地序列。宿主根据签名清单派生数值字段，不改变原制品。派生后贡献总数不超过 16 项。

| 层 | 字段和单位 | 独立标识 | 能用在哪里 |
| --- | --- | --- | --- |
| 主线 | `activity`，指数 | `score` | 图表、按收盘触发的本地警报。批准相应历史档案后可回放和回测 |
| 柱线 | `count`，帖子数 | `mentions` | 同上。`leaders` 扫描器还可用此列作实时或历史筛选 |
| 填充、标记 | 仅展示 | 无 | 不生成可执行的数值输入 |

以 UTC 开盘时刻判断当时已知的修订，`availableAtMs` 晚于决策时刻的值不可见。样例两列的有效期都是 30 日，达到截止时刻即失效。空值保留为空，线段不得跨过缺口。回放中多条曲线只显示都已经取到的前缀。没有时间证据的实时计算不能用于严格历史。另一插件如需实时消费，仍须由提供者通过 `series-export/1` 显式导出单个字段，声明使用方、许可和资产，用户单独批准。仅实时授权不允许跨包读取历史。如需收盘警报或历史，双方须显式选择[扩展的分享范围](PLUGIN_SERVICES_MARKET_zh.md)，历史还要单独核验提供方档案。

## 支持矩阵

| 能力 | Windows x64 本地预览 | 其他环境及限制 |
| --- | --- | --- |
| SDK、清单、顺序和兼容性预检 | CPython 3.11 至 3.14 及本版工具包 | wheel 要求 Python 3.11 及以上。WSL Ubuntu 22.04、Python 3.12.13 安装相同 wheel 后完成模板、协议、锁定组合与两份 Windows 演示包的指纹复核。未验收 Linux 桌面沙箱 |
| 受限 Python | 本版校验通过的解释器，含分页、HTTP、WSS、双包演练和方法工作区 | 网络测试使用合成响应。沙箱或运行时不匹配时停止 |
| 受限 TypeScript | 通过校验的 Node.js 24.22.3，`activity-scan-ts`、`paged-activity-ts` 和 `shared-releases-ts` | 单一零权限入口，已公布数值序列、其指标、扫描器及显式导出字段。不能借此启用任意 Node 模块、联网或方法提供者 |
| 纯数据贡献 | 日历、消费端看板、工作区、经宿主控制的练习模板 | 模板能生成不代表已具备权限。练习模板不进入双包实验室 |
| 桌面与分发 | [Windows 解包预览和验证范围](PLUGIN_PUBLIC_API_zh.md) | 正式安装版、macOS 桌面、官方市场和实盘执行均未由此开放 |

[升级与恢复](PLUGIN_UPGRADE_RECOVERY_zh.md) · [离线场景](PLUGIN_DEVELOPMENT_LAB_zh.md) · [市场连续性](PLUGIN_MARKET_UPDATES_zh.md)

## 诊断本机并联调多个作者

这一组命令在已装好这两个预览 wheel 的新目录执行。只需作者工具，不需要应用的用户目录或生产密钥。

```powershell
& $cli doctor
& $cli scaffold provider --template shared-releases-ts --plugin-id demo.feed --name "Published series" --peer-id demo.board
& $cli scaffold board --template release-desk --plugin-id demo.board --name "Dashboard" --peer-id demo.feed
& $cli scaffold service --template metrics-service --plugin-id demo.metrics --name "Metrics" --peer-id demo.desk
& $cli scaffold desk --template metrics-desk --plugin-id demo.desk --name "Desk" --peer-id demo.metrics
& $cli doctor provider board service desk
& $cli check board desk --pool provider --pool service --strict --lock-out inputs.lock.json
& $cli check board desk --pool service --pool provider --strict --locked inputs.lock.json
& $cli lab-graph provider board service desk --report graph.html
```

`doctor` 不启动插件，列出当前环境、支持的声明、版本、协议、隔离与资源上限、所需权限、激活前检查结果和缺失的服务。契约摘要用于对照本机 CLI 与桌面能力，不能代替签名验证。只有真正运行才能证实平台能启动受限进程。若本机缺少受支持的 Node，可将第一项模板替换为 `shared-releases`，使用 Python 版本。其他平台能运行纯声明检查，受限子进程支持仍以实际运行环境为准。

`lab-graph` 接收 2 至 16 个参与服务的零权限项目，一次最多 64 条链接。每个项目在临时配置内使用独立测试身份。走桌面的组合事务与受限执行路径，在用户默认输入上读取每个服务，打开并关闭订阅，逐项撤销。只有显式给出 `--commands` 时才触发示例命令。不会连接真实供应商，也不接受真实凭据、通用脚本入口、账户或完全信任包。应用中的历史分享仍需用户批准。需要测试一次升级时，可以继续使用 `lab-pair` 的 `--upgrade-to`。

报告由静态 HTML 组成，可以离线打开。调用时间包括审核和撤销，仅供定位慢步骤。每行给出参与方、服务、数量、结果摘要和耗时，跳过的命令单独标记。失败阶段为 build、resolve、worker、start、activate、discovery、exercise 或 revoke。可以用 `doctor` 和 `check --strict` 进一步定位。报告只能写到新的文件，不能覆盖项目和已有文件。工具不收录响应内容、会话凭据或用户路径。详情见 [SDK 文档](../packages/candlescope-plugin-sdk/docs/composition.md)。
