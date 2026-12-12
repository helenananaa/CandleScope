# 指标运行时路由

内置路由是 `pine=sidecar,candlescope.pine-compat` 和 `python=sidecar,candlescope.python-indicator`。内置指标继续由本地指标引擎计算。只有这两个第一方统一运行时能执行路由的脚本，指向其他运行时的路由会显示为不可用。

应用启动时验证路由的运行时是否已启用并就绪；未就绪的语言显示为不可用，应用照常启动。路由文件无效时，`/health` 的 `plugin_plane.reasonCode` 为 `INDICATOR_RUNTIME_ROUTES_INVALID`，并改用内置路由。HTTP、批量计算和 WebSocket 共用同一路由服务。`GET /api/v1/indicators/runtimes` 返回可用语言与公开描述符。

每条路由都用 `"mode": "sidecar"` 并写明 `runtimeId`。`legacy` 和 `shadow` 模式属于已删除的进程内脚本运行时；仍使用它们的路由文件在加载时被拒绝，`/health` 报告 `INDICATOR_RUNTIME_ROUTES_RETIRED_MODE` 并说明是哪个文件（配置目录的、覆盖变量指定的或随包的），然后改用内置路由。CandleScope 不会改写这个文件：请给这些路由写上 `"mode": "sidecar"` 和 `runtimeId`（`pine` 用 `candlescope.pine-compat`，`python` 用 `candlescope.python-indicator`）。也可以删除配置目录里的文件；如果是 `CANDLESCOPE_INDICATOR_RUNTIME_ROUTES` 指定的文件，请从环境变量和 `.env` 中删掉这个设置；随包的文件需要重新安装。同时路由了 Pyne 的文件会先因 Pyne 被判为无效：请删除那条路由，已保存的脚本不会被改动。

Pyne 已移除，不再支持它的脚本、路由配置、策略提供器和安全策略端点，也不会把旧脚本转换成 Pine。请从显式路由文件中移除旧条目。`docs/evidence` 中的历史记录仅描述当时版本，不代表当前能力。

详见 [英文路由文档](RUNTIME_ROUTING.md)。
