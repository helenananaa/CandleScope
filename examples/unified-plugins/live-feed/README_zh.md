# 受控行情订阅

运行 `python backend/scripts/unified_plugin.py scaffold <新目录> --template live-feed --plugin-id example.live-feed --name "Live market feed"`，按[独立发布者步骤](../../../docs/PLUGIN_LOCAL_PUBLISHERS_zh.md)带 Python SDK 构建和双签名。仅申请单独的 WSS 权限。样例声明的 `feed.example.com` 用于模拟，不能提供真实行情。切勿发送私钥。

[行情协议](../../../packages/candlescope-plugin-sdk/docs/market-streams.md)区分宿主轮询与外部推流。将批准的域名、订阅消息和 `complete_host_call` 中的字段映射一起替换为目标公开服务的规则。每条价格消息带品种、分钟开盘毫秒、事件毫秒、OHLCV、序号和终态。新订阅和断序重建都须先取得订单簿快照。

[可重放的端到端测试](../../../backend/tests/test_market_socket.py)使用真实受限插件、独立签名和模拟上游，在行情管线核对 101、102、103 三个收盘报价和唯一收盘事件，另测断线和盘口断序。
