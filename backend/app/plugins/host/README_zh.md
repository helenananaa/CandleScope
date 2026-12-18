# Plugin Host 内核

`app.plugins.host` 是插件 sidecar 的业务无关进程 Host：进程、JSONL 传输、请求关联、取消、
generation 和故障隔离。它不知道指标、行情、HTTP 路由、数据库、UI 或交易。

统一生命周期的执行器（`lifecycle/executors.py`、`script_runtime.py`）、provider 运行时
（`capabilities/provider/runtime.py`）和指标运行时都在 `PlatformV2Transport` 上与 sidecar 通信；
握手、激活和能力句柄由这些调用方负责。Platform v2 的监督器（`supervisor.py`）和贡献管理器
（`app/plugin_platform`）已在 ADR-PLUGIN-001 P4c2b 删除。

## 职责

| 模块 | 唯一职责 |
| --- | --- |
| `framing.py` | 严格 UTF-8 JSONL、重复 key/非有限数拒绝、消息大小上限、单 reader 与串行 writer |
| `process.py` | 无 shell 启动、最小环境变量、stderr 熔断、可选 AppContainer/Job 启动 |
| `transport.py` | 双向 JSON-RPC、pending 关联、generation、取消、重入、并发上限 |
| `windows_job.py` | Windows Job Object：进程树上限和随句柄关闭结束 |
| `errors.py` | 可观测且稳定的 Host 错误结构 |

`app.plugins.host` 不得导入业务模块（`app.api`、`app.data_engine`、`app.indicator` 等）。

## 双向 RPC 与背压

传输层始终只有一个 stdout reader，通过 request ID 把响应分派给 pending future；写端由锁
串行化，因此插件在 Host 请求尚未完成时可以发起 `host.call`，Host handler 也可以重入调用
插件。总 in-flight 数达到上限时立即返回 `PLUGIN_PLATFORM_IN_FLIGHT_LIMIT`，不会创建无界
等待队列。

调用方取消时 Host 发送相关联的 `cancel`。迟到响应只命中有界 tombstone，不会被当成新
generation 的结果。wrong ID、旧 generation、stdout 污染、超大消息和进程异常都使当前
session fail closed。插件复用 Host call ID 或超过并发 Host call 上限时直接关闭 session，
不会为恶意洪泛创建拒绝任务队列。

Host call 是否合法（capability handle、permission、scope、用户动作、速率和字节上限）由调用方
传入的 `host_call_handler` 判断；没有 handler 时一律以 `CAPABILITY_HANDLE_INVALID` 拒绝。传输层
只保证：Host call 必须属于当前 active generation，generation 变化后 handler 的迟到结果被丢弃，
`close()` 会取消尚未完成的 handler。

## 进程边界

sidecar 使用 `asyncio.create_subprocess_exec` 启动，不经过 shell。子进程只继承白名单环境，
不会隐式继承 `PYTHONPATH` 或常见 secret/token/password 变量；stderr 只保留有界尾部，累计
超过上限会熔断 sidecar。

`trust_level="untrusted"` 必须同时提供 Windows `SandboxPolicy`，否则 spec 构造即失败。沙箱
child 在 AppContainer 中挂起创建，先加入带 memory/CPU/process/kill-on-close 限制的 Job，再
恢复运行；安装/runtime ACL 只读、private/temp 可写，且默认没有网络 capability。真实原生
探针与限制见
[`PLUGIN_PLATFORM_V2_PHASE4_zh.md`](../../../../docs/PLUGIN_PLATFORM_V2_PHASE4_zh.md)。

## 验证入口

- `backend/tests/test_plugin_host_v2.py`：直接驱动传输层，覆盖启动和线上故障、超大消息、超时、
  迟到响应、Host call 重入与上限、in-flight 上限、generation 变化、`close()` 和 stderr。
- `backend/tests/test_plugin_host_architecture.py`：依赖方向、无 shell、无无界 reader queue。
