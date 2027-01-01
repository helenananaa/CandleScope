# P11 独立插件开发与离线调试

[总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [用例格式](../packages/candlescope-plugin-sdk/docs/development-lab.md) · [#1054](https://github.com/helenananaa/CandleScope/issues/1054)

无需检出源码的安装方法、两包联调和补丁升级演练见[独立作者工具与兼容性](PLUGIN_AUTHOR_TOOLS_zh.md)。下文说明从源码运行单包场景。

## 两分钟试用

在装好后端依赖的源码仓库根目录运行。作者项目可以放在别处，场景文件放在包目录外。Windows 示例使用 PowerShell。

```powershell
$python = "backend\.venv\Scripts\python.exe"
& $python backend/scripts/unified_plugin.py scaffold .\my-channel --plugin-id demo.channel --name "My channel" --template range-channel
& $python backend/scripts/unified_plugin.py lab .\my-channel --scenario examples/plugin-lab/channel.json --watch
```

编辑 `my-channel/channel.py` 并保存。工具会合并连续保存，重新生成一次性签名包，运行同一个场景。按 `r` 再回车可重放最近一次通过的包和原场景。按 `q` 再回车退出。省略 `--watch` 时只执行一次。成功返回 0，验收未通过返回 2。不会把包安装到正在使用的桌面。

每次返回一行 JSON。先看 `status`、`stage` 和 `step`。步骤从 0 开始计数。语法错误给出入口 ID 和行列，不附源码。数值错误给出失败的字段路径。再看 `generation`、`content` 和 `lastPassing`，确认新结果是否已替换旧结果。每步含合成时钟、用时、结果大小或预期错误、请求计数和选定数值。比较相同输入用结果摘要，签名或实际用时会变化。

## 可复制的用例

把首个命令的源码目录和 `--scenario` 分别替换为下表中的两列，或直接运行仓库里的模板。以下用例均不需要真实账户。

| 源码 | 场景 | 检查内容 |
| --- | --- | --- |
| [range-channel](../examples/unified-plugins/range-channel/manifest.json) | [channel.json](../examples/plugin-lab/channel.json) | 预热为空，突破值为 103，参数越界和未声明开盘价被拒绝 |
| [paged-activity](../examples/unified-plugins/paged-activity/manifest.json) | [pages.json](../examples/plugin-lab/pages.json) | 合成时钟向前一天，5 页全量变为 1 页增量，超长区间被拒绝 |
| [social-data](../examples/unified-plugins/social-data/manifest.json) | [http.json](../examples/plugin-lab/http.json) | 内存模拟凭据，未来修订不可见，缓存到期后返回供应商限流 |
| 同上 | [denied.json](../examples/plugin-lab/denied.json) | 缺少凭据时不发请求 |
| [live-feed](../examples/unified-plugins/live-feed/manifest.json) | [feed.json](../examples/plugin-lab/feed.json) | 受控 WSS 连接、订阅、两次形成中更新和唯一收盘 |

在读操作中添加 `"inspect":["/observations/0/values/count"]` 可以查看选定的合成值。也可以用 `"expect":{"/observations/#":30}` 校验数组长度，或用 `"error":"INVALID_RANGE"` 检查拒绝。请勿把真实响应、访问令牌或客户数据写入测试用例。HTTP 样本按顺序精确匹配，未声明、未消费的响应会导致失败。

## 调试与正式安装的边界

- 单包 `lab` 限受限的 v2 计算、数据源和行情示例。两包的 `lab-pair` 另有明确的无权限约束。通讯仍走宿主网关，DNS、HTTP 传输和 WSS 对端由模拟器接管。WSS 场景仅支持插件自己注册的现货 K 线。OS 隔离、生命周期、权限、速率和超时保护仍然有效。支持平台取决于已核验的运行时。
- 每次用新进程、隔离数据目录、内存凭据和临时签名验证。宿主按真实包内容校验，测试密钥和审批不会进入产品信任库。授权或入口声明变动返回 `REVIEW_REQUIRED`，核对变更后重新运行命令。重载以通过验证的包和场景为单位。插件自己的内存和私有数据不在两次运行之间保留。
- 时间推进仅适用于序列发布时间、增量窗口和缓存，不会替换插件进程自己的系统时间。场景上限 512 KiB、64 步，项目上限 16 MiB、1024 路径。大数据、生产限流策略、真实网络抖动和跨平台表现应单独验收。
- Windows 下用仓库已有的受校验 CPython 打包逻辑为每个受限入口准备临时只读运行时，排除宿主虚拟环境和第三方站点包。插件需随包提供 SDK 和必要依赖。正式安装仍按[独立作者流程](PLUGIN_LOCAL_PUBLISHERS_zh.md)审核。运行时校验失败必须停止，不能回退到不受限执行。

[自动验收](../backend/tests/test_plugin_lab.py)覆盖格式、模拟传输、项目隔离、失败保留、权限变动和临时运行时。将 `CANDLESCOPE_TEST_PLUGIN_LAB` 设为 `1` 可运行实际受限进程和连续保存测试。

### 本机记录

同一 P9 分页用例从启动到报告，Windows x64 两次单独运行分别为 39.19 秒和 5.94 秒。后一次使用临时校验副本。两次的包内容和逐步结果摘要一致。实际监视进程另测源码语法错误、重新播放、重新保存和声明变化。不能将单机启动时间作为其他平台的承诺。
