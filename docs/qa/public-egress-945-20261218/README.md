# 公共行情 REST 调度与大周期加载

2026-12-18，Windows，Python 3.12.16，带项目 K 线解析扩展的 CCXT 4.5.60。[#945](https://github.com/helenananaa/CandleScope/issues/945) 单独跟踪共享下载容量和选路。[#916](https://github.com/helenananaa/CandleScope/pull/916) 处理连接复用与冷却、慢线路的冲突。[#946](https://github.com/helenananaa/CandleScope/pull/946) 基于 #916。整页与实时行情衔接的联合验收仍由 [#447](https://github.com/helenananaa/CandleScope/issues/447) 跟踪。

首次轮换版本时，双出口全局并发 4 的中位耗时从 89.390 秒降至 77.500 秒，四出口相同并发却从 83.468 秒增至 99.422 秒。继续检查后发现，除了线路本身的延迟变化，等代理的页面还可能等错连接或过早重选。最新实现将连接归还和 HTTP 结束的通知分开，保留原来的配额和并发上限。

## 实验口径

整窗测试每次在独立进程和空行情库中读取 Binance USD-M BTCUSDT 的 10007m 历史。后端从第一次查询计时，等待缺口修复与连续性验证，复查 128 根已收盘 K 线后停止计时。左闭右开区间为 2024-07-05 18:15 至 2026-12-12 06:31 UTC，各根开盘时间为 `i × 600420000` 毫秒，`2865 ≤ i < 2993`。校验时间、开、高、低、收、成交量、成交额、成交笔数、主动买入量和主动买入额。基准哈希是 `04b310d4ce4fe749ceab2624abc81da41e304258e621ddec87b0c7a716841e73`。

| 数据键 | 提交 | 用途 |
| --- | --- | --- |
| before | `9119d1ed2` | 本轮修复前的 #916 |
| fix | `6a43156fe` | #916 两处连接复用修复 |
| tip | `b1f44b7e1` | #916 早期对照版，允许合成准入钩子不返回复用信号量 |
| draft | `2a03ff243` | #946 首版，物理下载位与准备位分离 |
| queue | `fa60b8c03` | 使用同一条准备队列，内存不足时等待本下载器的页面释放 |
| preHandoff | `133a3e9e8` | 非绑定请求在所有端点都忙时等待重选 |
| handoff | `67529a825` | 计入已经唤醒但尚未开始下载的连接使用者 |
| consumer | `27c7b1eb8` | 已校验的接收批次与上一批在途预读共享并发计数 |
| warmup | `136b1ab64` | #916 区分首次探测与真实冷却 |
| withWarmup | `63ebe0445` | #946 接入首次探测修复 |
| parent | `ed69aed03` | #916 最终版，区分网络抖动和持续慢线路 |
| scheduler | `c8f923045` | #946 接入修订后的选路策略 |
| recovery | `328acad8b` | #946 全池退避期间保留冷窗口合并机会 |
| wake | `9e49cec08` | #946 首次尝试按同批容量归还唤醒并重选一次 |
| hold | `1a783d76d` | #946 区分物理 HTTP 完成与代理真正归还，最终产品版 |

除标记毫秒的输入外，表中耗时单位均为秒，两个阶段的变化列各自相对上一阶段计算。负数表示用时缩短。固定窗口后端计时不包含进程启动或浏览器渲染。

## 实网路径

系统 TUN、显式代理叠加 TUN、指定物理网卡连接显式代理三种路径分开统计。先向公网回显服务确认候选地址，访问公开的 Binance USD-M K 线，再检查地址没有变化。多个代理名实际复用了同一个公网出口，去重后保留四条线路。单出口使用第一条，双出口使用前两条，四出口使用全部四条。预检失败不启动行情下载。单出口全局 2，双、四出口全局 4，每组上限始终为 2。另列全局同为 2 的双出口对照。

临时代理只监听本机。系统连接表显示，未指定接口时，代理进程到各节点的 TCP 连接仍经 TUN。第二个临时进程只对通往代理节点的连接使用 sing-box 的 [`bind_interface`](https://sing-box.sagernet.org/configuration/shared/dial/) 指定物理网卡。通过同一设备的连接表核对，两种方式各自经过预期接口。逐条复检两种方式，四条线路的公网地址一一对应，组间互异。没有修改系统路由、关闭 TUN 或改写用户代理配置。

这证明最后一跳的地址有区别，四条线路仍共用本机接入网络。回显服务无法证明交易所逐次看到的实际地址。代理地址、订阅凭据、原始响应和本机日志未发布，仅提供匿名统计。

### 轮换版本的第一组实测

三轮交替改变版本顺序。分别对应 `before`、`parent` 和 `scheduler`。这一轮已含下载位与预读并发修复，尚未加入全池等待和任意线路唤醒。对照中的双出口比单出口多两个全局下载位。

| 场景 | 修复前 | #916 | #916 变化 | #946 | #946 变化 | 两阶段合计 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 固定单出口，全局 2 | 108.703 | 113.188 | +4.1% | 101.640 | −10.2% | −6.5% |
| 双出口，全局 4 | 89.812 | 89.390 | −0.5% | 77.500 | −13.3% | −13.7% |
| 四出口，全局 4 | 90.562 | 83.468 | −7.8% | 99.422 | +19.1% | +9.8% |

第一组双出口的基线有一轮发生一次 `ExchangeNotAvailable`，重试完成，用了 103.531 秒。同一版调度器将双出口全局上限改回 2 后，三轮为 111.438、133.172 和 127.485 秒，第二轮有一次请求超时。两组在不同时段执行。

四出口在中间版本发生过回退。中位数对应的两次运行，#916 用了 83.468 秒，其中 72.934 秒有 HTTP 在途。引入调度器后整窗为 99.422 秒，有 HTTP 在途的时间为 87.110 秒。两次均只建了四条连接。单次 K 线请求的 P95 从 1.640 秒升到 1.875 秒。后者在 46 次线路复查中只有 4 次实际改换线路。数据同时体现了请求本身变慢和等待指定线路的现象，无法将这 15.954 秒都归因于调度。

### 连接归还的时机

在转移到 `wake` 的双出口实网对照中，全局并发为 2。两次共 211 次重选检查，只有一次实际换线。改为等待线路归还的首轮测试有 156 次检查，88 次选中了另一条线路。两路各自的 K 线请求峰值仍为 1。改道次数用于确认选择时机，不应单独用作吞吐量指标。

`wake` 的四出口另有两次完整诊断，分别为 83.984、153.781 秒，后者有 11 次 `ExchangeNotAvailable` 和 2 次 `RequestTimeout`。切换到 `hold` 后，第三条线路的首次连接预检和重试均未通过，未发出该轮的整窗请求。原对照组的线路顺序保持不变。

### 网络中断与本地重试

固定单出口的修复前第一轮在网络中断后恢复，用了 625.141 秒。期间观察到主 TUN 进程重启，测试没有操作该进程。当时强制走物理接口的临时代理也出现超时，不能据此认定重启导致了中断。该样本保留在三轮统计中。共 10 次 HTTP 异常，K 线请求 367 次，成功返回 33,565 行。对比早期一次正常单出口实测的 33,595 行，总行数相近。没有记录每次请求的完整范围，无法断言每个时间戳均只下载一次。

这次中断触发了 3,058 次本地 `route_busy` 延后。每个冷窗口的蜡烛分块遇到同一条退避线路都会被标记为尝试过，恢复后不能再按原方案合并。1 分钟数据的成功请求为 230 次，正常单出口对照为 124 次，均取到 15,691 行。最终修复只在所有候选代理都处于传输退避且没有请求仍在途时，让同一个可见冷窗口的未尝试分块等待最早恢复时间。单条代理繁忙、有其他可用线路、其他图表或已持有的配额继续按各自规则处理。该改动不能缩短实际断网时间。

## 下载位的变化

原来一个历史任务可能在选路、CCXT 节流、网络请求以及本地处理期间一直占有下载位。现在逐页消费且受内存预算约束的 CCXT 历史任务可提前准备一页。每次物理尝试在 CCXT 节流后排队，随后复查优先级、共享端点容量、冷却和配额。下载位随许可结算释放，内存预留持续到页面写入完成。预读使用同一条有界队列。历史回填、元数据请求和重试都受物理准入约束。

均衡选路参考其他公共用户已用的端点容量。尚未拿到连接的普通请求可以等待后重选。曾经 A、B 各有一页在途，第三页选中 A 后即使 B 已经空闲，仍会等到 A 完成。单条代理上限为 1 和 4 都能复现。第一版 `wake` 让同批容量归还时唤醒排队者，测试中的供应商立即返回，所以该用例通过。实网双出口第一轮 106 次复查却只有一次改道。供应商会在 HTTP 结束后异步保存来源记录。事件记录显示 B 归还物理下载位时 A、B 都还在使用代理，约 16 毫秒后下一次选路才看到 B 空闲。模拟这段异步写入后，两种并发设置都能复现过早重选。

最终版 `hold` 将下载位与代理可用通知分开。物理下载位在 HTTP 结束时归还。等待连接的页在同批任意代理或复用连接归还时醒来，最多重选一次，再按队列顺序等待。测试确认 B 先归还时第三页直接用 B，A 仍在下载，排队时取消则只有已发出的两页计费。已交给指定客户端的请求不能在发送中途换线。IP 限额仍按 `egress_group` 共享，账号级配额不随线路数增加。K 线的近期耗时使用供应商实际请求时间，排除节流、元数据准备和后续写入。

还复现了一个跨批次的冲突。前一批预读占有一个端点位，接收它的下一批在同组再发两页。此前后两批各算各的并发，最终由公共层拒绝第三个请求并延后整个批次。最终版只传递仍在运行且经校验的预读并发计数。其他图表照常受公共准入约束。取消接收方时，原预读由自己的任务释放下载位和内存。

## 单独测量下载调度

每轮发送 24 个独立请求，准入前模拟 50 ms 节流，HTTP 边界模拟表中的延迟。这里只返回空结果，不含行情解析、数据库操作和图表渲染。每格为三轮中位数，分版本测量。检查请求总数、每组峰值、冷却隔离和资源归还。

| 延迟、约束及全局并发 | #916 | #946 | 耗时变化 | #946 HTTP 峰值 |
| --- | ---: | ---: | ---: | ---: |
| 100 ms 单组，2 | 1.8396 | 1.3567 | −26.3% | 2 |
| 两组 94 / 156 ms，4 | 1.0445 | 0.9672 | −7.4% | 4 |
| 四组 94 / 156 / 156 / 188 ms，4 | 1.2170 | 1.2015 | −1.3% | 4 |
| 两路 100 ms 共用一组，4 | 1.8402 | 1.2912 | −29.8% | 2 |
| 两组 100 ms，第二组冷却，2 | 1.8408 | 1.3177 | −28.4% | 2 |
| 100 ms 单组，1 | 3.6671 | 3.6485 | −0.5% | 1 |

单组与共享组受益最多。全局只有一个下载位时，任务仍受串行处理限制。

早期调试还发现，连接已归还、排队者尚未接手时，新来的页面会把它当成空闲线路。四组在 `preHandoff` 上最慢的一轮用了 1.889 秒，有 13 页选中同一条线路。加入信号量交接计数后，`handoff` 五轮中最忙的线路各承担 8 至 9 页。

## 回归范围及限制

- 在 Windows 项目环境中验证了初始配额探测、配额和代理冷却、共享 IP、慢线路与抖动、交接、优先级、取消、内存紧张、接口替换和跨批次预读。`1a783d76d` 上的 16 个关联文件共 499 项通过、5 项仅适用 POSIX 的用例跳过。#916、#946 的草稿工作流均跳过，报告使用本地执行结果。
- 较早的 176 文件扩大回归共 2,835 项，2,715 项通过、111 项跳过、9 项失败。7 项缺失 `tsx` 的前端集成测试在包含锁定依赖的副本上复测通过。提供本机 Mihomo 后，两个代理订阅文件 13 项通过、5 项因 POSIX 信号跳过。另有一项缺少 pytest-asyncio 的异步用例在隔离依赖下通过。部分 Pine 安装包、平台信号和目录链接场景未在此环境验收。
- 原版指标工作进程测试和原版远程聚合交易归档测试在 #916 与 #946 上都能复现 Windows 失败。前者用 `os.kill(pid, 0)` 查询已退出进程返回错误 87，后者的临时归档文件超过默认路径上限。两版分别用只读进程存活查询、Win32 扩展路径在临时副本中通过。没有修改原用例或系统长路径设置。

## 复现方法

在要测的 checkout 根目录运行，安装该版本后端、测试依赖和仓库固定的 CCXT。使用本 PR 中的测试脚本，切换版本时只换当前工作目录。每个进程指定全新的临时目录，输出不会写入日常行情库。下面用 `$qa` 指向这份报告所在目录，`$scratch` 指向本次独立的测试目录。请在专门用于这次测量的 PowerShell 子进程中执行，避免环境变量影响日常使用。运行前确认没有其他路由或限流变量影响结果。

### 只测调度

[bench.py](./bench.py) 使用真实的历史下载器、代理池、准入、限流和 CCXT 请求封装，在供应商的节流及 HTTP 两处使用定时等待，返回空测试响应。它不联网，不测市场解析、写库或图表。脚本检查物理次数、全局及每组峰值、冷却隔离和资源释放。以下例子均为 PowerShell。

```powershell
function New-SchedulerRun {
    $dir = New-Item -ItemType Directory -Path (Join-Path $scratch ([guid]::NewGuid().ToString("N")))
    $env:TEMP = $env:TMP = $env:TMPDIR = $dir.FullName
    return $dir.FullName
}
$bench = Join-Path $qa "bench.py"
python -B $bench (New-SchedulerRun) --slots 2 --delay-ms 100 100 --cool-second
python -B $bench (New-SchedulerRun) --slots 4 --delay-ms 100 100 --shared
python -B $bench (New-SchedulerRun) --slots 4 --delay-ms 94 156
```

### 复现完整窗口

[完整链路脚本](../custom-history-447-20261217/live_pipeline.py) 执行一次回填、缺口复查和最终查询。`--capture` 与 [complete_replay.py](./complete_replay.py) 会访问公开行情服务。已经有同一窗口的录制文件时可直接从 `--replay` 开始。保留行情文件在本地。脚本在结束时检查回放缺行并报错，不把缺行当作空行情。

```powershell
$pipeline = Join-Path $qa "../custom-history-447-20261217/live_pipeline.py"
$env:QA_BARS = "128"
$env:BACKFILL_FETCH_GLOBAL_CONCURRENCY = "2"
$env:BACKFILL_FETCH_BINANCE_FUTURES_CONCURRENCY = "2"
$capture = New-SchedulerRun
python -B $pipeline $capture --capture --trace-connections
$recording = Join-Path $capture "public.json"
$expected = (Get-Content (Join-Path $capture "summary.json") -Raw | ConvertFrom-Json).sha256
# 断路恢复会改变分页边界，先补足对应窗口的 4 小时原始行
$complete = New-SchedulerRun
python -B (Join-Path $qa "complete_replay.py") $recording $complete
$recording = Join-Path $complete "public.json"
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 94 --replay-pool --pool-backoff-ms 4000 --expect-sha256 $expected
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 188 --expect-sha256 $expected
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 100 100 --replay-pool --cool-second --expect-sha256 $expected
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 100 410 --replay-pool --expect-sha256 $expected
foreach ($n in 1, 2, 4) {
    $latency = @(94) * $n
    python -B $pipeline (New-SchedulerRun) --replay $recording --replay-pool --expect-sha256 $expected --delay-ms @latency
}
$env:BACKFILL_FETCH_GLOBAL_CONCURRENCY = "4"
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 94 156 --replay-pool --expect-sha256 $expected
python -B $pipeline (New-SchedulerRun) --replay $recording --delay-ms 94 156 156 188 --replay-pool --expect-sha256 $expected
```

每轮都新开进程，保留 CCXT 的节流和应用层准入。全局并发 2 和 4 是实验参数，产品默认仍为 2。回放按首次出现的匿名组分配延迟，使用本地虚拟代理配置，`--cool-second` 只在离线回放里模拟第二组收到 300 秒冷却。`--pool-backoff-ms` 仅对离线代理池生效，用于模拟所有代理都因连接故障而暂时不可用。实网对比时不加回放参数，在空目录内仅提供自有的 `proxy_settings.json`，或不提供以测系统默认路径。共享出口必须声明同一个 `egress_group`。请勿提交该文件或网络凭据。

### 读数和回退

[逐轮测量](./measurements.json) 中 `s` 是开始查询到最终验收的秒数。主对照取三轮中位数，单次诊断和浏览器抽测单独标记。每次 HTTP 记录按首次出现的出口编号，`byExit` 是各组 K 线请求数，`perExitPeak` 用半开时间段统计各组在途峰值，端点时间相同时先处理结束事件。`weight` 是按请求条数估算的 K 线权重。取消的尝试也计入请求数。单独列出 `cancelled` 和其他 HTTP 异常 `errors`。原始 `summary.json` 的 `errors` 包含取消。`maxConnect_s` 统计连通耗时最长的一次，`slowReused` 统计使用既有连接仍耗时至少一秒的请求。`attemptsBeforeMetadata` 和 `heldForProbe` 是本地预检延后的次数。`p50_s` 与 `p95_s` 是单次 K 线 HTTP 的耗时分位数。`selections` 记录选路次数，`allGroupsActive` 记录当时所有候选出口组都已有请求的次数，包含首次放置和重新检查，不代表所有配额耗尽。

`slot_s`、`http_s`、`pacing_s` 是下载位占用、HTTP 调用以及关联到 HTTP 的 CCXT 等待累计秒数。重叠请求分别累计。Windows 上跟踪时间线的时钟分辨率为 15.625 毫秒，累计值会受取整影响。#946 提供的 `physicalSlot_s` 与 `physicalHttp_s` 使用同一个高精度计时器，表中的累计量优先采用这两个指标。`wall_http_s` 是至少有一个 HTTP 在途的时间，`wall_pacing_only_s` 是没有 HTTP 但观察到关联节流的时间，`wall_other_s` 是剩余部分，包含查询、排队、校验、落库及未单列的等待。只有后三个区间在单次运行内可以相加。计时包含 CCXT 的 HTTP 处理，无法由此拆出纯线路传输耗时。`matched` 及 `equalLatency` 中的 `hold` 用仓库的计量脚本。`replay`、`live` 和 `equalLatency` 中的 `recovery` 额外跟踪信号量获取和归还，跟踪开销与 `matched` 不完全相同。浏览器 `startup`、`first`、`fifty`、`ready` 均为毫秒。

回退调度改动时可只回退 #946 的产品提交，保留 #916 的两处容量修复。无需迁移行情数据库、修改代理配置、关闭 CCXT 节流或重置配额。
