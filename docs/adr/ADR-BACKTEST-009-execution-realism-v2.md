# ADR-BACKTEST-009：成交真实性 V2

- 状态：Accepted
- 日期：2026-08-15
- 基线：`461ed7bf59eb082a83b96ce0b4fbc815dbb845c5`

## 决策

新增不可变身份 `EXECUTION_REALISM_V2`。旧 Run 未声明该身份时继续使用
`BAR_NEXT_BAR_WORST_CASE_V1` 或 `TRADE_NEXT_PRINT_CONSERVATIVE_V1`，旧配置、序列化和
结果 hash 不变。V2 的 BAR fill policy 为 `BAR_VOLUME_PARTICIPATION_WORST_CASE_V2`，
aggTrade fill policy 为 `AGG_TRADE_LATENCY_PARTICIPATION_V2`。

BAR 只允许 `OHLC_WORST_CASE_STOP_FIRST_V1`：market 使用下一根 bar open，limit/stop 使用
既有穿价与 gap 规则，同一 OCO 的止损和止盈同时命中时止损优先。它是保守 scenario，不是
K 线内部历史路径。每根 bar 可用数量为 `volume * participation_rate`，按订单接受顺序共享，
超额订单跨 bar 保持 `PARTIAL`。

aggTrade 订单同时满足 `accepted sequence + 1 + latency_events` 与
`accepted event_time + latency_ms` 后才可成交。market 从第一笔满足两道门的 print 开始；limit
只能在后续合格 print 穿价时成交。每个事件可用数量为 `trade qty * participation_rate`，按订单
接受顺序共享。当前不读取 aggressor/maker 标记，因此不推断 maker 身份，也不声称 raw trade、
spread、depth、hidden liquidity 或 queue position。

## 生命周期、TIF 与结束策略

Host 记录追加式 `NEW -> ACCEPTED -> OPEN -> PARTIAL -> FILLED`，并记录 `CANCELLED`、
`EXPIRED`、`REJECTED`。V2 支持 `GTC` 与 `IOC`；IOC 在第一笔合格市场事件后将未成交余量标为
`EXPIRED`。`FOK` 和 `POST_ONLY` 仍拒绝。区间结束策略是身份字段，只允许
`CANCEL_AT_END` 或 `KEEP_OPEN`。

每笔 V2 fill 包含 source kind、sequence、event time 和完整权威市场事件的 SHA-256。BAR fill
只指向权威 BAR，并不因此获得 intrabar 真相；aggTrade fill 只指向权威聚合成交。

## 成本敏感性与报告容量

每个 V2 Run 使用主 Run 已冻结的 Host intents 重放五档：baseline、费用与滑点 +25%、费用与
滑点 +50%、latency +100 ms/+1 event、participation 降为一半。BAR 的 latency 档明确标记
`NOT_APPLICABLE_BAR_CLOCK`。矩阵有独立 hash，不进入主 Run config hash，也不得用于自动调参。

V2 决策使用包含前序 hash 的逐事件链，报告只保留每 100 个市场事件的权益点；两者及采样间隔
都属于新身份。这样百万事件仍保留完整决策计数和可验证最终状态，报告不超过 16 MiB。M6 首次
受控产品基线冻结于 `docs/perf-baselines/backtest-m6-product-20260815.json`；合成数据性能证据
不替代 M10 的真实 aggTrade 与发布证据。

### 2026-12-18 修订：先发布主结果，矩阵随后补上（#935）

矩阵占 K 线回测约 11%、逐笔决策 27–34%、收盘决策 35–38% 的时间。以前它在封存的报告里，
报告 hash 覆盖整份报告，所以结果要等矩阵算完才能看到。现在大多数 Run 先发布结果：

- 报告里 `cost_sensitivity` 不再是矩阵，而是固定的引用
  `{"schemaVersion":"candlescope.cost-sensitivity-ref/1","record":"candlescope.cost-sensitivity-record/1"}`。
  报告 hash 因此和矩阵何时算完、是否算成都无关；报告 schema（v1/v2）不变，它属于 Run 的冻结身份。
- 矩阵存进 `backtest_cost_sensitivity`，每个 Run 一行，记下所属报告的 hash、状态和矩阵本身。
  矩阵还是原来的 `candlescope.cost-sensitivity/1`，`matrix_hash` 和每档的 `scenario_hash`、成交与账本
  hash 逐字节不变。每次读取都重算 `matrix_hash`，并核对报告 hash，不符就是 `REPORT_CORRUPT`。
- 完成事务里同时写入报告、`COMPLETED` 和 `COMPUTING`，所以完成的 Run 总有一个已知的矩阵状态。
  随后同一个 worker 用同一批输入（冻结的 intents、行情、主结果）算矩阵，写 `READY`，出错写
  `FAILED`（带错误码），被中断写 `INTERRUPTED`。后写的状态都要求当前仍是 `COMPUTING`，只有一个
  例外：`READY` 也可以替换 `INTERRUPTED`。矩阵只有发布结果的那个 worker 会算，租约过期时它可能只是
  暂停了（比如笔记本睡眠），醒来算完的矩阵照样保留。独立 worker 进程的监督者清理时还要核对 Run 的
  generation，不会改到新一代 worker 的矩阵。
  矩阵算完之前 worker 的槽位和租约一直占着，档位仍逐个计算，不并行。
- 矩阵失败或超出 Run 的时限，不再让 Run 失败：结果已经发布，只是矩阵记为 `FAILED`。
  取消一个矩阵还在计算的已完成 Run，会把矩阵记为 `FAILED`（`CANCELLED`），Run 保持完成；
  独立 worker 进程的监督者看到后会停掉子进程。
- 矩阵的输入在 worker 结束时就没了（检查点在完成事务里删除），所以重启不会重算。租约释放、
  租约过期和启动时的孤儿扫描都会把没人能算完的 `COMPUTING` 记为 `INTERRUPTED`（`WORKER_INTERRUPTED`）。
  要重算就用同样的请求再建一个 Run：报告 hash 不含 runId，新 Run 的结果 hash 相同。
- 以下 Run 仍把矩阵写在报告里，和以前完全一样：`SKIP`（`SKIPPED_BY_REQUEST`）、不适用矩阵的 Run、
  Study 的 Run（选参和样本外报告要读矩阵，结果不能取决于崩溃或时限）、Host Pine Run（独立的
  baseline 重新执行必须在发布前通过，不一致仍阻止发布）。`BACKTEST_DEFERRED_SENSITIVITY_ENABLED=0`
  让所有 Run 回到旧写法，用于对照和回滚。
- `GET /backtests/runs/{id}/cost-sensitivity` 返回 `candlescope.cost-sensitivity-record/1` 视图：
  `COMPUTING`、`READY`、`FAILED`、`INTERRUPTED` 来自记录；旧报告里的矩阵是 `READY`（storage `REPORT`），
  `SKIP` 是 `SKIPPED`，没有矩阵是 `NOT_APPLICABLE`。导出带引用的报告时附上这份记录，
  manifest 多一个 `costSensitivity`；旧报告的导出不变。状态每次变化都会提交并唤醒 run update。
- Workbench/native 通道（`candlescope.workbench-cost/1`）不变，矩阵仍在它的 Run 记录里，完成时总是就绪。

## 后果

所有账户和成交仍由 Host/Decimal 账本拥有。没有数据库 migration；报告 schema 维持 v1，新增
字段均为 additive，旧报告读取不变。所有 backtest 生产 flags 和前端入口继续默认关闭。回滚为
revert 独立 M6 commit，不改写任何历史 Run。

2026-12-18（#935）：`backtest_cost_sensitivity` 是新增表，用 `CREATE TABLE IF NOT EXISTS` 建立，和最近
几张新增表一样不升 `backtest.db` 的 schema 版本，也没有迁移前副本。旧报告原样读取、校验和导出，
没有任何旧数据被改写。降级到 1.1.x 后，旧程序照常打开数据库，能校验和导出新报告，只是看不到这些
Run 的矩阵；Study 的 Run 矩阵仍在报告里，不受影响。需要旧程序也能读到矩阵时，先用
`BACKTEST_DEFERRED_SENSITIVITY_ENABLED=0` 跑。
