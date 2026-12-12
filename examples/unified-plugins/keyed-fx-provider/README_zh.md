# Keyed FX Provider 统一包

Platform v2 的 `candlescope.keyed-fx-provider` 示例作为 `hostApiVersion` 2 统一包
（ADR-PLUGIN-001 P3）。它向 `fx.example.com` 读历史，需要用户在数据源设置里保存的
`apiKey`：请求 `network.connect/1`（只到这个域名的 HTTPS GET）和 `secrets.use/1`（`apiKey`
只发给这个域名）。插件拿不到 key，宿主网关按声明加到请求头 `x-api-key` 并擦除响应里的回显。

激活确认会列出这两项能力；停用、卸载或升级后旧句柄失效，再次启用要重新确认，已保存的
key 留在系统钥匙串里。打包方式同 `mock-fx-provider`（把 SDK 放到入口旁边）。
