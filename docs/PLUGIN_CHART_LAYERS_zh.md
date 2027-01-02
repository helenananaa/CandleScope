# P10 原生指标、多图层与交互

[总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [SDK 契约](../packages/candlescope-plugin-sdk/docs/layered-studies.md) · [#1054](https://github.com/helenananaa/CandleScope/issues/1054)

## 两个可安装的例子

沿用[独立作者构建和审批](PLUGIN_LOCAL_PUBLISHERS_zh.md)步骤，构建 Python 模板时包含公开 SDK。在实时原始行情图表打开指标菜单，选择插件分类。

| 模板 | 在图上检查 | 授权 |
| --- | --- | --- |
| [range-channel](../examples/unified-plugins/range-channel/channel.py) | 主图上沿、下沿、中心线和区间填色。形成中的最后一根没有突破标记。收盘且有成交量并突破前 N 根最高或最低价时显示箭头 | 最多 512 根的 high、low、close、volume、closed。不能联网或读取密钥 |
| [paged-activity](../examples/unified-plugins/paged-activity/manifest.json) | 在 BTCUSDT 或 ETHUSDT 现货日线选择 Activity · posts + score。在同一副图将提及量画为柱、评分画为线。评分缺失处断开。可同时添加独立字段副图 | 合成数据，无权限。与 [P9 预览和分页](PLUGIN_DATA_CHANNELS_zh.md)共用数据接口。不会收到图表内容 |

在已添加的指标里修改观察期、单独隐藏某个输出或更换颜色。隐藏边界也会隐藏填充。颜色和显示设置在本地生效，不向插件重发窗口。数值参数更新时重新计算。切换品种或激活版本时，不显示上一次的结果。恢复工作区只恢复稳定引用及本地参数。重新建立图表后需要当前已批准的插件。

## 计算边界

- 声明的字段可从时间、开、高、低、收、成交量及收盘状态中选择。时间是开盘 UTC 毫秒。原来的 `live-close` 继续使用原有接口。新的 `live-bars` 需要另外审批，宿主逐行核对字段、范围、时间和价格关系。
- 结果以输出 ID 关联，必须和输入窗口等长。预热期强制为空。缺失、零、未收盘和没有结果分别处理。新行情到达时仅保留一次在途计算和最新待处理窗口，任何已变更的输入使旧结果从该位置起失效。窗口左端以前的输入不参与此次计算。
- 宿主提供本地设置、缩放、图层显示、颜色选择、图例和共享时间轴。插件不能提供任意网页、事件脚本或宿主对象。图层本身不授予历史能力。已发布序列可[声明独立的数值输出](PLUGIN_AUTHOR_TOOLS_zh.md)，由宿主展开为有证据的单字段投影。图表输入计算仍限实时。
- 旧宿主不能解析新字段，会拒绝安装。旧包不需要改动。正式发行前仍需走 [P14 平台验收](adr/ADR-PLUGIN-003-public-extension-platform.md#p9p14-的交付边界)。

[后端验收](../backend/tests/test_layered_studies.py)覆盖真实签名、预热、错误输出和撤销。[图表验收](../frontend/src/features/indicators/__tests__/layeredStudies.test.ts)检查原生图层、断档和样式隔离。[浏览器路径](../frontend/src/test/__tests__/chartLayers.browser.tsx)连接独立测试宿主。样例行情和外部统计均为合成数据。

### 本机验收记录

Windows x64、Chrome、受管理的临时配置和两个受限 Python 包。一次完整复测中首次添加通道至输出为 52 ms，收盘行情至出现标记为 218 ms，包含图表 180 ms 的合并等待。滚轮缩放将柱间距从 8 调至约 6.25，计算结果长度未变。测试核对自定义颜色实际写入图表画布，修改样式未多发计算请求，重建工作区后参数和显隐恢复，切换 ETH 后统计值更新。停用两包后无在途调用、读取缓存或增量基线。上述是单次开发环境记录，不能推断其他平台或延迟分位数。
