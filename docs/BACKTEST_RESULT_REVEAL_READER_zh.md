# 结果回放统一揭示读取（B-334）：暂缓记录

- 状态：**暂缓**（2026-12-06），从 1.2 移到“按反馈”。有用户需要在交易所数据、Pine 原生或外部模型的运行上做结果回放时再做。
- 依据：[ADR-BACKTEST-015](adr/ADR-BACKTEST-015-strategy-run-model.md) §3.7 与迁移表“回放”行；#334；#576 的 B-334 条目。
- 本记录说明为什么暂缓，以及以后要做时先缺哪些数据。范围内的两个审计问题已单独修掉（§4）。

## 1 原计划

ADR §3.7 设想：后端为每种结果写投影适配器，得到统一的 `candlescope.run-result/1`；结果回放 = 对任意 Run 的已保存结果按前缀揭示，合并三套读取：

| 读取 | 位置 | 做什么 |
| --- | --- | --- |
| 结果回放 | `backend/app/backtest/result_replay.py`（`project_result_replay`），`GET /backtests/runs/{id}/result-replay` | 按输入事件序号揭示 K 线、成交、订单轨迹、收盘信号、笔记，并按已揭示成交重建 `SpotCashAccount`。只支持已完成、本地数据、现货、`SPOT_CASH_V1` 的宿主核运行 |
| 原生增量回放 | `backend/app/backtest/native_replay.py`，`/backtests/native/replays` | 推进 Pine 引擎会话逐步产生前缀结果；只服务 `/backtests/native` 与 `/backtests/external` 的运行，宿主核运行不能用 |
| 外部检查点 | `backend/app/backtest/external_replay.py` | 校验 CandleScope 撮合时宿主持有的账户检查点，供原生增量回放续算 |

投影适配器已经有了（`backend/app/backtest/run_result.py`，P1）。缺的是“按前缀揭示”。原生增量回放推进引擎，按 ADR 本来就保留为步进控制。

## 2 为什么暂缓

按设计稿逐条对照代码（Codex 核查，部分已复现）后发现：已保存的结果里，大多数运行没有足够信息在任意前缀上安全揭示。这不是合并读取的重构，而是要先让各引擎在保存结果时记下“每一项何时可见”，属于新功能。现有的本地现货结果回放能用，也没有用户提出更大范围的需求，所以暂缓。

## 3 以后要做时缺的数据

| 缺口 | 现状 | 代码位置 |
| --- | --- | --- |
| Pine 回看 | `request.security(..., lookahead=barmerge.lookahead_on)` 时，引擎拿到冻结的高周期 K 线，第一根图表 K 线上的图形和收盘成交已用到高周期的最终收盘价。结果本身含未来值，前缀截断挡不住；原生增量回放同样如此 | `packages/candlescope-plugin-pine-compat/.../native_strategy.py`（`request_bars`），`native_session.py` |
| 合成信号行 | CandleScope 撮合用 Renko 等合成信号行时，图形值按原始行情 K 线下标对齐，可能早一根出现 | `backend/app/backtest/external.py`，`run_result.py` 的 `_plots` |
| 拒单时刻 | `process_orders_on_close` 下拒单记下的是上一根的序号，换算时刻早一根；两个 Pine 工作台适配器不传拒单 | `backend/app/simulation/kernel.py`（`current_sequence`），`run_result.py` 的 `_host_rejections` |
| 同一毫秒的逐笔 | 只按时刻比较分不出同一毫秒的两笔；适配器丢掉了权益点和交易的事件序号 | `run_result.py` 的 `from_host_result` |
| 成交的揭示点 | 逐笔最后一根收盘后的成交、盘口（`BOOK_*`）成交、账户事件成交、没有 `source_sequence` 的旧逐笔成交，都没有可核对的揭示点 | `backend/app/backtest/external_market.py`，`result_replay.py` 的 `_fill_cursor` |
| 订单生命周期 | 旧内核不记订单事件；只有指定执行修订版才发布 `order_events`；`reveal_sequence` 只在导入成交时记录。空轨迹现在被当作“可用” | `kernel.py`，`reports.py`，`result_replay.py` |
| 前缀持仓与现金 | 成交只记 `position_after` 数量，不记成交后均价；Pine 原生持仓行只有 `barIndex`，没有时刻；外部报告的持仓只是终值；权益点不带现金或钱包余额 | `kernel.py`，`native_strategy.py`，`external.py` |
| 收盘信号轨迹 | 交易所数据的 K 线运行不记录；超过 10,000 条决策时清空；Pine 报告不带。需要显式的“轨迹可用”标记 | `backend/app/backtest/service.py`，`kernel.py` |
| 摘要 | `UTC_DAILY_CLOSE_V1` 每天只留一个权益点，单日内的运行用首末点算净利润会得到 0 | `kernel.py` 的 `_record_equity_point`，`run_result.py` 的 `_summary` |
| 图表截断 | 截断来源（`capturedSyntheticSource` 的 `cutoff_ms`）只核对 K 线开盘时间，冻结的整根 K 线会带出截断点之后的高低收和成交量；现在的结果回放图表用的是后端按揭示点给出的 K 线 | `frontend/src/features/market-data/synthetic/`，`backend/app/data_engine/synthetic_series/service.py` |
| 空前缀 | 现在的结果回放可从序号 0（什么都没揭示）开始；按“已揭示 K 线开盘时间”定义的揭示点表达不了这个状态 | `StrategyResultReplay.tsx` |

以后要做，顺序大致是：引擎在写结果时给每项记下揭示序号，并补齐前缀持仓（含均价）、现金和订单事件，再写统一读取器；Pine 回看要么在结果里标出，要么对这类脚本拒绝结果回放。

## 4 已修的范围内问题

- **K 线运行拒绝 Pine 收盘成交**（审计 W3-2b-03）：`process_orders_on_close` 的收盘成交标为 `SCRIPT_BAR_CLOSE`，K 线合成路径上的成交标为 `SYNTHETIC_BAR_PATH`，二者都带所属 K 线自己的序号与时刻。`_fill_cursor` 现在在这根 K 线收盘时揭示它们。
- **关闭“跳到日期”后迟到的搜索覆盖新导航**（审计 W4-6c-05）：关闭对话框、离开回放和其他任何导航都会中止进行中的搜索。
