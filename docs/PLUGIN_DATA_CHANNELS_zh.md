# P9 受控行情订阅、外部序列分页与补齐

[总设计](adr/ADR-PLUGIN-003-public-extension-platform.md) · [上游行情连接 #975](https://github.com/helenananaa/CandleScope/issues/975) · [公共扩展后续实施 #1054](https://github.com/helenananaa/CandleScope/issues/1054)

## 选择数据接口

| 需要 | 插件接口 | 宿主职责 |
| --- | --- | --- |
| 形成中和收盘 K 线、订单簿快照与增量 | [行情 WSS](../packages/candlescope-plugin-sdk/docs/market-streams.md)，声明 `network.wss/1` 和实时 `market-data-provider/2` | 校验目标、固定解析地址、TLS、连接和收发上限、撤销、断线重连、序列和快照校验 |
| 提及量、情绪、宏观统计等公开发布序列 | [时间窗口分页](../packages/candlescope-plugin-sdk/docs/series-pages.md)，在 `series-provider/1` 中声明 `paging` | 绑定资产和授权，冻结截止时刻，复用在途请求，完整合并后推进增量基线 |
| 回放或严格策略使用的历史版本 | [P4 发布档案](PLUGIN_RELEASE_HISTORY_zh.md) | 另行核验来源、许可与可用时点，不能用今天的最新修订回填历史 |

### 无需联网的分页样例

按[独立发布者说明](PLUGIN_LOCAL_PUBLISHERS_zh.md)生成 `--template paged-activity`，构建时使用 `--include-python-sdk`。在插件中心选择 BTC 或 ETH，点击预览。首次查询最近 30 天，每页 7 条，合并后显示页数和最新值。5 秒缓存到期后再次预览，只取变更。勾选日期范围可查指定起止时刻的观测，两个端点均包含，单位 UTC 毫秒。按每日 08:30 发布的合成序列保留 0 和空值。时间范围只限制统计期，不能推导出当时可知的值。

添加两个原生指标，图表会共享同一份底层读取并在刷新时追新。可见消费者全部退出后不再请求。若上游游标失效，允许一次完整重读。访问凭据变动、切换品种或实例不会沿用旧授权的增量基线。缺页、冲突、超限或网络失败会显示错误。收齐前不得发布新窗口。

[P10 组合副图](PLUGIN_CHART_LAYERS_zh.md)还可以把这两个字段绘制在同一时间轴上，并在设置中分别显隐。

### 实时行情样例

[Live feed](../examples/unified-plugins/live-feed/README_zh.md) 演示受限 Python 插件如何订阅公开行情。示例地址用于模拟，真实服务需由作者替换映射和受权目标。原 HTTPS 授权不能发起 WSS。仅允许显式域名与端口、文本帧，不允许凭据注入、重定向、代理继承及 IP 直连。收到的帧暂存于有界队列，插件按订阅读取并转换为普通行情事件。宿主通过 `stream.poll` 获取批次。掉线和队列溢出都会使本次订阅失效。只有宿主会退避并重新打开订阅，插件在新连接发送新的订阅消息。盘口断序时先取得新快照，不投递错误增量。

[签名行情进程](../backend/tests/test_market_socket.py)实测独立作者审批、宿主管线、图表聚合器、同根更新、唯一收盘、重新订阅、盘口断序和停用清理。[网络边界测试](../backend/tests/test_market_socket_policy.py)使用独立的本机 TLS 服务核验域名和拒绝重定向。模拟服务不会成为正式授权目标。[分页测试](../backend/tests/test_series_paging.py)覆盖独立签名进程、窗口和增量、撤销、限额、修订冲突及旧读取失效。代码和证据针对本分支，未验证任何实际供应商的数据质量或服务承诺。
