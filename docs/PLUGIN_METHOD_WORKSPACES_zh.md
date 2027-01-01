# P12 有类型的跨插件方法和图表工作区

[总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [方法协议](../packages/candlescope-plugin-sdk/docs/workspace-methods.md) · [#1054](https://github.com/helenananaa/CandleScope/issues/1054)

## 独立项目

在仓库根目录按[独立发布者流程](PLUGIN_LOCAL_PUBLISHERS_zh.md)分别创建作者密钥、构建、审批并启用以下两个项目。消费方无需 Python SDK，提供方需在构建时添加 `--include-python-sdk`。实际发行时由两个发布者各自保管私钥。

```powershell
$tool = "backend/scripts/unified_plugin.py"
python $tool scaffold engine --template metrics-service --plugin-id studio.metrics --name "Metrics" --peer-id demo.workspace
python $tool scaffold desk --template metrics-desk --plugin-id demo.workspace --name "My workspace" --peer-id studio.metrics
```

- [提供方](../examples/unified-plugins/metrics-service/engine.py)返回合成评分、相对样本和对比行。命令只在该进程中为当前调用方保存参考值，重启后清空。不接入交易或账户。
- [消费方](../examples/unified-plugins/metrics-desk/manifest.json)是一份数据声明。可以先装。没有提供方时仍可打开工作区，看到依赖缺失提示。安装后分别批准摘要、趋势、对比和保存参考值。每个授权都显示提供者、接收者、版本、候选协议、输入、输出、单位和数量上限。
- 在实时图表打开「图表扩展」，选择 Market strength · demo。选择资产和周期联动多个视图。趋势需要点击开始订阅，折叠、隐藏、切图或换参数会结束当前订阅。修改面板顺序、折叠和选项后，可以关闭并重新打开面板。已授权查询会重读，订阅和命令不会自动重发。

## 调用边界

服务方法 `service-method/1` 运行在无额外权限的受限 Python 入口。消费声明为 `service-use/1`，视图为 `workspace/1`。每个方法有不同的批准记录。双方插件身份、清单、实例和协议代次由宿主绑定。消费方默认指定提供包的精确版本，也可以[声明兼容的稳定版本区间](PLUGIN_AUTHOR_TOOLS_zh.md)。宿主选两端协议范围的最高交集。两端输入类型、选项、输出字段、单位、上限和间隔必须相同。预检同时检查可选服务边与强制依赖，拒绝环路。

| 模式 | 触发 | 限制 |
| --- | --- | --- |
| 查询 | 视图打开、选项改变或手动刷新 | 每个授权每分钟 60 次 |
| 订阅 | 显式开始，按需取下一帧 | 1–60 秒一次，单授权最多 4 个订阅，同一订阅不并发。失联后在 15 秒与 3 个周期的较大值处过期 |
| 用户命令 | 仅前台操作，单独审批 | 每分钟 12 次，单授权最多保留 256 个请求 ID。重复 ID 被拒绝，响应丢失不自动重试 |

上限为每个包 16 项贡献、每个工作区 4 个联动选择和 8 个视图、每次返回 64 行及每行 8 列。调用消耗已有宿主并发名额。撤销、停用、升级或更换提供者会取消在途调用。方法不会转交网络、文件、账户或交易能力。工作区只使用宿主原生控件，数据不作为脚本或网页执行。

保存内容只包括图表作用域、当前视图引用、顺序、折叠项和允许的选项。升级或更换发布者后视图标识可能改变，不能继承旧授权。[P6 的单字段导入](PLUGIN_SERVICES_MARKET_zh.md)继续使用原有协议，不自动得到新的方法权限。

## 验收

[双签名进程与宿主测试](../backend/tests/test_workspace_methods.py)覆盖缺失、版本、格式、环路、用户动作校验、重复命令、限流、撤销和停用。[前端测试](../frontend/src/features/plugins/__tests__/workspaceMethods.test.ts)检查持久化过滤、返回列约束及取消后到达的连接。[实际浏览器](../frontend/src/test/__tests__/methodWorkspaces.browser.tsx)中独立作者各自签名。一次运行从批准到首个摘要 85 ms，执行 1 次命令、1 次订阅、1 次续取、1 次关闭和 7 次查询。在连续排序和折叠之后切换视图，选项与顺序恢复，撤销单项不影响其他视图。仅为本机合成用例。
