# ADR-PLUGIN-004　统一宿主中的受限 TypeScript 序列入口

| 项目 | 决定 |
| --- | --- |
| 状态 | [#1050](https://github.com/helenananaa/CandleScope/issues/1050) 的分支实现决策，限定 Windows x64 预览。正式分发和其他平台待独立验收 |
| 上位决策 | [唯一生命周期](ADR-PLUGIN-001-one-plugin-lifecycle.md)、[旧语言 SDK 处置](ADR-PLUGIN-002-v2-language-sdks.md)、[公共扩展总设计](ADR-PLUGIN-003-public-extension-platform.md) |
| 消费入口 | [P7 指标扫描、历史对比和支持矩阵](../PLUGIN_SCANNERS_zh.md) |

## 问题

以前的 TypeScript SDK 使用已经退役的握手。清单里已有 Node 运行时名称，只凭这个名字找系统程序启动，无法保证执行的是验证过的二进制，也不能说明一份包能安全获得哪些权限。P7 需要让独立作者用另一种语言实现同一数值契约，并实际安装、更新和撤销。

## 宿主决定

1. **沿用统一入口。** 对 `hostApiVersion: 2` 的 `restricted` 包使用 `sidecar`、`runtime: "node-module"` 和 `candlescope.unified-entry/1`。接收一个可执行入口和可选的本包 JSON 数据入口。允许 `.mts` 和 `.mjs`，不下载依赖，不运行构建脚本。TypeScript 只使用该版本 Node 可擦除的类型语法。旧 `candlescope.plugin/2` SDK 保持退役。
2. **限定能力。** 至少一个 `timing: "published"` 的 `series-provider/1`。可在同一入口声明字段投影和 `scanner/1`。权限列表为空，不能声明凭据、命令、其他执行入口、服务导入或导出。平台继续拒绝对这类 Node 包的市场安装。独立发布者需要在专用预览配置中按原流程完成验签和用户授权。其他信任渠道仍执行自己的准入规则。
3. **由宿主选程序。** Windows x64 默认查找 `%ProgramFiles%\nodejs\node.exe`。部署者可以通过 `CANDLESCOPE_PLUGIN_NODE_EXECUTABLE` 指定本地盘符上的绝对路径，文件名须为 `node.exe`。不搜索 PATH。激活前核对平台、文件、长度和 SHA-256。实际启动时把源文件逐块复制到本次启动私有目录，再核对所复制的字节。拒绝缺失、变更、摘要不符和不支持的平台。准入失败不改变包的信任级别。
4. **继承强制隔离。** [受限启动策略](../../backend/app/plugins/lifecycle/executors.py)只对本次创建的运行时目录增加读取和执行授权，不向系统安装树添加应用容器授权。Windows AppContainer 和 Job Object 承担进程隔离和资源限制。Node 同时启用权限控制，只授予包目录读操作，关闭原生扩展和全局模块搜索，不允许派生子进程和 Worker。V8 老生代上限 96 MiB，作业内存 384 MiB，CPU 30%，单进程。Node 自身的权限检查不单独承担隔离责任。
5. **沿用调用与撤销。** 激活必须回显本次插件、版本、包摘要、入口、代次和实例。宿主只把来源 ID 与当前绑定的资产交给 `series.read`。扫描的筛选、分组、排序、历史切点和证据都留在宿主。取消通知转换为 `AbortSignal`，迟到结果不能覆盖新实例。停用先撤下贡献，结束挂起操作和进程，再回收运行时副本。Windows 短暂占用映像文件时有限重试，最终失败按生命周期清理失败处理。

## 如何扩大支持

[受限运行时清单](../../backend/app/plugins/lifecycle/restricted_node.py)固定当前二进制。升级 Node 或增加平台需重新验证隔离、权限拒绝、进程退出、资源预算和双方契约，逐项更新[支持矩阵](../PLUGIN_SCANNERS_zh.md)。不得通过降低检查标准解决用户系统已升级的问题。新增网络、凭据、跨插件或市场能力需要独立检查这些能力在新入口的授权和撤销路径。

[作者适配器](../../packages/candlescope-plugin-sdk/typescript/series.mts)通过 [脚手架](../../backend/scripts/plugin_author.py)复制进作者源码包。宿主不信任包内实现，仍逐次校验授权、协议和返回数据。作者可以维护自己的源代码，不能要求宿主以完全信任启动来规避本配置。对应的 Python 对照用例和 Windows 准入、拒绝、升级、回滚及取消测试见[源码集成测试](../../backend/tests/test_extension_scanners.py)。

## P19 的只读共享增量

[#1063](https://github.com/helenananaa/CandleScope/issues/1063) 在上述第 2 条范围内单独验证并增补一个声明。已获准的发布序列可以用同一入口的 `series-export/1` 向指定消费方导出一个有再分发许可的字段。仍只有一个零权限执行入口。它只响应原有序列读取请求，不能得到消费方的秘密或调用消费方。授权、版本范围、资产绑定、历史证据、失效与回滚全部由原服务代理执行。历史依然由宿主读取已核验的静态归档，不调用脚本还原历史。须独立验证旧请求拒绝、停用、撤销、隔离退出以及和 Python 的数值等价。市场、服务导入、方法调用、网络、凭据和新运行时版本没有随此声明放开。
