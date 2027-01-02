# 插件中心（原 Platform v2 组合根）

Platform v2 生命周期已退役（ADR-PLUGIN-001 P4）：产品不再安装、启用、激活或运行 v2 包，
`CorePluginPlatform`、行情桥（`app/plugin_market_v2`）、只服务 v2 包的网关（HTTP endpoint、
用户文件）、v2 安装器的写入路径、运行时供应（`runtime_providers`）、托管 Runtime Registry、
v2 监督器（`plugin_host/supervisor.py`）和贡献管理器（`app/plugin_platform`）都已删除。插件只由统一生命周期
（`app/plugins/lifecycle`）执行。`app/plugins/legacy_v2` 只剩读取旧安装用的 bundle、注册表和回执模型。

本目录剩下的是插件中心的 owner 和 HTTP API：

| 文件 | 作用 |
| --- | --- |
| `center.py` | `PluginCenter`：经 `app/plugins/lifecycle/predecessor.py` 只读列出旧 v2 安装（全部标“需要更新”），提供详情和权限，持有签名 Marketplace |
| `disabled.py` | `DisabledCorePluginPlatform`：关掉插件中心（`CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED=0`）或启动失败时的空目录 |
| `bootstrap.py` | 按环境构建插件中心、Marketplace roots 和独立的管理守卫；检查已退役的 Paper/Live 开关并提示 |
| `api.py` | `/api/v2/plugins` 路由 |
| `marketplace_migration.py` | 迁移到统一包时导出 v2 前任的设置和私有文件 |
| `services.py`、`private_storage.py` | 只读读取 v2 前任留下的设置和私有存储，供迁移导出 |
| `contracts.py` | `network.connect` 范围校验（统一 provider 也用） |

## 环境

- `CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED`：默认开；`0` 时只挂空目录。
- `CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT`：数据目录，默认 `%LOCALAPPDATA%\CandleScope\plugin-platform-v2`。
- `CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED` 和 `..._MARKETPLACE_ROOTS`：签名
  Marketplace，默认关；默认 `official-marketplace-roots.json` 不含 root，开启但没有 build-pinned
  root 会失败。[双签名](../../../../docs/plugin-signing_zh.md)要求市场公钥已随宿主发布且未被撤销。Marketplace 只接受统一包，旧格式候选得到 `PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED`（410）。
  [P6](../../../../docs/PLUGIN_SERVICES_MARKET_zh.md) 为预置根增加会话级启停和离线导入。显式部署开关优先。根配置 `offlineOnly: true` 禁止远端刷新和下载，暂停或过期的市场不能为已缓存的包提供执行授权。
- v2 的 trust、startup allowlist、Runtime Registry 和 trust UX 开关只对运行中的 v2 包有意义，已忽略。
- Paper 和 Live Broker 已退役（Q2）：开过任一开关、或 Broker 写过 `live-broker-v1/broker-state-v1.json`
  的安装，启动日志写一条 `PLUGIN_TRADING_FOUNDATION_RETIRED`，目录里的 `platform.notices` 给出相对目录名。

## API

- `GET /catalog`：公开目录。旧 v2 安装只读列出，`available: false`，`unavailableReason` 为
  `PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED`。
- `GET /marketplace/catalog`：签名 publisher/release 的公开投影。
- `GET /manage/{pluginId}/detail`、`GET /manage/permissions`：旧记录的详情和权限摘要。
- `/manage/marketplace/*`：status、refresh、index、prepare、artifact、apply、activate、
  rollback-migration。prepare、inactive apply 和显式 activate 是三个独立 mutation；激活统一后继时
  复制前任的设置和私有文件，可回滚到前任（前任只列出，不运行）。
- 旧 v2 的安装、信任、启用/停用、回滚、卸载、权限决策、command/job、settings 和用户文件路由
  仍注册，但守卫通过后一律回答 410 `PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED`。
- 所有 management 请求要求 loopback client/Host、精确 Origin 和本地会话；mutation 还要求 CSRF
  与显式 user-action ID。

## 磁盘

`plugin-platform-v2/` 下的 registry、grant、归档、设置、私有存储、`paper-v1/`、`live-broker-v1/`
和审计都原样留在磁盘上，插件中心只读它们（Q4）。
