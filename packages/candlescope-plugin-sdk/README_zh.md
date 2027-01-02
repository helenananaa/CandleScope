# CandleScope Plugin SDK

[创建、预览、测试和本地送审](docs/author-workflow.md) · [自定义公式](docs/computation.md) · [隔离工作台](docs/isolated-views.md)

[English](README.md)

[独立作者工具、兼容范围与多图层数值输出](../../docs/PLUGIN_AUTHOR_TOOLS_zh.md)提供从空目录开始的安装、双包与多包联调、升级演练、签名和平台支持矩阵。

用[公式与多来源对齐 SDK](docs/computation.md)编写递推指标，或使用[窗口指标](docs/window-indicators.md)处理收盘 K 线和已公布数据。参阅[跨包字段授权](docs/services.md)和[组合安装、恢复与运行诊断](../../docs/PLUGIN_COMPOSITION_zh.md)。

**多资产扫描和历史对比**　使用 [Python 和 TypeScript 脚手架](docs/scanners.md)实现相同的字段契约，参阅[示例、时点规则与支持矩阵](../../docs/PLUGIN_SCANNERS_zh.md)。

**练习账户卡和交易模板**　参阅[纯数据包契约](docs/practice.md)和 [P8 试用步骤](../../docs/PLUGIN_PRACTICE_zh.md)。账户由宿主选择并展示，成交需逐笔确认，只有独立演练账本可写。

**事件与面板**　参阅[图表菜单、经济日历与市场热力图](../../docs/PLUGIN_PRESENTATIONS_zh.md)和[SDK 字段规范](docs/presentations.md)。

**跨插件共享**　参阅[成对声明、权限与降级规则](docs/services.md)和[独立发布者、市场签名及撤销演示](../../docs/PLUGIN_SERVICES_MARKET_zh.md)。

**实时图表扩展**　参阅[数值序列与指标接入说明](../../docs/PLUGIN_LIVE_STUDIES_zh.md)和
[完整字段与 Python 示例](docs/live-studies.md)。请搭配本分支的宿主与 SDK 使用，
可用范围以接入说明为准。[公共扩展平台总设计](../../docs/adr/ADR-PLUGIN-003-public-extension-platform.md)还包含未交付能力。

通过[独立发布者预览](../../docs/PLUGIN_LOCAL_PUBLISHERS_zh.md)可用脚手架生成源码，在独立配置中核验、升级与撤销签名包。
统一插件宿主现已接入共同存储、生命周期、管理界面和多入口执行器。
`candlescope_plugin_sdk.unified.study` 提供受限序列与指标入口，清单和依赖检查不执行插件代码。
使用方法和本批限制见 [运行指南](../../backend/app/plugins/lifecycle/README_zh.md)。
[受限 TypeScript 适配器](typescript/series.mts)使用 `candlescope.unified-entry/1`。
[ADR-PLUGIN-002](../../docs/adr/ADR-PLUGIN-002-v2-language-sdks.md) 退役的旧 SDK 保持退役。

## 历史协议参考

下文保留早期 Python 命名空间的协议记录。新开发的公共扩展使用上面的统一入口。

- 顶层继续冻结 `candlescope.script-runtime/1`，服务脚本/指标 runtime；
- `candlescope_plugin_sdk.platform_v2` 新增通用 manifest、贡献点、权限、生命周期、
  取消和有界双向 Host 调用。

两者都通过 stdin/stdout 交换 UTF-8 JSON-RPC 2.0 JSON Lines。进程隔离仍只是依赖和
传输边界，不等同于完整 OS 沙箱。

v1 协议 ID：

```text
candlescope.script-runtime/1
```

Phase 13 的统一发现不会把 v1 bundle/activation 转换成 v2。runtime 作者继续使用冻结的
v1 SDK 和 `.cspkg` 模板，Host 只把已校验 route 暴露成只读
`script-runtime/1` compatibility contribution。发布清单、兼容矩阵和故障排查见
[`docs/v1-compatibility-adapter_zh.md`](docs/v1-compatibility-adapter_zh.md)。

通用平台协议为 `candlescope.plugin/2` 与 `candlescope.host-api/1`。完整契约见
[`docs/protocol-v2.md`](docs/protocol-v2.md)。图表图层、行情读取和 Paper 的模型已从 SDK 删除
（ADR-PLUGIN-002），[`图表分析插件 SDK 指南`](docs/chart-analysis-v2_zh.md) 只作历史记录保留。可运行参考见
[`Hello Command`](examples/platform-v2/hello-command.manifest.json) 和行情 provider 示例。
Platform v2 的 Host、安装器和只服务 v2 的参考插件（Scheduled Notification、Market Scanner、
Sandbox View、Integration Gateway、Paper Broker）已退役（ADR-PLUGIN-001 P4）；基于这些模型的
provider 以统一包运行。SDK 本身仍不授予任何 Host 能力，实际 capability、scope 和信任级别以安装目标为准。

## v1 已冻结能力

- 生命周期方法：`handshake`、`describe`、`analyze`、`executeBatch`、
  `shutdown`；
- 执行前显式协商能力，不支持的能力直接拒绝；
- 类型化 chart context 和 OHLCV batch；
- 源码与执行错误使用结构化 diagnostics；
- 输出使用 CandleScope 拥有的 `candlescope.render/1`；line series 是基础能力，
  histogram 与结构化 render collections 通过附加能力协商；
- stdout 只允许协议响应，日志必须写 stderr；
- 默认单消息上限 16 MiB，重复 JSON key、NaN 和 Infinity 会被拒绝。

Realtime session、宿主数据回调、secrets、交易动作、任意前端 JavaScript 和
marketplace packaging 不属于 v1。sidecar 进程隔离是依赖与传输边界，不等同于
完整安全沙箱；资源和权限策略由 CandleScope host 负责。

需要 marker、hline、fill、背景、K 线着色、signal、strategy report 或 drawing
objects 的插件声明 `render.structured-output/1`，并使用 SDK 的
`RenderCollections`。集合名称和 JSON-only 校验属于公开协议，因此社区 runtime
不需要再维护 CandleScope 私有 serializer。完整字段见
[`docs/protocol-v1.md`](docs/protocol-v1.md)。

## 从 Hello Runtime 开始

安装 wheel 后可直接运行：

```powershell
candlescope-hello-runtime
```

它只接受 `plot(close)`，并返回一个 close line series。完整实现位于
`candlescope_plugin_sdk.examples.hello_runtime`，可作为新 runtime 的最小模板。

前端从 runtime descriptor 动态发现语言，不使用封闭的 runtime ID 联合类型。插件可在
`RuntimeDescriptor.meta.ui.languages.<language-id>` 下提供安全的 editor hints：

```python
meta={
    "ui": {
        "languages": {
            "my": {
                "monacoLanguage": "plaintext",
                "starterSource": "plot(close)\n",
            }
        }
    }
}
```

这只是可选的 JSON 展示 metadata；宿主可以忽略，且绝不会因此加载插件提供的
JavaScript、CSS 或 component。未知语言仍可使用宿主的 plaintext editor fallback。

社区插件应继承 `BaseRuntimePlugin` 并实现：

```python
describe()
analyze(request)
execute_batch(request)
shutdown()  # 可选资源清理，默认空实现
```

使用 `serve_runtime(MyRuntime())` 即可获得同一套有界 JSON-RPC server、握手、
错误映射和 stdout 保护。精确 wire 契约见
[docs/protocol-v1.md](docs/protocol-v1.md)。

## 打包给 CandleScope

Phase 3 不要求社区作者维护 CandleScope 私有适配层。为插件及全部运行时依赖构建
wheel，复制并修改
[`examples/hello-runtime.manifest.json`](examples/hello-runtime.manifest.json)，再使用
CandleScope 的 `scripts/candlescope_plugin.py build` 生成 `.cspkg`。安装器会为每个
bundle 建独立 venv，离线安装 wheel，并用 manifest 中的固定 analyze/execute 结果
探针完成 descriptor 和行为校验。

上面描述的 v1 `.cspkg` 安装器已按
[ADR-PLUGIN-001](../../docs/adr/ADR-PLUGIN-001-one-plugin-lifecycle.md) 退役，CandleScope
现在通过统一生命周期安装插件。插件不能导入 `app.*` 或依赖 CandleScope 源码快照；Host 适配只发生在公开 SDK
协议和 Render IR 上。

`candlescope.plugin/2` 包随 v2 安装器一起退役（ADR-PLUGIN-001 P4）：CandleScope 只读列出已有的
v2 安装并提示更新，仓库命令行也不再构建或检查 v2 包。统一包用
`python backend\scripts\candlescope_plugin.py unified build` 构建；从 GitHub 源码构建用 `v3 build`，
见 [GitHub 接入指南](../../docs/PLUGIN_PLATFORM_GITHUB_INTEGRATION_GUIDE_zh.md)。

安装 SDK wheel 后还可直接运行：

```powershell
candlescope-hello-command
candlescope-mock-exchange-provider
```

`candlescope-mock-exchange-provider` 演示 Phase 10 成对的
`symbol-provider/1`、`market-data-provider/1`，以及有界历史和
`candlescope.stream/1` K 线/全深度 session。provider 输出仍必须回到 Host 拥有的 ingestion 与
存储路径。插件不能获得 `DataManager`、用 live handle 读取 replay、注入任意前端代码，也没有
direct network/filesystem、secrets、账户或交易能力。

## 开发门禁

```powershell
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
python -m build
python scripts/package_smoke.py --dist-dir dist
```

`package_smoke.py` 会把构建出的 wheel 离线安装到全新临时 venv，通过真实 console entry
point 重放冻结的 v1 Hello Runtime 与 v2 Hello Command transcript，并确认 Mock Exchange
Provider 的模块、manifest resource 和 console entry point 已被打包。发布前应在 Python
3.12 和 3.13 各运行一次。
