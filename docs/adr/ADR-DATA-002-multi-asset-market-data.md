# ADR-DATA-002：多市场行情——统一数据来源契约，进入系统后数据平等

- 状态：Accepted（2026-11-26 用户确认，§10 的 Q1–Q7 全部按提议执行）
- 日期：2026-11-26
- 基线：`main@1a12541fe`（1.0.1）
- 关联：#572（数据、存储与行情来源）、#455（provider→venue 选择与旧引用映射）、#353（Bybit 与非 CCXT 自定义 provider）、
  #176（账户同步复用 CCXT）、#169（导入 K 线并入 `candlescope.db`）、1.2 插件层合并（16 个 `plugin_*` 包）、
  ADR-DATA-001（#621，按品种回补规划，以 identity 为键）
- 不在本 ADR 内：TradFi 实盘下单、期权、基本面与新闻、行情再分发。

## 1. 背景

### 1.1 目标

支持更多品种：美股、ETF、商品期货、原油、黄金、外汇等。

- 尽量用免费来源。开源项目不提供共享 key，由用户自己注册并填入 API key，数据只存本机。
- 实时和历史都要。
- **除了数据插件本身，进入系统后的数据要平等**：图表、指标、警报、策略（固定历史、FOLLOW、持续）、
  回放和练习账户都能用，不因来源或资产类型被区别对待。

### 1.2 现在有三条数据接入路线

| 路线 | 位置 | 能力 | 限制 |
| --- | --- | --- | --- |
| 内置 Python provider | `backend/app/exchanges/plugins/`（binance、okx、twelvedata）；CCXT 连接器 `exchanges/ccxt_ext/`（固定版本 fork 的 105 个交易所） | 最全：序列身份、交易日历、WS、限流、归档 | key 只能走环境变量（`INGESTION_TWELVE_DATA_API_KEY`，`data_engine/ingestion/config.py:181`），没有界面；内部接口 `ExchangePlugin`（`exchanges/plugin.py`）有十个方法，偏底层，Twelve Data 插件约 2,200 行 |
| Platform v2 公共 provider | `symbol-provider/1` + `market-data-provider/1`，sidecar，`candlescope.stream/1`；宿主侧 `plugin_provider_v2/runtime.py` | 操作层级合适：`symbols.list`、`history.read`、`stream.open/poll/close` | 只有 mock 参考实现；只有 K 线和深度；见 §1.3 第 6 条 |
| 统一 `.cspkg` full-trust 后端入口 | `plugin_lifecycle/` | 有宿主进程全部权限，有安装审核与摘要确认 | 没有注册数据来源的正式接口；startup 目标里没有 exchange registry |

Twelve Data（M1/M2，`docs/TRADITIONAL_MARKET_DATA_M1_zh.md`、`M2`）是传统金融来源的现成样板：
`identity.py`（序列身份）、`calendar.py`（XNYS 日历）、`runtime.py`（共享 WS 连接池）、按 credit 限流。

### 1.3 进入系统后并不平等

以下是读代码的结论，没有用真实 key 把 Twelve Data 的股票序列跑过策略和回放。

1. **序列身份在下游丢失。** 图表、存储、回补、指标都按 `KlineSeriesIdentity`
   （`data_engine/series_identity.py`：provider_id、venue、asset_class、series_variant、price_adjustment、
   session_variant、volume_semantics）区分序列，但下面几处只用 `exchange + market_type + symbol (+ interval)`，
   读不到时回落到默认的加密身份：
   - 策略测试：`ChartContextRequest`（`backtest/chart_context.py:41`）
   - 研究来源：`CurrentChartSource`（`research_data/contracts.py:93`）
   - 回放：`ReplaySeriesIdentity`（`replay/catalog.py:87`）
   - 数据准备：`query_klines(...)` 不传 `series_identity`（`data_preparation/bar_adapter.py:136`）

   前端的 FOLLOW 和持续策略会带 identity（`ChartStrategyTesterCellBridge.tsx`、`ContinuousStrategyPanel.tsx`），
   固定历史测试和回放不带。
2. **默认 24×7、每分钟一根。** 数据准备用 `(end-start)//60_000` 判断完整性（`data_preparation/bar_adapter.py:142`），
   股票收盘、节假日、期货日内休市都会被判成不完整。日历注册表已经存在（`data_engine/history/calendar.py`，
   有 `count_expected`、`expected_opens`、`open_segments`，Twelve Data 已注册 XNYS），只是这些消费方没用。
3. **持续策略写死加密货币。** `backtest/continuous_definition.py:50` 只收原生加密 UTC 1m OHLCV，
   期货只收 binance；前端 `strategy-research/researchSelectedVersion.ts:51` 和
   `backtest/continuous/ContinuousStrategyPanel.tsx:96` 也一样。
4. **功能按交易所名字开关。** 后端 19 处、前端 8 处（不算只读账户和命名）判断 `exchange == "binance"` / `"okx"`（§5 逐条列出）。
5. **模拟账户按加密永续设计。** `simulation/kernel.py` 有 `contract_multiplier`，但没有现金股票账户、
   期货每手保证金、休市不成交、开盘跳空这些规则。
6. **公共 provider 不能接带 key 的来源，产出的序列只能是加密身份。**
   - `secrets.use` 在 `UNAVAILABLE_HIGH_RISK_PERMISSIONS` 里，不可授予（`plugin_security_v2/grants.py:59`）。
   - 网络网关只允许 HTTPS；请求头白名单只有 `accept`、`content-type`、`if-modified-since`、`if-none-match`
     （`plugin_gateway_v2/network.py:31`），没有认证头，也不能开 WebSocket。
   - provider 没有 `supports_history_identity`，`exchanges/history_identity.py` 只接受默认身份，
     所以股票、期货只能被当成 24×7、币本位成交量的加密序列。
7. **凭据。** 只有 OKX 只读账户有 macOS Keychain 存储（`readonly_accounts/credentials.py`），Windows 没有；
   数据来源的 key 只能放环境变量。

### 1.4 已经在门口的 TradFi 数据

2026-11-26 拉取 Binance U 本位公共 `exchangeInfo`（无需 key）：有 249 个 `contractType = TRADIFI_PERPETUAL`
（246 个 TRADING），按 `underlyingType` 分：

| 类别 | 数量 | 例子 |
| --- | --- | --- |
| EQUITY（美股、ETF） | 209 | AAPL、NVDA、TSLA、SPY、QQQ、IWM |
| HK_EQUITY / KR_EQUITY / CN_EQUITY | 17 / 8 / 2 | HK0700、SAMSUNG、CXMT |
| COMMODITY | 8 | XAU、XAG、XPT、XPD、COPPER、CL（WTI）、BZ（Brent）、NATGAS |
| FX / PREMARKET | 1 / 4 | USDBRL；Pre-IPO 合约 |

- 24×7 交易：XAUUSDT、AAPLUSDT、CLUSDT 在 2026-11-21 至 11-23 的 1h K 线里，48 根周末 K 线都有成交量。
- `data.binance.vision` 有月度归档（`XAUUSDT-1m-2026-10.zip` 返回 200）。
- 实际运行的 Binance U 本位目录走 CCXT 通用加载（`ccxt_ext/generic.py` 的 `load_ccxt_symbols`），246 个
  TRADING 合约已经在目录里，只是没有分类，看起来和加密永续一样。原生目录
  （`exchanges/plugins/binance/adapter.py` 的 `_load_futures_symbols`）只放行 `PERPETUAL`，会把它们过滤掉。
  （本节初稿把原生目录当成了实际路径，D0 实测后更正。）
- CCXT 4.5.60 不认识这个合约类型，只是因为交割日是远期占位值 `4133404800000`，才碰巧被归成 swap
  （`binance.parse_market`，249 个里 248 个；SETTLING 的 ANTHROPICUSDT 有真实交割日）。
- 其他 CCXT 交易所的 TradFi 合约已经作为普通 swap 混在目录里，没有分类，并按 24×7 处理。
  CCXT 4.5.60 支持 Hyperliquid HIP-3 市场（`xyz:GOLD`、`xyz:CL`、股票，需要 `hip3.dexes` 选项），
  CandleScope 目录是否已加载它们未核实。
- （D0b 实测，2026-11-26）13 家 CCXT 交易所在自己的市场数据里标了资产类别，已按标记分类：OKX `instCategory`、
  Bybit `symbolType` + `marketRegion`、Bitget v3 `instrumentType`（v2 合约列表只有 `isRwa`，需多请求一次）、
  BloFin `assetClass`、Gate `contract_type`、KuCoin `assetClass`、XT `tags`、Kraken `category`、Deribit
  `underlying_type`、Crypto.com `product_type`、WEEX/Phemex 的 TradFi 子类型、Hibachi `category`；BingX 没有类别字段，
  按它资产代码的 `NCSK/NCCO/NCFX/NCSI` 命名空间分类。同一个标的各家归类不一（PAXG/XAUT 在 Bitget、Gate、KuCoin
  等是金属，在 Bybit、Kraken、Deribit 是加密；BloFin 把 XAU、XAG 标成 Crypto），一律以交易所自己的标记为准。
  Hyperliquid HIP-3 已在目录里（CCXT 默认只加载前 9 个 dex，现改为全部），但市场数据没有类别字段，暂不分类。
  HIP-3 市场由部署者无许可上架，名字会被复用、改名或下架；手工维护的 `dex:NAME` 表会悄悄过期，错标比不标更糟。
  等 Hyperliquid 提供资产类别，或合约 v2（D6）允许 provider 自己声明后再分类。
  MEXC、HTX、Toobit、Paradex、LBank、Lighter、WOOFi Pro 没有可靠类别标记，不分类。
- 交易时段（2026-11-21/22 周末 1h K 线）：上述交易所的黄金、原油、股票合约都 24×7 有成交；例外是
  BingX 外汇（`NCFX…`，周五 22:00 至周日约 18:00 UTC 无 K 线）和 Hibachi（外汇和 XAG 周末无成交）。
  股票合约在 Deribit、Crypto.com、Kraken 有零成交的小时，但 K 线不缺。
  Hyperliquid HIP-3 也是 24×7：10 个 dex 里有活跃市场的是 xyz、para、io、mkts，共 178 个，周末 48 根 1h K 线都在。
  股票、ETF、指数有零成交的小时，但 K 线不缺；11-24 才上线的 3 个市场，上线后也没有缺口。
- 分类只决定搜索里的标签，不决定能否画图。图表要求 K 线边界有证据（`native_bar_spec`，ISSUE 117）：
  现在只有 OKX、Binance 有声明，Bybit、Bitget 的 linear 1m 和 Gate 的 linear 5m 有 fixture；
  BingX、BloFin、KuCoin、XT、Kraken、Deribit、Crypto.com、WEEX、Phemex、Hibachi、Hyperliquid 的合约能搜到，
  但图表拒绝所有周期（"has no historical base interval that can compose 1h exactly"）。这些交易所要画图，需另做边界核验。

这些合约价格不是交易所原始行情：有资金费率和基差，周末价格由该交易所自己撮合。

## 2. 决定

1. **供应商差异只存在于数据来源（provider）内。** 进入系统后，所有消费方只认四样东西：
   序列引用（SeriesRef，§3）、品种规格（InstrumentSpec，§4）、交易日历（§4）、能力声明（§5）。
   不按来源名字分支，也不按资产类型分支。
2. **功能按能力开放。** 数据平等不等于所有功能都能用于所有数据。来源声明了能力就能用；
   没声明就明确提示不支持，绝不静默降级。
3. **统一契约，不统一运行方式。** 一个公共 provider 契约（§7），三种托管方式只决定信任级别，不决定功能。
4. **宿主负责难的部分。** 回补规划（ADR-DATA-001）、限额、重连、缺口账本、聚合、最终性校验和存储都由宿主做；
   provider 只把供应商协议翻译成契约。
5. **凭据由宿主保管（§8）。** key 只存本机，插件看不到明文，不做数据中转。
6. **向后兼容。** 不传 identity 等于现有默认加密身份；不迁移数据；已冻结的策略和回放 hash 不变。

## 3. 序列引用 SeriesRef

```text
SeriesRef = 路由 (exchange, market_type, symbol, interval)
          + KlineSeriesIdentity (provider_id, venue, asset_class, series_variant,
                                 price_adjustment, session_variant, volume_semantics)
```

- 不新增身份维度。现有 7 个维度已经覆盖股票、ETF、外汇、指数、商品（Twelve Data M1）。
- SeriesRef 进入：`ChartContextRequest`、`CurrentChartSource`、`ReplaySeriesIdentity`、数据准备的 requirement、
  练习账户的品种引用、导入数据集（§7.4）。
- 线上格式：在现有字段旁加可选的 `identity` 对象（与 FOLLOW 请求一致）。缺省时解析为
  `KlineSeriesIdentity.for_exchange(exchange)`。
- hash 规则：只有 identity 不是该交易所的默认值时才写进冻结上下文和 hash，所以现有运行、回放和工作区的 hash 不变。
- **期货换月**用 `series_variant` 表达：`contract`（单个到期合约）、`continuous.unadjusted`、
  `continuous.back_adjusted`、`continuous.ratio`。换月规则（按成交量、按持仓、到期前 N 天）记在派生序列定义里，
  复用合成序列（`docs/synthetic-series.md`）。策略在连续合约上成交时，按当时的主力合约记账；回放显示换月标记。

## 4. 品种规格与交易日历

### 4.1 InstrumentSpec

`SymbolInfo`（`exchanges/models.py:509`）已有：price_tick_size、quantity_step、min_quantity、contract_multiplier、
contract_value_model、currency、provider_id、venue、venue_mic、asset_class 等身份字段、underlying_symbol、
entitlement、delay_seconds、redistribution、上市/到期时间。还需要补：

| 字段 | 用途 |
| --- | --- |
| `underlying_class` | equity / commodity / fx / index / crypto。用于分组和关联，不进入序列身份 |
| `calendar_id`（品种级，可覆盖市场级） | 同一个市场里交易时段不同的品种 |
| `account_model` | `crypto_linear` / `crypto_inverse` / `cash_equity` / `futures_margin` |
| `funding` | 有没有资金费率 |
| `margin_per_contract`、`fee_defaults` | 期货保证金和默认手续费；没有就让用户填，不猜 |

模拟内核只读这些字段，不判断"这是不是股票"。

### 4.2 用交易日历判断完整性

- 所有"是否完整"和"有没有缺口"的判断改用 `calendar.count_expected` / `expected_opens`，
  替换 `(end-start)//60_000`。24×7 只是 `crypto.24x7.utc` 这一种日历。
- 回放跳过休市；策略在休市时不成交；隔休市的挂单在开盘时按开盘价判断成交（跳空）。
- provider 必须为每个市场（可选：每个品种）声明 `calendar_id`。未注册的日历直接拒绝，这是现有行为。
- 第一版只用一个日历：同一序列的盘前盘后作为另一条 `session_variant` 序列，不混进常规时段。

D2d 的拆分（CCXT 交易所的日历和缺口审计）：

- **D2d1 缺口审计的日历报错。** 存过 Twelve Data 股票后，后台缺口审计每轮都报
  "intraday calendar is available only from 2000-01-01 through 2045-12-31"，补缺检测每隔几秒报一次。原因有两个：
  审计为了拿序列的日历，按 0..0（1970 年）规划了一个占位区间；库已经存到最近收盘时，补缺检测问的是库尾之后的区间，
  开始晚于结束，Twelve Data 日历把这种空区间也当成超出 2000–2045。现在审计直接取日历（`series_calendar`），
  不规划区间；空区间和其他日历一样没有开盘点。2000–2045 以外的非空区间仍然拒绝。
- **D2d2 BingX、Hibachi 的日历（推迟，2026-11-29 决定）。** BingX 外汇（`NCFX…`，周末无 K 线）和 Hibachi（外汇和 XAG 周末无成交）
  不是 24×7。但这两家的 K 线边界都没有核验（`native_bar_basis_unknown`），图表拒绝所有周期，连加密合约也一样，
  序列存不进来，日历没有作用对象；Hibachi 的目录本地也加载不了。所以不在 1.1 做，等核验这两家的 K 线边界时一起做：
  按品种的日历放在目录行上，由 `exchange_policy.resolve` 读品种元数据时选用。在那之前它们照旧不能画图，不会误报缺口。

D5 的拆分（模拟账户）：

- **D5a 休市和跳空。** 练习账户在休市时不成交：休市时下的市价单和可立即成交的限价单挂到下次开盘，按开盘价成交；
  隔休市的挂单按开盘价判断（限价单在开盘价更优时按开盘价成交，止损单按开盘价加滑点成交），之后照常按 K 线路径撮合。
  只对有交易日历的市场生效，24×7 市场按构造不变。回测内核已经按开盘价处理跳空（`_adverse_stop_fill_price`、
  `_limit_gapped`），持续策略的前向运行在 D2c3 已拒绝有交易时段的市场，都不用改。
- **D5b 账户模型来自品种。** `SymbolInfo.account_model`：`cash`（全额、只做多：现货加密、股票、ETF；§4.1 的
  `cash_equity` 合进这里，因为现货加密规则相同）、`crypto_linear`、`crypto_inverse`、`futures_margin`。
  合约规则（`contract_rules.py`）按现货/线性/反向填写，Twelve Data 的股票和 ETF 声明 `cash`，期权不声明。
  练习账户按它决定杠杆、做空和对冲，替换 `market_type == "futures"`：其他交易所的线性永续（如 Gate `swap.linear`）
  由此可以做空和加杠杆；反向合约和每手保证金期货暂不能开仓（`TRADING_ACCOUNT_MODEL_UNSUPPORTED`），已有持仓仍可平仓。
  没有声明或目录还没加载的品种保持原规则（`futures` 按线性，其他全额只做多）；
  `GET /trading/market-rules` 让下单面板和后端用同一个答案。
- **D5c 现金股票。** 全额买入、不能卖空（D5b 的 `cash` 已经如此）。数量按品种的数量网格（`quantityStep`、
  `quantityOrigin`、`minQuantity`，单位是基础资产，股票就是股）：Twelve Data 的股票和 ETF 声明交易所的整股（步长 1、
  最少 1），声明碎股步长的来源按它的步长；不在网格上的数量拒绝（`TRADING_QUANTITY_RULE`），一次平掉整个持仓的单子除外，
  因为持仓可能早于网格。网格只用于 `cash`：合约品种的网格按张数计，练习账户的数量是基础资产，留给 D5d。
  手续费用账户自己的费率，下单面板显示出来；现有来源都不发布按品种的手续费（CCXT 的 maker/taker 是交易所默认档位，
  不代表用户的实际费率），所以 `fee_defaults` 暂不填，不猜。账户币种和品种报价币种不一致时（如 USDT 账户交易 USD 股票），
  下单面板明确提示练习账户按一比一记账、不换算货币。
- **D5d 期货每手保证金。** 练习账户的数量始终是基础资产（期货是标的单位），所以盈亏 = 价格变动 × 数量
  = 价格变动 × 合约乘数 × 手数。合约品种的数量网格按张数计，换算成基础资产：步长、origin、最小值都乘以
  `contractMultiplier`（OKX 每手 0.01 张、每张 0.01 BTC，步长就是 0.0001 BTC）；反向合约和没有合约大小的品种不套网格。
  `futures_margin` 可以做多做空，保证金 = `margin_per_contract` × 手数，与价格和账户杠杆无关。`SymbolInfo.margin_per_contract`
  由来源填写；来源没给就让用户为这个账户填经纪商的数字（`PUT /trading/accounts/{id}/contract-margins`），不猜，
  没填之前开仓返回 `TRADING_MARGIN_REQUIRED`。有持仓时可以改，不能清空。没有合约大小的 `futures_margin` 品种不能开仓。
  现有来源还没有声明 `futures_margin` 的品种，D7、D8 的期货来源会用到；手续费仍按账户费率乘名义价值。

## 5. 用能力声明替换名字判断

能力声明挂在 `ExchangeCapabilities`：通道矩阵（`channels`，schema v3 的 `history_policy` 等）之外，新增具名角色
`roles`（`CapabilityRole(role, market_types, contract)`）。消费方问"这个市场声明了哪个角色、由哪个契约提供"，
不再比较交易所名字。`contract` 写明具体实现，所以只有一种实现的功能仍可以拒绝其他契约。

不能直接用通道代替：OKX、Bybit 等从 CCXT 通道合并得到资金费、持仓量历史，按通道放开会改变 OKX 的现有行为。
所以这些判断都改成显式角色，目前由原生 Binance 声明（Gate 只声明 5m 持仓量网格）；CCXT 的 `binanceusdm`、OKX 等场所不声明。
查询走交易所注册表；命令行工具和测试未初始化注册表时，内置的 Binance、OKX 直接读静态能力文档
（`app/exchanges/roles.py`，前端 `features/exchange-support/capabilityRoles.ts`）。

| 现有判断 | 改成 | 阶段 |
| --- | --- | --- |
| `replay/trade_import.py`（2 处）、`replay/remote_trade_archive.py`（2 处）、`replay/official_trade_history.py`、`data_preparation/trade_adapter.py`、`market_data/trade_flow_service.py` 缺口修复、前端 `trade-flow/tradeFlowHistoryApi.ts` | `trades.history.archive`（契约 `binance.public-data.um-agg-trades.daily/1`，Binance futures） | D3a |
| `replay/training/historical_book.py`（2 处）、`replay/training/admission_rules.py` 盘口辅助 | `book.history`（契约即归档来源 `BINANCE_USDM_DIFF_DEPTH_CAPTURE`） | D3b |
| `replay/training/hedge_inputs.py`、`admission_rules.py` 双向持仓、前端 `replay/trainingHubModel.ts` 双向持仓（改看后端计划的拒绝原因） | `hedge.public_history`（契约 `binance.usdm.hedge-public-history/1`：规则、费率、标记价、资金费归档） | D3b |
| `replay/training/display_service.py` 严格原生周期 | `history.native_archive`（契约 `binance-public-kline-v1`，Binance spot） | D3b |
| `data_preparation/replay_origin.py`、`data_preparation/market_random.py` | `history.earliest_page`（契约 `binance.klines.start-time-ascending/1`：按 startTime 升序翻页，能探到最早一根；Binance spot、futures） | D3b |
| 前端 `trainingHubModel.ts` 默认选中 | 优先选声明了 `hedge.public_history` 的市场；拿不到交易所目录时选第一个可用市场 | D3b |
| `backtest/continuous_definition.py` 期货、前端 `strategy-research/researchSelectedVersion.ts`、`ContinuousStrategyPanel.tsx` | `contract_rules`（契约 `BINANCE_USDM_LINEAR_BASE_QUANTITY`：线性、按基础资产数量，Binance futures）；实时和日历已在 D2c3 改完；前端在交易所目录未加载时交给后端判断 | D3c |
| `backtest/pine_risk_stops.py` | 市场声明的日历是 `crypto.24x7.utc`（OKX 由此可用 Pine 日内风控；窗口契约 id `BINANCE_UTC_24_7_V1` 进 hash，保留原名） | D3c |
| `backtest/pine_requested_data.py`、`indicator/pine_host_inputs.py`（2 处）、`backtest/strategy/pine_engine.py` | Pine ticker 命名（`.P` 后缀）移到 symbol normalizer：`pine_ticker()` / `storage_symbol_from_pine()`，默认原样返回，Binance 对 futures/usdm/swap 加减 `.P` | D3c |
| `market_data/service.py` 混合资金费、前端 `useAdvancedMarketDataRuntime.ts` 请求 `view=hybrid` | `funding.hybrid_history`（契约 `binance-premium-index-cumavg-v2`：结算之间按 1m 溢价指数估算，Binance futures） | D3d |
| `market_data/service.py` 有界资金费结算页 | `funding.settlement_history`（契约 `binance-usdm-regular-settlement-v1`：固定结算周期，能证明哪些结算已覆盖，Binance futures） | D3d |
| `market_data/service.py` 持仓量网格（Binance 全部周期、Gate 5m 名字判断）、前端 `useAdvancedMarketDataRuntime.ts`（3 处） | `open_interest.native_grid`（契约 `binance-oi-grid-v2`，Binance futures，所有周期；`gate-oi-grid-v1`，Gate `swap.linear`/`swap.inverse`，只有 5m，由 CCXT 目录声明）；前端只对覆盖所有周期的 `binance-oi-grid-v2` 走网格，Gate 前端行为不变 | D3d |

错误码保持原样（如 `HEDGE_BINANCE_USDM_REQUIRED`），前端和测试按它们映射提示。

只读账户里的 OKX 判断（前端 `readonly-accounts/*`）属于账户领域，由 #176 处理；`utils/symbolKey.ts:35` 的
Binance 品种键规范化和 `i18n/t.ts` 的显示名属于命名，不是功能开关。数据引擎内部（`ingestion`、`storage` 围栏、
`ccxt_ext`）按场所实现协议，也不在本 ADR 内。
新代码规则：消费方出现 `exchange ==` 一类判断时，评审要求改成能力。

## 6. 实时数据：先临时，后最终修正

免费来源常见的情况是：实时只有部分成交（IEX）或只有 tick，历史才是全市场数据。

- 实时 K 线以 `forming` 进入，`source_quality` 标明来源，例如 `derived_from_iex`、`derived_from_ticks`。
  tick 来源由宿主聚合成 K 线。
- 收盘后，宿主用 REST 拿到全市场 K 线，通过 `bar.amended` 修正为 `final`（`candlescope.stream/1` 已有
  forming/final/corrected 语义）。一条序列里最终只有一种口径；策略 FOLLOW 和回放读 final。
- 延迟用已有的 `SymbolInfo.delay_seconds` 和 `entitlement` 表达：0 为实时，900 为延迟 15 分钟，日终另有标记。
  界面显示延迟；FOLLOW 和持续策略拒绝延迟来源，除非用户明确接受。

## 7. 统一 provider 契约 v2

### 7.1 契约

`market-data-provider/2`（与 `symbol-provider/2` 成对），在 v1 的操作上增加声明：

```jsonc
{
  "kind": "market-data-provider/2",
  "configuration": {
    "exchange": "alpaca",
    "dataPlane": "candlescope.stream/2",
    "markets": [{
      "id": "stock", "assetClass": "stock", "venue": "xnys",
      "calendarId": "xnys.regular", "currency": "USD", "accountModel": "cash_equity"
    }],
    "channels": [
      { "kind": "kline", "marketTypes": ["stock"], "history": true, "realtime": true,
        "intervals": ["1m", "1d"], "finality": "explicit", "corrections": true,
        "realtimeSourceQuality": "derived_from_iex", "delaySeconds": 0 },
      { "kind": "trade", "marketTypes": ["stock"], "realtime": true }
    ],
    "credentials": [
      { "id": "keyId", "label": "API Key ID", "inject": { "header": "APCA-API-KEY-ID" } },
      { "id": "secret", "label": "Secret", "inject": { "header": "APCA-API-SECRET-KEY" } }
    ],
    "quotas": { "ratePerMinute": 200, "wsSymbols": 30 }
  }
}
```

- `symbols.list` 每行返回完整的 SeriesRef 身份和 InstrumentSpec。
- 新增 `trade` / `quote` 实时通道，由宿主聚合成 K 线。
- 宿主校验声明（日历必须已注册、身份维度合法、额度有上限），然后接入同一条
  ingestion → 存储 → 聚合 → 回补管线。v1 manifest 继续有效，按默认加密身份处理。

### 7.2 三种托管方式

| 方式 | 谁 | 运行 | 网络与凭据 |
| --- | --- | --- | --- |
| 内置 | Binance、OKX、Twelve Data、Alpaca（D7，2026-12-06 用户决定内置） | 进程内 | 直接访问；凭据从宿主凭据库取 |
| 可信包 | CCXT 连接器、天勤等第一方或用户审核过的包 | 进程内，沿用 `.cspkg` full-trust 后端入口与安装审核 | 同上 |
| 沙箱 sidecar | 社区插件 | 现有 sidecar 隔离 | 宿主代为联网：HTTPS（v2 先做），宿主托管的 WSS（之后）；凭据由网关按声明注入 |

原有的 Binance、OKX、Twelve Data 和 CCXT 不重写，在宿主内部包一层适配器接到契约 v2 上。
`ExchangePlugin` 保留为宿主内部接口；`ProviderExchangePlugin` 已经是"契约 → 内部接口"适配器的雏形。
不另造插件系统（与 #455 的约束一致）。

### 7.3 CCXT 连接器

- **做成边界清楚、版本独立的连接器包，但留在进程内。** 它的每次网络请求都要经过宿主的共享限额、代理池和 WS 租约
  （`ccxt_ext/hooks.py`、`admission.py`、`docs/public-market-admission.md`）。挪到独立进程就得跨进程重建这些机制，
  深度和成交数据的延迟也会变差。
- **版本管理用现成的**：`backend/ccxt-fork.lock.json`（上游与 fork 提交、wheel 摘要、自定义 schema）、
  `backend/scripts/verify_ccxt_runtime.py`（必需方法检查）、插件发布标签 `candlescope-plugin-*`。
  宿主声明能接受的连接器版本范围和必需 schema；不满足就拒绝加载，不回退（D6c 已做，见 §7.5「D6c 的决定」）。
- **它是交易所连接器，不只是数据插件**：行情 + 账户（#176），契约按两个 contribution 设计。
- **独立发版本身不会开放更多品种**：品种来自交易所运行时返回的目录。TradFi 分类按交易所写在
  `exchanges/venue_underlyings.py`（原生目录和 CCXT 目录共用），不依赖升级 CCXT。

### 7.4 用户自己接数据

| 档 | 方式 | 说明 |
| --- | --- | --- |
| 零代码 | 导入 CSV/Parquet（D2e 起可声明交易日历） | 现在导入的数据走 `local-*` 和 `local_bar`（`replay/local_bar_repository.py`），策略走 `ImportedDatasetSource`，两条路分开。改成一个"本地 provider"，产出同样的 SeriesRef，和 #169 并库一起做 |
| 写脚本 | Python 模板实现 `symbols`、`history`、可选 `stream`，加一份声明清单 | 从文件夹热加载开发；用 `packages/plugin-conformance` 做一致性检查；分页循环、限流、重连、缺口由宿主负责 |
| 填 key | 内置来源在设置页填 key | §8 |

### 7.5 D6 的拆分与 D6a 的契约

D6 拆成五步（2026-11-30）。1.2 的插件层合并等 #351，不在 D6 里做。

- **D6a 契约 v2 的声明和宿主适配。** 内容见下文。
- **D6b 凭据和额度。** `credentials`（按声明注入请求头、查询参数）和 `quotas` 加到 `market-data-provider/2`。
  沙箱 provider 只拿到凭据句柄，联网走宿主代理的 HTTPS（Q6）。凭据库沿用 D4。内容见下文「D6b 的决定」。
- **D6c CCXT 连接器。** 按 §7.3 拆出边界，加版本检查：宿主声明能接受的版本范围和必需 schema，不满足就拒绝加载。
- **D6d 本地 provider。** 导入的 CSV/Parquet 由一个本地 provider 提供，产出和其他来源一样的 SeriesRef（§7.4）。
  #169/#170 里本地导入 K 线的部分由 D6d 负责。#170 的指标结果持久化不在 D6。
- **D6e 逐笔和报价通道。** `trade`、`quote` 实时通道由宿主聚合成 K 线（`candlescope.stream/2`），
  同时加通道的 `realtimeSourceQuality` 和 `delaySeconds`（§6）。

顺序：D6a → D6b → D7 Alpaca → D6c → D6d → D6e。

**与 ADR-PLUGIN-001 的关系（2026-12-08，用户已接受 ADR-PLUGIN-001）。**

- 应用构建 Platform v2 时用 `allow_legacy_execution=False`（`plugin_core_v2/bootstrap.py`），v2 bundle 在打包后的应用里一个都不会启动。
  所以 D6a 和 D6b 的 `symbol-provider/2`、`market-data-provider/2`（序列身份、凭据、额度）是宿主契约，目前只有测试能用到，用户还用不了沙箱 provider 插件。
- ADR-PLUGIN-001 的 P3 把 provider 移进统一插件的生命周期（Q1），之后沙箱 provider 才能在应用里运行。
- D6e（逐笔和报价通道）放在 P3 之后，基于统一 provider 做，不在 Platform v2 上做。
- P5 会把这些包挪到 `app/plugins/` 下（Q3），`plugin_provider_v2` 和网关进 `app/plugins/capabilities/`。本节和 D6a、D6b 列出的插件层路径到时以 ADR-PLUGIN-001 为准。
- D6c 和 D6d 不依赖 P3：D6c 不改插件层文件，D6d 按内置方式做。

**D6a 的决定。** §7.1 的示例以这里为准。

- 新增 `symbol-provider/2` 和 `market-data-provider/2`，必须成对。一个交易所 ID 的两个 contribution
  版本必须相同，不能 v1、v2 混用。v1 manifest 不变，仍按默认加密身份处理。
- 市场只在 `symbol-provider/2` 的 `marketTypes` 里声明一次。v1 已经在这里声明 `calendarId`，
  所以 market-data 不再另列 `markets`。每个市场在 v1 字段上增加：
  - `assetClass`（必填）：`crypto`、`stock`、`etf`、`forex`、`index`、`commodity`、`futures`。
  - `venues`（可选，1–64 个小写 ID，默认只有交易所 ID）：这个市场的品种能在哪些交易场所。
  - `currency`（可选）：大写币种代码，品种行可以覆盖。
  - `accountModel`（可选）：取值同 `SymbolInfo.account_model`（`cash`、`crypto_linear`、
    `crypto_inverse`、`futures_margin`）。
  - `seriesVariant`、`priceAdjustment`、`sessionVariant`（可选，小写 ID），以及 `volumeSemantics`
    （可选：`base_asset`、`shares`、`contract_count`、`unavailable`）。不填时取 SeriesRef 的默认值。
- 宿主注册 v2 provider 时检查市场的 `calendarId` 和通道 `barBasis` 里的 `calendarId` 都已注册，
  没注册就拒绝加载，不等到回补时才报错。v1 不加这条检查。
- `symbols.list` 返回 `candlescope.provider-symbols-page/2`。品种行比 v1 多四个可选字段：
  - `venue`：必须在所属市场的 `venues` 里。市场声明了多个 venue 时必填。
  - `currency`。
  - `displayName`。
  - `marginPerContract`：只用于 `futures_margin` 市场。

  v1 provider 返回 page/2，或 v2 provider 返回 page/1，都拒绝。
- 序列身份：`provider_id` 是交易所 ID，`venue` 来自品种行，其余维度来自市场声明。
  一个（市场，品种）只对应一个身份，所以 `history.read` 和 `stream.open` 的 descriptor 不变。
  同一品种的复权、盘前盘后等变体，按不同市场声明。
- 宿主把身份、币种、账户模型和每手保证金写进 `SymbolInfo`。`supports_history_identity` 只接受和声明一致的身份：
  - `provider_id` 是交易所 ID。
  - `venue` 在市场的 `venues` 里。
  - 其余维度和市场声明相同。
  - 周期在这个市场的历史 K 线通道里。
- 这项检查不知道品种，所以只能核对市场声明的 venue。K 线的 `history.read` 和 `stream.open` 发出前，
  宿主再核对一次：请求的身份必须正好是这个品种自己的身份，否则拒绝。
  原因是 provider 只按品种回数据：如果按别的 venue 或交易所默认身份请求，同一份数据会存成第二条序列。
  - 被拒的请求和其他出错的来源一样：回补失败，实时流按原样重试，不会存下数据。
  - 品种行带着正确的身份，所以只有不带身份或带错身份的调用方才会被拒。
  - 回补排队时不提前拦这类请求，因为默认身份的读取路径（日历解析、最新 K 线）也用同一个检查，
    提前拦会影响已存数据的读取。
  - 多 venue 市场按品种目录建 venue 索引，目录缓存有效期内不重复拉目录。
- 数据面仍是 `candlescope.stream/1`，`candlescope.stream/2` 随 D6e。
- 按品种覆盖日历（§4.1）还没做，和 D2d2 一起推迟。
- 参考实现：SDK 示例 `mock_fx_provider`，合成外汇（EURUSD、USDJPY），有 1m 和 1d，
  用已注册的工作日日历 `twelvedata.weekday.24x5.utc`（周一到周五全天，UTC）。
  - 选外汇是因为 mock 的 K 线能和这个日历完全对上。
  - 美股的 NYSE 日历有节假日和提前收盘，mock 要对上就得自己实现一遍交易所规则。
  - 这两个日历 ID 都挂在 Twelve Data 名下。D7 给宿主加了美股日历（`UsEquityCalendar`），Alpaca 用它注册自己的 ID（见 §7.6）。

D6a 改动的插件层文件（为 #351 的合并列出）：

- `backend/app/plugin_core_v2/`：`contracts.py`、`README_zh.md`
- `backend/app/plugin_provider_v2/`：`runtime.py`
- `packages/candlescope-plugin-sdk/`：
  - `src/candlescope_plugin_sdk/platform_v2/`：`provider.py`、`__init__.py`
  - 新增：`examples/mock_fx_provider.py`、`examples/mock-fx-provider.manifest.json`
  - `docs/protocol-v2.md`、`tests/test_platform_v2_market_provider.py`
- `frontend/src/features/plugins/`：
  - `pluginPlatformParsers.ts`、`pluginPlatformTypes.ts`、`pluginRegistries.ts`
  - `pluginLocalization.ts`、`PluginManagementSections.tsx`、`PluginDetail.tsx`
  - `__tests__/pluginPlatformParsers.test.ts`
- 测试：`backend/tests/test_plugin_provider_v2.py`、`backend/tests/plugin_platform_bundle_testkit.py`

**D6b 的决定。** §7.1 示例里的 `credentials` 和 `quotas` 以这里为准。D6b 拆成两步：

- D6b1：契约、权限、网关注入、凭据库、额度。
- D6b2：设置页「数据源」列出插件来源（见下方「D6b2 的内容」）。

D6b1 的内容：

- **声明。** 只有 `market-data-provider/2` 能声明 `credentials`（1–4 个），每个包括：
  - `id`：小写字母开头的驼峰 ID。
  - `label`：设置页显示的名字。
  - `domains`：1–8 个 key 可以发往的主机。
  - `inject`：放进一个请求头（可加 `scheme`，例如 `Bearer`），或者一个查询参数。

  一个插件里的 ID、请求头、查询参数都不能重复。插件自己设置的请求头和宿主传输层管的请求头
  （`user-agent`、`cookie`、`proxy-*` 等）不能用。`authorization` 可以用。
- **权限。** 声明了 key 的插件必须申请 `secrets.use`，scope 列出每个 key 和它的每个主机：
  `{"credentials": [{"id": "apiKey", "domain": "fx.example.com"}, ...]}`。这些主机也必须在 `network.connect` 的 scope 里。
  - 按 key 和主机成对列出，插件更新时如果把某个 key 改发到别的主机，scope 就变了，要用户重新授予。
  - 宿主开放 `secrets.use`，但契约只允许它用于这些声明的 key。没声明 key 的插件申请它，清单校验就拒绝。
  - 目前没有已发布的插件申请过 `secrets.use`，这条规则不影响现有插件。
  - 和其他权限一样，`secrets.use` 由用户在插件详情里授予，按 scope 显示 key 和主机。
- **注入。** 插件在一次 `network.http.request` 里写明要用哪些 key（SDK `HostHttpRequest(credentials=...)`）。网关依次检查：
  - 同一次激活持有 `secrets.use` 租约，租约覆盖这个 key 和这个主机，并且授权库里这项授予仍然有效（用户撤销后立即失效，不等插件重新激活）；
  - 这个主机在 key 声明的 `domains` 里；
  - 用户在设置页保存过这个 key。

  检查通过后，网关把 key 加进请求头或查询参数。插件拿不到 key 的值。还有三条限制：
  - 带 key 的请求不跟随重定向，因为重定向可能把 key 带到别处。
  - 响应里原样出现，或任意字符被百分号编码、JSON 转义（`\uXXXX`、`\/`，大小写不限）后出现的 key，换成等长的 DEL 字符（0x7F）。响应长度不变，不会超出字节上限；保存的 key 不含这个字符，遮盖结果不会恰好等于 key；JSON 字符串里允许它，而被遮盖的裸数字会解析失败，不会悄悄变成另一个数。回显的第一个字节落在某个 JSON 转义（`\X` 或 `\uXXXX`）里时，遮盖从这个转义的开头算起，不会留下半个转义；在非 JSON 文本里这只会让遮盖范围变大。经过其他编码（例如 base64）的 key 不处理。
  - 审计只记录 key ID。

  没保存 key 时返回 `PLUGIN_CREDENTIAL_MISSING`。插件把这个错误码传回宿主，K 线读取失败，不会发出请求。密码库读不出的 key 也返回 `PLUGIN_CREDENTIAL_MISSING`（设置页显示为无法读取）；读得出但不合格式的值（例如在系统密码库里被改过）不发送，返回 `PLUGIN_CREDENTIAL_INVALID`：遮盖依赖这个格式。
- **凭据库。** 沿用 D4 的 `data-sources` 存储。
  - 插件的 key 记在来源 `<插件 ID>:<交易所 ID>` 下，没有环境变量，长度 8–1024。8 个字符起，替换响应里的 key 时不会误伤普通短词。key 不能含 `"` 和 `\`：这是 JSON 必须转义的两个字符，排除后网关能认出 key 在 JSON 里的每种写法。
  - provider 注册时，宿主登记这个插件的来源；卸载或停用后撤销登记，撤销放在 provider 关完流之后（关流时可能还要发带 key 的请求）。每个插件的停用是一个独立的任务：调用方被取消，停用照样跑完；下一次停用（例如下一轮对账）等同一个任务结束，免得调用方在流关完之前停掉 sidecar。停用一开始，宿主只再给这个 provider 发关流请求：K 线读取、品种列表和开流都被拒（排队中的请求轮到时被拒，不计入频率和额度），免得关流期间打开的流没人关，key 也不再用于宿主发起的其他请求。插件自己在后台发的请求仍可能带 key，直到停用结束（sidecar 还在运行）。新的实时订阅失败（和交易所撤销登记之后一样，不会退成 HTTP 轮询）；已建好但还没启动的流会话拒绝启动；正在运行的流会话下一次轮询被拒时关掉自己的流并停止，不算故障，也不会因此退成 HTTP 轮询。已知限制：停用开始时已经排到、正在等 sidecar 写入的宿主请求仍会发出；只有历史数据的通道没有流会话，停用期间的新订阅仍按 HTTP 轮询建立，之后和停用前建立的订阅一样处理。
  - 已保存的 key 留在库里，状态里显示为未注册（`registered: false`），只能删除。
    插件更新后不再声明的 key 也一样，显示为 `declared: false`。
  - 卸载时宿主撤销这个插件的 `secrets.use`（key 保留）。重新安装后可以直接用这个 key，但要用户再授予一次。撤销只改已存的授权记录，不读插件文件、不启动插件，和移出注册表放在同一个可恢复事务里提交：插件坏了也能卸载，注册表写失败时授权跟着复原。卸载接口在撤销之前先移除这个插件的 provider，关流时授权还在；最多等 15 秒（等别的对账也算在内），流还没关完也照样撤销（之后的关流不再带 key）。卸载失败时，移除过 provider 的插件由对账重新启动（provider 也重新建立，和启用一样），没有 provider 的插件不受影响。卸载拿到锁开始之后就会做完，请求中途断开也一样，运行时和安装记录不会不一致。已经在图表上的实时订阅不会自动接回加回来的 provider，这和其他对账（启用、停用、更新）一样。用户在插件详情里主动撤销 `secrets.use` 则立刻生效，之后的关流请求也不再带 key。
- **额度。** `quotas` 有两项，可以只写一项：
  - `ratePerMinute`：限制宿主发起的历史页读取和实时流打开，覆盖这个 provider 的所有市场和通道。
    在真正发出调用的那一刻同时检查通道自己的 `ratePerMinute` 和这个额度，两者都满足才发出，并从这一刻推进两边的时钟；不提前预约时间，所以事件循环迟到时也不会让两个调用同时发出，等通道间隔的调用也不会占着额度挡住别的通道。每个通道按到达顺序放行调用；排在前面的读取在等额度时，后面不计额度的 `stream.poll`、`stream.close` 先走。一次只交出一个调用的轮次，由这个调用在真正开始时检查并推进两个时钟：交出后、开始前事件循环卡住也不会打乱间隔，这时被取消也不消耗额度；如果交接期间别的通道用掉了额度，它回到队首继续等。等待中的调用不占并发名额；每个通道只用一个定时器唤醒，不会每个间隔叫醒全部等待者。
    品种页不计入：目录刷新有自己的时限，低额度会让多页目录刷不完。
  - `realtimeSymbols`：同时开着实时流的品种上限。同一品种的不同周期只占一个名额。从打开到关闭完成，这个流都占着名额（从安排关闭的那一刻算起，直到关闭完成）。`stream.close` 的回应只要合规，就表示这个流已经不开着了：`closed` 为 `true` 是这次关掉的，为 `false` 是 provider 早已丢掉它。`stream.open` 报错时 provider 不能留下打开的流，名额随即释放；请求还没送到 sidecar 就被拒（插件未启用、sidecar 没在运行、在途请求已满），或者还在排队等额度时行情就被停掉（不会发出），也释放。宿主确认不了打开或关闭时（超时、回应不合规、SDK 拒收插件返回的结果，或请求发出后被取消），provider 可能还开着这个流，这个品种继续占着名额，但只在收到请求的那次 sidecar 激活期间有效：sidecar 重启或重新激活后不再计入（激活代数对同一入口从不重复），已经不在运行的 sidecar 不占名额，provider 停止时全部清掉。用户停掉行情时，正在进行的关闭会等它完成，不会被取消。超过上限时打开失败，按实时流的原有规则重试。

  provider 自己在后台轮询发出的请求，宿主不计入额度，由 provider 控制在剩余额度内。宿主只能限制自己发起的调用。
- **参考实现。** SDK 示例 `keyed_fx_provider`，和 `mock_fx_provider` 是同一个外汇市场。
  - 每页历史是一次带 `apiKey` 的 HTTPS 请求，key 放在 `x-api-key` 请求头里。
  - 测试用一个假的传输层代替供应商。
- **暂不做。**
  - WebSocket 登录帧注入，等宿主托管 WSS（Q6）。
  - 插件来源的「测试连接」：接口返回 `DATA_SOURCE_CHECK_UNSUPPORTED`。
  - 进程内可信包（D7 Alpaca）读取 key 的接口，归 D7。

D6b1 改动的插件层文件：

- `backend/app/plugin_core_v2/`：`contracts.py`、`runtime.py`（开放 `secrets.use`；告诉 provider 运行时当前的 sidecar 激活代数；`remove_providers`）、`api.py`（卸载前先关 provider 的流）、`README_zh.md`
- `backend/app/plugin_gateway_v2/`：新增 `credentials.py`；`network.py`、`runtime.py`、`__init__.py`
- `backend/app/plugin_provider_v2/`：`runtime.py`、`session.py`
- `backend/app/plugin_security_v2/`：`grants.py`（开放 `secrets.use`；卸载用的 `_revoke_stored_locked`）、`capabilities.py`（`sibling_lease`）
- `backend/app/plugin_installer_v2/`：`installer.py`（卸载在事务里撤销 `secrets.use`；事务日志接受 `uninstall`）
- `backend/app/data_sources/`：`registry.py`、`credentials.py`、`api.py`（不属于插件层，列出供参考）
- `packages/candlescope-plugin-sdk/`：
  - `src/candlescope_plugin_sdk/platform_v2/integration.py`、`runtime.py`（`invoke()` 和 `complete_host_call()` 的非对象结果，错误都带上 `invoke.result` 路径）
  - 新增：`examples/keyed_fx_provider.py`、`examples/keyed-fx-provider.manifest.json`
  - `docs/protocol-v2.md`、`tests/test_platform_v2_integration_gateway.py`、`tests/test_platform_v2_runtime.py`
- `frontend/src/features/plugins/`：`pluginPlatformParsers.ts`、`pluginPlatformTypes.ts`、
  `__tests__/pluginPlatformParsers.test.ts`

D6b2 的内容：

- 设置页「数据源」在内置来源下面加「来自插件」一节，每个插件来源一组：来源名、插件 ID、CandleScope 为载入历史或开启实时数据发出的请求每分钟上限（发出就算，插件自己的后台轮询不算），以及实时品种上限，
  以及每个 key 的保存、替换、删除。key 只显示末四位提示，和内置来源一样。插件来源暂不提供「测试连接」。
- 插件不再声明的 key，以及没有已启用插件使用的来源（插件停用、卸载，或更新后不再要 key；本地服务分不出这三种）照样列出，只能删除，并说明为什么不再使用；这类 key 读不出来时，提示里也不叫用户重新保存。密码库打不开时，读不出的 key 显示「无法读取」，不叫用户重新保存（内置来源一样）。
- 同一个窗口里，状态读取、保存和删除排一个队列（关掉再打开面板也是同一个），较慢的旧请求不会排到新请求后面，旧响应也不会盖掉新状态；面板关掉后还没轮到的状态读取直接跳过。两个窗口同时改同一个 key 时，以本地服务实际写入的先后为准，不保证按请求到达的顺序。
- 保存或删除的请求超时（例如系统密码库弹窗等用户回应超过 30 秒），本地服务可能仍在写入。本地服务在请求到达时就给保存和删除排号（交给工作线程之前），按号逐个执行，超时的那个不会被同一窗口随后发出的改动超过。状态带 `changing`：有保存或删除还在进行或排队时为 `true`。面板看到它就显示「仍在保存」，每秒重读一次，直到写完（约两分钟后停止，读取失败也继续重试）；请求超时后面板也会这样跟进。启动时 key 还在载入的情况沿用同一个跟进。保存的 key 在表单底下变了（超时的改动后来完成，或另一个窗口改了），表单清掉过时的错误和提交过的输入；之后新输入的 key 保留。
- 状态解析按内置来源同样的提示规则读 `pluginSources`；旧版本地服务没有这个字段时当作没有插件来源。
- 插件详情的数据源部分列出 provider 声明的 key 和额度，并说明 key 由 CandleScope 添加、插件看不到；插件未启用时提示先启用，再去设置里添加（设置页只列出已启用插件的 key）。
- 新文案进 30 个语言目录。

D6b2 改动的插件层文件：

- `frontend/src/features/plugins/`：`PluginManagementSections.tsx`（provider 的 key 和额度）、`PluginDetail.tsx`（插件是否启用）、新增 `__tests__/providerRows.test.tsx`
- `frontend/src/features/data-sources/`：新增 `PluginDataSourceSection.tsx`、`useSavedKeyChange.ts`；`DataSourcesSettingsPanel.tsx`、
  `dataSourcesApi.ts`、`dataSourceErrors.ts` 和测试；`backend/app/data_sources/credentials.py`（`changing`）和
  `backend/tests/test_data_source_credentials.py`（不属于插件层，列出供参考）
- 测试：新增 `backend/tests/test_plugin_provider_credentials.py`；`backend/tests/plugin_platform_bundle_testkit.py`

**D6c 的决定（2026-12-08）。** CCXT 仍随应用打包（Q3），这一步只拆出边界、加版本检查，诊断里显示版本。

- **兼容契约在一处。** `backend/app/exchanges/ccxt_ext/connector.py` 每个进程检查一次已装的 CCXT。
  连接器的两个 contribution 用 CCXT 之前都先问它：行情是 `CcxtProvider`，只读账户是 `ReadOnlyAccountService._client`。
  原来分散的检查都改成问它，包括 `hooks.py`、`binance_usdm.py`、`catalog.py` 里的 `ccxt.__version__ == "4.5.60"`，
  以及 `fork_kline.require_fork` 每建一个客户端就读锁文件比对源码提交。
- **宿主接受的构建。** 以下几项都要满足：
  - 版本在 `>=4.5.60,<4.6` 内。用户选了同一 minor，从合格的补丁版本起。
  - 有 CandleScope fork 的构建记录 `candlescope_build.json`：上游版本等于 `ccxt.__version__`，记有源码提交，
    schema 为 `candlescope.binance.usdm.kline.v1`。
  - `binance`、`binanceusdm`、`okx` 三个类带有 fork 的 K 线接口。各自声明的 K 线契约中，schema 依次为 USD-M、USD-M、OKX，
    upstream 等于已装版本。
- **合格构建。** 版本和源码提交都和 `ccxt-fork.lock.json` 一致，才算合格构建。
  - 范围内的其他构建照样加载，日志记一条警告，诊断里标出不是合格构建。
  - 保留的验证证据只对合格构建有效（版本相同、源码提交不同的构建也不行）：交易所设置页不再显示 shadow 和 soak 级别。
- **不满足就拒绝，不回退。** 用户选了后端照常启动。
  - CCXT 的交易所一个都不注册，包括 Binance、OKX 和其余 CCXT 交易所。Alpaca、Twelve Data 和本地数据照常可用。
  - 不会退回普通 CCXT，也不会退回已退役的原生客户端。
  - 只读账户连接时返回 `ACCOUNT_CONNECTOR_INCOMPATIBLE`。这个错误是终止性的，不会重试。
  - 拒绝原因写在 `/api/v1/exchanges/diagnostics` 的 `connectors[].compatibility` 和 `/api/v1/exchanges` 的 `ccxt.connector` 里，
    日志另记一条错误。
  - 以前版本不符时，后端在启动时直接失败。
- **打包不变。** 仍锁定一个确切的 wheel：`requirements.txt`、`ccxt-fork.lock.json` 和 `scripts/verify_ccxt_runtime.py` 都没改。
- **诊断里的版本。**
  - 设置 → 关于 → 环境信息多一行「CCXT」，显示版本。不是合格构建时附上构建提交的前 12 位；被拒绝时显示「不可用」和版本。
  - `/api/v1/support/diagnostics` 加了 `connectors`，诊断包和「提交问题」的环境信息里带上 `ccxt_connector`。
  - 旧版后端不发 `connectors`，前端按空列表处理。
- **源 K 线的来源记录。** `_source_build` 记的是已装的构建，不再从锁文件抄，免得把范围内的其他构建记成锁定的提交。
- **目录。** 目录文档、`ccxt.version` 限制和 `ccxt.version.*` 协议特性都改用已装版本。
  预先计算的目录（浏览器版）必须和已装版本一致。
- **import 边界。** `backend/app` 里只有 `ccxt_ext/` 和下面三个模块可以 import ccxt：
  `readonly_accounts/okx.py`、`readonly_accounts/sync.py`，以及判断 CCXT 限流错误的 `data_engine/ingestion/transport.py`。
  测试 `test_ccxt_is_imported_only_inside_the_connector_boundary` 守着这条边界。
- **已知限制。**
  - 每个进程只检查一次。运行中替换 CCXT 包，要重启后才会重新检查。
  - 范围只核对版本号和 K 线契约。原始消息钩子（Binance 深度增量、聚合成交，OKX ticker 等）依赖上游的内部方法，
    范围内的新补丁版本可能改动这些方法，这类回归只有升级时跑的 shadow 矩阵才能发现（`ccxt_ext/README.md`）。
  - 拒绝针对的是能导入、但不在契约内的构建（版本不对、普通 CCXT、K 线契约不符）。
    CCXT 包整个缺失或导入就出错时，后端仍在启动时失败，和以前一样。
    原因是宿主有多处在导入时就引用 CCXT（交易所路由、`ccxt_ext` 包、只读账户），而 CCXT 是锁定的依赖，随应用一起打包。
  - 连接器被拒时，只读账户界面显示 `ACCOUNT_CONNECTOR_INCOMPATIBLE` 和通用的出错提示，没有专门的恢复说明。
    这种状态打包后的构建不会出现，加一条专门说明要补 30 种语言的翻译，所以没做。原因可以在「关于」页的 CCXT 一行看到。
  - 支持诊断里，前端读不了的版本标签按空值处理，形状不对的条目直接丢掉。连接器信息出错不影响其余诊断。
  - 保留的验证证据（`qualification_manifest.json`）只记 CCXT 版本，没记 fork 的源码提交。D6c 让它只对合格构建生效，
    但不能证明证据就是用锁定的这个提交跑出来的。例如 Bybit 的 soak 是 8 月跑的，早于锁定的 10 月 fork。
    这一点 D6c 之前就是这样。要按提交绑定，得先给证据记上提交，再重跑验证，留给下次升级 CCXT 时一起做。
- **独立更新渠道。** 仍不做（Q3）。
- **D6c 改动的插件层文件：** 没有，供 #351 参考。

### 7.6 D7 Alpaca

2026-12-06 用户决定 Alpaca 内置，和 Twelve Data 一样随应用发布，代码在 `backend/app/exchanges/plugins/alpaca/`。
#351 的插件层合并之后可以再挪进包里。凭据从宿主凭据库取，不经过网关。

Alpaca 免费档（Basic，2026-12-06 核实）：

- 历史：全市场 SIP 数据，2016 年起，但不能查最近 15 分钟。
- 实时：只有 IEX（约 2.5% 的成交量），WebSocket 最多 30 个标的，一个连接。
- 额度：行情 API 200 次/分；交易 API 另算 200 次/分。

拆成五步：

- **D7a1 历史。** 宿主美股日历、Alpaca 品种目录、SIP 历史、两项 key 和连接检查（后端）。
- **D7a3 按交易时段合成。** Alpaca 插件自己用 30m 合成 1h、2h、4h，用日线合成 1w、1M，
  存成和 Twelve Data 一样带日历的原生序列（`native_bar_specs` 带 `alpaca.us-equity.sip.utc`）。
  - 为什么在插件里做：宿主的派生周期（`interval_resolution` 的 DERIVED）按 UTC 固定网格平铺，
    几十处调用方都按这个假设；在插件里合成，宿主只多一处补数据的分块（见下）。
  - 分桶：分钟级按 9:30 开盘的时段网格（1h 是 9:30、10:30……15:30），最后一根截到收盘，提前收盘也截。
    周线、月线按 UTC 周一和自然月分桶，标签和收盘时间同 D2i（收在下一个桶开始前 1 毫秒）。
  - 合成：开盘价取第一根，收盘价取最后一根，最高、最低取极值，成交量和成交笔数相加，均价按成交量加权。
    Alpaca 没有成交的分钟不发 K 线，所以少一根 30m 不算缺口。周线、月线的成交量含盘前盘后（同日线）。
  - 翻页：合成周期每页都要 10,000 根底层 K 线。响应带 `next_page_token` 说明这一页被截断
    （Alpaca 的文档说不到 limit 也可能截断），这一页含有从它最老的一行（盘前盘后的也算）起的全部 K 线。
    最老的桶如果开得比这一行早，可能缺开头几根，丢掉不发；下一页的终点在已发出的最老 K 线之前，
    会把这个桶整个读回来。截在盘前盘后的页不丢桶。
  - 截断的页里一根完整的 K 线都没有时（合成周期只落在一个桶里，或者原生周期只有盘前盘后的行），
    协议层发一行由 normalizer 拒绝的行：这一页算不可用，补数据报错，下次重试；不发空页，空页会被当成历史到头。
    要在这种页上接着翻，得跟 `next_page_token` 走，宿主的请求现在带不了供应商的翻页游标。
  - 底层 K 线有坏值时（任何一根的开高低收量），合成的那根照样发出，由 normalizer 拒绝，和坏的原生行一样算不可用的页。
  - 补数据分块：分钟级的 K 线原本一个交易时段一块（夜里有盘前盘后的行），冷启动 500 根 4h 要 250 多次请求。
    Alpaca 的日历现在对合成的 1h、2h、4h 回答 `spans_intraday_closures`，补数据按预期根数跨夜分块
    （`BackfillScheduler._closure_calendar`），500 根 4h 一次请求。它们每页都是 10,000 行，不会整页都是盘前盘后。
    原生的 1m–30m 仍然一个时段一块：它们的页可能很小（宿主的批大小或剩余额度）。
  - 已知限制（本地 Codex 第 2 轮，记下没改）：
    - Pine 回测的执行时间原来按开盘加周期宽度算，已改：交易时段日历上的股票、ETF 日内 K 线按冻结快照里的收盘时间执行
      （1h 的 15:30、4h 的 13:30 在 16:00 收，提前收盘日在 13:00 收）。原生 Pine 的执行时间、放大镜覆盖，
      宿主撮合的 K 线事件、收盘撮合、逐笔时钟和逐笔数据核对都用这个收盘时间。日线及以上、UTC 固定周期、
      外汇 24x5 日历（每天 23:59:59 结束，不是收盘）不变。
      Pine 运行时自己只认名义收盘（开盘加周期宽度），所以宿主把收盘时间做成 `host-bar-boundaries/1` 窗口交给它
      （窗口结束不含在内，是收盘加 1 毫秒）。只给真有 K 线被截短的序列（1h、2h、4h；1m–30m 不受影响），
      图表和请求的股票序列都给。于是 `time_close`、`timenow`、请求数据的对齐和执行时间一致：4h 的 13:30 那根
      `time_close` 是 16:00，请求的 24 小时品种（加密货币、外汇）看不到 16:00 以后的 K 线。宿主撮合（含逐笔）
      也按这个收盘执行，随事件送去的请求 K 线、原生回放揭示的请求 K 线都按同一组收盘时间。
      例外，下面几种一个窗口都不给，全按名义收盘；这时宿主撮合要是请求了数据，整段按名义收盘执行，和改之前一样：
      - 脚本或它的库调用 `time()`、`time_close()`、`timeframe.change()`。在有窗口的序列上（图表或请求表达式），
        运行时要每个用到的周期都有窗口，并拒绝交易时段参数（`E_BAR_BOUNDARIES_MISSING`、
        `E_BAR_BOUNDARIES_SESSION_UNSUPPORTED`）。只看源码文本，去掉注释，字符串里出现也算。
      - 用 `calc_bars_count`：图表有窗口时，请求图表自己那个序列的 `calc_bars_count` 不起作用。
      - 宿主撮合请求了被截短的股票序列（比如 4h 图表请求同一只股票的 1h）。运行时把宿主送来的请求 K 线存在
        不带窗口的周期下，读的时候却用带窗口的周期，读不到。
      - 脚本或它的库用合成代码（`ticker.renko()` 等）。合成序列没有窗口，会按名义收盘，和截短的源序列对不上。
      - 图表信号（Heikin-Ashi 等合成图表）：合成图表有自己的代码，窗口对不上。
      - 用户自己在宿主输入里给了 `barCalendars`。
      - 运行时不支持 `host-bar-boundaries/1`。
      同一个 Pine 代码下的两份数据收盘时间对不上或 K 线互相重叠时，只有这个代码不给窗口。
      有窗口的原生 Pine FOLLOW 每次整段重建，不再增量延长（结果不变）。Pine 指标的执行时间仍按周期宽度算。
    - 一整个桶都没有成交时没有这根 K 线，日历仍然期望它，算缺口，补数据会重试。Alpaca 原生的分钟级（D7a1）也是这样。
  - 什么时候算完成：沿用日历的 `available_at_ms`。分钟级在桶结束（截到收盘的）后满 16 分钟；
    周线、月线要过了桶的最后一天之后的纽约午夜再满 16 分钟，所以周线到周一纽约 0:16 才完成。
- **D7a2 设置页。** 设置 → 数据源能显示有多项 key 的内置来源（Alpaca 的 Key ID 和 Secret），文案进 30 个语言目录。
  保存 key 后刷新 Alpaca 品种目录：没 key 时打开过目录的话，目录失败后要等退避结束才重试。
  - 每项 key 一块：保存的 key、环境变量、保存 / 替换 / 删除。只有一项的来源（Twelve Data）还叫「API key」。
  - 整个来源一个「测试连接」，每项都有 key（保存的或环境变量）才能点。保存后如果每项都有了，自动测一次。
    同一个来源一次只做一件事（保存、删除或测试），测试结果只在测的那组 key 还在用时显示。
    已知的窄边：保存请求超时、改动在两次刷新之间才完成时，这时点的测试会按界面上的旧 key 记下，
    界面刷新后结果被隐藏（不会显示错的结果），再测一次即可。要彻底解决得让 `check` 返回它测的是哪个版本的 key。
  - 保存 key 后，宿主让这个交易所失败过的品种目录马上重试（`retry_failed_catalogs`）。
    只重试 `discovery_ready()` 为真的适配器：只填了一项 key 的 Alpaca、只能按关键词搜索的 Twelve Data 都不发请求。
    从没打开过或已经加载成功的目录不动，下次打开照常加载。
    保存时如果目录正在用旧 key 加载，等它失败后再试一次（遇到额度冷却就等冷却结束）。
- **D7b 实时。** 拆成 D7b1、D7b2。2026-12-06 用户定：IEX 的 K 线只更新图表最右边那根，不存、不算 final；
  连上或重连时用 REST（`feed=iex`）补上 SIP 还读不到的那几分钟；周期到 4h。
  - **D7b1：1m、5m、15m、30m 实时（IEX）。**
    - 连接：一个 WebSocket（`wss://stream.data.alpaca.markets/v2/iex`），所有图表共用（免费档只能有一个连接）。
      订阅 `bars` 和 `updatedBars`（迟到成交的更新），同一标的只订一次，最多 30 个标的，第 31 个直接拒绝。
      登录完成之后才发订阅。登录帧带 key，日志和快照里都没有 key。
      服务端确认订阅（`subscription` 消息）之后才算连上；订阅被拒（比如 409，套餐不含这个数据）算一次连接失败，不报连上。
      图表启动时被取消（比如等旧连接按新代理关掉的时候），对共用连接的引用当场退回，不会让连接在最后一个图表关掉后还开着。
      每次连接时读当前的 key，设置里换了 key，下次重连就用新的。
      代理设置变了以后再打开图表，同一个连接按新设置重连，不另开第二个连接（会被 406 拒绝）。
      比的是连接时记下的设置，设置页原地改了配置对象也能发现；正在拨号时改了，拨通后按新设置重拨（不算失败）。
      多线路模式（设置 → 网络连接）下每次连接向代理池要一条允许 Alpaca 的线路，没有就不连（不退回直连）；
      新标的要先在这条线路上占到实时订阅容量才订，占不到就拒绝这个标的，已有的不受影响。
      还没连上时也先看有没有允许 Alpaca 的线路放得下这么多标的，放不下就拒绝。
      系统代理模式用应用自己解析的代理（含应用 `.env` 里的，进程环境里没有），再退回库自己的系统代理检测。
    - 405（超出套餐的标的数）只把没确认的标的标成不健康。402 等错误断开重连，连续失败到阈值标成不健康。
    - 会话自己的 REST 请求（连上时补分钟、SIP 替换）和历史一样用应用解析的代理；多线路模式下每个请求自己选线路。
    - 不退回 HTTP 轮询：轮询 SIP 只能拿到 16 分钟前的 K 线，还占共用的 200 次/分。断线由连接自己重连。
    - 每个图表一个会话。盘前盘后的分钟丢掉，按 9:30 时段网格把分钟合成该周期的桶，从旧到新发，标 `feed=iex`、未收盘。
      图表已经过了的桶不再发。
    - 合成的桶如果开盘价变了，或者最高最低、成交量变小（迟到成交的更新可能这样），保留已发的开盘价，
      最高最低和成交量取已发的和新的较大范围：宿主只接受单调变化的未收盘更新，不然这个桶后面的更新都会被丢掉。SIP 会替换它。
    - 连上或重连后先用 REST 读 SIP 还读不到的那几分钟：从第一根读不到的桶到现在，重连时从已发的最新那个桶起。
      读完之前收到的分钟先存着；同一分钟流里的比 REST 的新，不覆盖。读失败（包括回复里没有 `bars`）隔 1、2、4、8 秒重试，
      5 次都失败或者总共等满 30 秒（排队等 REST 名额也算；有 K 线存着时从第一根存着算起，中途重连不重新计时）就放行存着的分钟，缺的那几分钟等 SIP 补。
      30 秒远小于图表 150 秒的新鲜度，REST 不通时 WebSocket 的 K 线也不会让图表变成「加载中」。
      到时只是不再等，请求自己读完（429 的冷却照样记进共用的 REST 预算），读到的行丢掉。
      收到「已连上」时当场停发，新连接的第一根 K 线不会在读 REST 之前发出去。
      重连时 REST 的行可以覆盖上一个连接留下的分钟（断线期间可能漏了它的迟到成交更新），不覆盖新连接收到的。
    - **SIP 替换（D7c 的主要内容，提前到这里）。** 从图表打开时历史读不到的第一个桶起，每个桶到 SIP 读得到时
      （桶结束后满 16 分钟），会话用历史请求（从旧到新）读它的 SIP K 线，作为供应商修正发出（`DataSource.PLUGIN`，`is_correction`）。
      IEX 在这个桶里有没有成交都读：IEX 没成交、别的交易所有成交的桶也要补上。
      宿主按 SIP 的值把这个桶收盘、存下（`data_manager_exchange_closed`），图表上那根 IEX K 线换成 SIP 的。
      - 为什么不等历史补数据：只看历史的图表打开后不再读尾部，IEX 的 K 线会一直留在打开的图表上。
      - 为什么用修正：宿主的有序过滤（`RecoveryLayer`）丢掉比已发出的更早的 K 线；修正不动连续性游标。
      - 回复里没有 `bars`（比如代理的状态页）算读失败，和历史的要求一样，不当成空的范围。
      - 页被截断时，页里最新那根及以前的桶算替换过，其余的下次再读。读失败从 30 秒起退避、最多 5 分钟。
        SIP 没有 K 线的桶（全市场都没成交）不再读。
      - SIP 的行被 normalizer 拒绝时，它之前的桶算替换过，它和之后的下次再读；同一个桶被拒 3 次就跳过它
        （留着 IEX 的 K 线），免得后面的桶永远替换不了。没有可用时间的行也一样，按它前面那根算。
      - 用历史请求的额度：一个 1m 图表每分钟一次。
      - 长时间断开后一次补很多根时，修正等队列有空位再放，不丢；修正最多占队列的一半，补的时候 IEX 的 K 线照样放得进去。
    - **宿主改动：连续性检查。** IEX 只在 IEX 有成交的分钟发 K 线，而且从不收盘。连续性层（`ContinuityLayer`）
      会把每次换桶当成缺口，给图表发 source_gap，再去补一段还读不到的数据。
      K 线事件带 `gap_evidence: False` 时不做缺口检查，去重和顺序照旧。这个标记和语言无关，任何抽样的来源（一家交易场所的成交）都能用。
    - **宿主改动：实时的身份准入。** 图表的批量 K 线流（`stream_kline_batch.py`）原来只收实时 K 线规格写死的那一个身份
      （Gate 反向合约），Alpaca 的股票身份会被拒（`series_identity_unsupported`）。现在和历史一样问插件
      （`supports_realtime_identity`，在 `exchanges/history_identity.py`）：规格写死身份的照旧只收那一个，
      其他非默认身份由插件判断。Alpaca 收目录里的股票身份、1m–4h（1h–4h 是 D7b2 加的）。
    - **宿主改动：完整的收盘 K 线**（`bar_aggregator/router.py`、`bar_state.py`）。SIP 修正到的时候这个桶可能还在合成
      （最新的桶，或者交易少、还没有下一根 IEX K 线）。宿主合并未收盘的快照时最高取较大、最低取较小，
      IEX 的最高最低如果来自后来取消的成交，就会被当成 final 存下。K 线事件带 `authoritative_close: True`
      （而且已收盘）时，所有字段按它替换，和已确认的原生快照一样。这个标记和语言无关，Alpaca 只给 SIP 修正加。
    - **前端改动：分钟节奏的新鲜度**（`useKlineStreamRuntime.ts`）。图表 30 秒没收到 K 线就从「实时」变成「加载中」，
      再每秒轮询本地缓存。IEX 一分钟才发一次，正常也会这样来回跳。插件声明 `ws.kline.minute_cadence` 时这个时限是 150 秒。
    - **宿主改动：会话市场的上一根 K 线**（`stream_version.py`）。实时 K 线事件的 `previous_open_ms` 原来只给连续交易的加密货币算。
      股票没有，图表的共用缓存就证明不了历史接上了，每个实时事件都可能再要一次整个窗口的历史校验，共用每分钟 12 次的预算。
      现在按序列的交易日历算，跨夜、周末、节假日和提前收盘都对；不在日历网格上的 K 线不给。
      收盘的 K 线（SIP 修正）给日历上的上一根，证明跟着它往前走。还在合成的 K 线给的是「这时候应该已经收盘的最后一根」：
      延迟的来源（日历有 `available_at_ms`）上一根要等 16 分钟后的 SIP 修正才 final，所以给两分钟前已经读得到的最新一根
      （`DELAYED_CLOSE_GRACE_MS`）。SIP 修正停了而 IEX 还在来时，过了这两分钟图表就会要历史校验。Twelve Data 等其他会话市场也按各自的日历算。
    - **前端改动：共用缓存的分钟节奏**（`sharedMarketCache.ts`、`useMarketDataRuntime.ts`）。共用缓存的新鲜度原来固定 15 秒，
      同一个序列的第二个图表在两根 IEX K 线之间打开会显示「加载中」。现在图表按交易所目录告诉共用缓存这个交易所的节奏
      （`setStreamFreshness`），声明 `ws.kline.minute_cadence` 的按 150 秒，其他交易所不变。
      加入的图表在 4 秒的兜底计时、轮询和恢复里也看共用流（原来只在确认订阅时看），不会过几秒又跳回「加载中」。
      交易所报中断（上游 offline）时共用缓存不再算新鲜，订阅留着；恢复（online）后要等之后送到的 K 线才算实时
      （状态消息不带服务端时间，按送到的先后判断）。
      SIP 修正到的时候最新那根是更晚的 IEX K 线，共用缓存也把这根修正当作应有的最后一根收盘 K 线（不算新鲜）。
      接不上证明时（前一分钟没有 SIP K 线）马上要历史校验，不用等下一根 IEX K 线。
    - 已知限制：
      - 分钟 K 线在这一分钟结束后才发，图表最右边那根最多晚一分钟。
      - 会话停了（图表关了）时还没被替换的桶留在内存缓存里，下次读历史时按不可信的行补数据换掉（查询的 finality 检查）。
      - 同一标的开几个周期的图表，每个会话各读各的 SIP。
      - 交易少的股票或者两分半钟没有 IEX 成交时，图表显示「加载中」，轮询本地缓存，直到下一根 K 线来。
      - 提醒仍然按 IEX 的 K 线判断（没改）。
      - IEX 没成交、SIP 有成交的股票，每分钟到的 SIP 修正让图表一直显示「实时」，最新那根其实是 16 分钟前的。
        数据是对的（final 的 SIP）。要让图表分清，得把修正标记从聚合器一路带到浏览器；现成的 `continuity_replayed`
        会让收盘提醒在 Alpaca 上永远不触发，不能借用。
      - 有 K 线存着时又重连，新的 REST 读只剩到期前的时间，读不完的分钟等 SIP 补。
      - 不再等的 REST 读如果还在排队等名额，之后照样发出去，多用一次共用的 REST 额度。共用的 `catalog_http.py`
        分不出排队中和已发出，取消会让已发出的请求记不下 429 的冷却，这里选了多用一次额度。
      - 连接已经开着时新订阅的标的，发出订阅帧就算订上，不等服务端的确认。超出套餐（405）照样只标没确认的标的；
        服务端一直不回的情况没有超时。
      - 模拟交易按 IEX 的 K 线撮合，和图表上看到的一致；市价单按最新的 IEX 价格成交（IEX 的成交也在 SIP 里）。
        撮合走过一分钟就不再回头，只在别的交易场所成交到的限价单不成交。
        只用收盘的 K 线撮合试过（第 3 轮），但那样市价单没有当前价可用，挂单要晚大约 17 分钟成交，改回来了。
        IEX 没成交的分钟，撮合要等 SIP 补上才继续。
      - SIP 修正进了队列就算送到。宿主的投递日志暂时收不下（`BarDeliveryUnavailable`）时，这个修正不会重读，
        要等下次读历史时按不可信的行补数据换掉。一个事件投递出错不会停掉会话唯一的投递任务，后面的照常送。
        （Twelve Data 的会话一出错投递任务就停，原来就这样，这次没改。）
      - 全市场都没成交的分钟（交易少的股票）没有 SIP K 线，后面那根修正接不上已证明的历史，要靠历史校验接上。
      - 共用缓存的节奏由这个交易所的图表告诉它。还没开过这个交易所的图表时（比如只在观察列表里悬停预热），仍按 15 秒判断。
      - 只有批量 K 线流带身份。这个分支上还能关掉它（`VITE_KLINE_BATCH_STREAM_ENABLED=0`），退回的 `/stream/klines_multi`
        不带身份，Alpaca 的图表就没有实时 K 线。main 已经删掉这个开关和旧接口（#757、#758），批量流是唯一的实时 K 线路径，
        同步 main 后这条限制就没了。
  - **D7b2：1h、2h、4h 实时（IEX）。** 和 D7b1 同一个连接、同一个会话：会话按 9:30 时段网格把 IEX 分钟合成
    1h、2h、4h 的桶（和历史一样，最后一根在收盘截断：1h 的 15:30–16:00、4h 的 13:30–16:00，提前收盘那天在 13:00 截断），
    SIP 读得到后同样换成 SIP 的。
    - **宿主改动：实时聚合器按交易时段分桶**（`bar_aggregator/time_bucket.py` 的 `SessionBucketCalculator`、`aggregator.py`）。
      宿主的实时聚合器原来所有周期都按 UTC 网格分桶，9:30 开盘的 1h K 线会被切到 9:00 和 10:00 的桶里，2h、4h 的网格还随夏令时变。
      现在一个序列的历史日历是交易时段日历（`SessionCalendar`）时，它的日内周期按这个日历分桶：时段里从开盘起每满一个周期一根，
      最后一根到收盘为止（`last_expected_open`、`bucket_end_ms`，和历史一样）。时段外的时间落进「空档桶」：UTC 网格的桶，
      截到空档里，和时段里的桶不重叠。日历答不上来（超出它的日程）时退回 UTC 网格。
      - 哪些流水线：非默认身份、日内（短于 1 天）、不带相位或时区的周期，历史日历是 `SessionCalendar`。默认的加密货币序列、
        连续交易的日历（`AlwaysOpenCalendar`，含成交 K 线的日历）、日线及以上都不变。日历由 DataManager 按序列向历史策略要
        （`calendar_resolver`），同一个市场的所有标的用同一个日历，所以流水线（周期 + 身份）共用它。
      - 现在只有 Alpaca 的实时 K 线走这里（Twelve Data 的实时只有行情价，K 线只有历史）。1m–30m 的桶在时段里和原来一样。
    - SIP 替换：1h、2h、4h 在历史里用 30m 合成，会话也一样：读这些桶的 30m SIP K 线，按桶合起来（`combine_rows`）再发修正。
      页被截断或碰到没有可用时间的行时，最新那个可能不完整的桶不发，下次再读。
      页在第一个桶里就被截断（Alpaca 可能不到上限就截断）时，按 `next_page_token` 接着读，最多再读 4 页，
      还没有完整的桶就等下次再读（历史那边这种页是读失败、重试）。没有可用时间的行被拒满 3 次后跳过（和 1m–30m 一样）：
      它两边的行所在的桶可能缺这一根，不发（但算处理过，游标照常往后走），等读历史时换掉；其他桶照常发。
      每一行各自计数（按它前面那一行认，最多记 64 行），不同的坏行不会互相清零。判断要不要接着读下一页时不看坏行。
      回复里这个标的的 K 线不是数组（哪怕是空对象）算读失败，不当成空页。
    - 已知限制：
      - 空档桶只是保底。Alpaca 会话只发常规时段的分钟（盘前盘后的 IEX K 线丢掉），图表上不会出现空档桶。
      - 日历来自 DataManager 的历史策略（按交易所和市场给，不分标的）。没设历史策略的 DataManager（测试、工具脚本）仍按 UTC 网格。
      - 日历答不上来时这个时间退回 UTC 网格，只记一次警告，9:30 开盘的桶又会分错，和 D7b2 之前一样。
      - 按 token 接着读的进度不跨重试保留。Alpaca 如果每页只给很少几行，一次读 5 页还凑不出完整的桶，
        就按退避（最长和其他重读一样）重读同样的几页。
- **D7c 修正。** IEX 来源的 K 线在 SIP 读得到后替换为 final，已经并进 D7b1（见上）。
  验收（修正后的序列和 REST 历史一致）：修正读的是和历史补数据同一个请求、同一个解析。

**D7a1 的决定。**

- **宿主美股日历（`UsEquityCalendar`）。** 分钟级按 XNYS 常规时段（纽约 9:30–16:00，含提前收盘），
  节假日来自 `exchange_calendars` XNYS。日线、周线、月线按 XNYS 交易日，标在交易日期的 00:00 UTC（同 D2e、D2i）。
  XNYS 时段数据从 Twelve Data 的日历挪到宿主模块，两边共用；Twelve Data 自己的日历 ID 不变。
- **Alpaca 的日历 `alpaca.us-equity.sip.utc`。** 用上面的宿主日历，加上「什么时候读得到」（`available_at_ms`，见下文「K 线什么时候算完成」）。
  宿主所有的右边界都经过 `latest_closed_expected_open_ms`，日历有这个方法就按它算：
  图表取最近 N 根、缺口规划、补数据和请求用的是同一条边界，读不到的那一段既不请求也不当缺口反复补。
- **身份。**
  - `provider_id=alpaca`，`venue` 是挂牌交易所（资产的 `exchange` 转成 MIC：NYSE→xnys、NASDAQ→xnas、ARCA 和 NYSEARCA→arcx、AMEX→xase、BATS→bats）。
  - OTC 资产不进目录：SIP 不含 OTC 成交，OTC 行情要另开权限。
  - `asset_class=stock`：Alpaca 的资产列表不区分 ETF，ETF 也记为股票。
  - `series_variant=ohlcv`、`price_adjustment=raw`、`session_variant=regular`、`volume_semantics=shares`。
  - 存下来的序列是 SIP 全市场数据。
  - 请求必须带目录里的股票身份。不带身份的请求会落到交易所默认的（加密货币）序列，协议层直接拒绝。
- **周期。** D7a1 提供 Alpaca 原生的 1m、5m、15m、30m 和 1d。
  - 分钟级：Alpaca 的分钟 K 线按整点时钟切分，盘前盘后的行在协议层丢掉（只剩盘前盘后的一页算空页，不算坏页）。
    5、15、30 分钟的边界正好对上 9:30 和 16:00。收盘集合竞价的成交落在 16:00 那一分钟，不在常规时段的 K 线里。
  - 日线：Alpaca 的日线标在纽约午夜，换成交易日期的 00:00 UTC，收盘时间取当天常规时段的收盘。
    盘前盘后的成交计入日线成交量，不影响开盘价和收盘价，所以日线成交量和当天分钟成交量之和对不上。
  - 1h、2h、4h、周线、月线由 D7a3 在插件里合成（见上）。Alpaca 的小时 K 线从整点开始，9:00 那根含盘前成交，不能直接用；
    宿主的周期解析（`interval_resolution`）也不拿带交易日历的 K 线当合成基础。
- **K 线什么时候算完成。** 免费档查不到最近 15 分钟的 SIP 数据，所以分钟级 K 线结束满 16 分钟才算完成。
  日线收盘后还会计入盘后成交量（到纽约 20:00），所以过了次日纽约午夜再满 16 分钟才算完成。
- **历史请求。**
  - 单标的 `GET /v2/stocks/{symbol}/bars`，参数 `feed=sip`、`adjustment=raw`、`sort=desc`、`limit=10000`，倒序翻页（和 Twelve Data 一样）。
  - 请求只到最后一根已完成的 K 线；范围里还没有已完成的 K 线就不发请求。最近这一段在 D7b1 由 IEX 实时补上。
  - 历史从 2016-01-01 起（`available_from_ms`）。
- **额度。** 行情 API 共用一个 200 次/分的桶，交易 API（品种目录）另一个。
  容量、并发和 429 退避是常量，不读 `BACKFILL_RATE_LIMIT_SAFETY_FACTOR` 等设置：补数据和连接检查传进来的配置对象不同，
  宿主的共用桶按先到的调用方定容量，读设置会让两边不一致。
- **品种目录。** 交易 API `GET /v2/assets?status=active&asset_class=us_equity`，一次返回全部（约一万多个）。
  打开时才加载；后台的目录巡检在两项 key 都有之前跳过 Alpaca。
  模拟账户的 key（以 `PK` 开头）用 `paper-api.alpaca.markets`，其他用 `api.alpaca.markets`。
- **Key。** 数据源 `alpaca`，两项：
  - `keyId`，环境变量 `INGESTION_ALPACA_API_KEY_ID`。
  - `secretKey`，环境变量 `INGESTION_ALPACA_API_SECRET_KEY`。
  - 请求头 `APCA-API-KEY-ID` 和 `APCA-API-SECRET-KEY`。
  - 连接检查读一次 SPY 最新 K 线（IEX），401/403 表示 key 被拒（`fetch_catalog_json` 汇总失败时保留最后一个端点的 HTTP 状态）。Alpaca 的响应不说是哪一档，设置页显示 Basic 的额度（200 次/分、30 个标的）。
- **宿主还没跟上的地方（另做，不在 D7a1）。** 下面三处对所有非加密货币身份都一样（Twelve Data、导入的 A 股也受影响），D7a1 只做到不出错：
  - **数据工作台下载**按交易所默认身份建请求。
    核对后更正：原来写的「Twelve Data 的下载会存进默认（加密货币）序列」不对。下载规划只接受现货、合约和期权类市场，
    Twelve Data、Alpaca 的股票、ETF、外汇、指数、商品市场在规划时就被拒（`invalid_selection`），不会下载，也不会存进加密货币序列。
    能通过规划的只有 Gate 反向合约 5m（要合约张数身份），下载时在来源那里失败。工作台下载带上市场身份由另一个分支在 main 上做。
  - **补数据按日历段拆请求。** 日线每个周末断一段，一段发一个请求：冷启动 500 根日线约 110 个请求（Alpaca 一个请求就能拿完）。
    要在调度器里把只隔着休市的段合并、按应有 K 线数切块。
    已修（日线及更粗）：调度器按 `history_calendar_id` 的日历把中间没有应有开盘的段合并，块按应有 K 线数切
    （不超过块大小和来源的单页上限），冷启动 500 根 Alpaca 日线是一个请求。只合并声明了 `closed_dates_have_no_rows` 的日历
    （美股 XNYS 日历即 Alpaca、交易所日期日历）：休市日期上来源不会给出日线。补数据引擎也按日历的应有开盘分页
    （`GapInfo.calendar`），页的起止都是应有开盘。
    Twelve Data 不合并：它的日线按工作日的来源日期排，所有交易场所共用。节假日也算应有开盘（来源不给行），
    周日交易的场所在它标为休市的日期上有行。合并后一个两年的块留下约 19 个节假日空洞，重试时每个空洞一个请求，
    超过 Twelve Data 的额度；额度延后不算重试次数，补数据一直完不成。要合并得先有按场所的日历。
    分钟级仍一个交易时段一块：跨夜的窗口里来源会给出时段外的行（Alpaca 盘前盘后、Twelve Data 外汇的周日 UTC），
    这些行被丢掉或通不过 K 线边界校验，会让翻页提前结束、整页作废。要合并分钟级，取数路径得先能按来源未过滤的游标翻页、
    在校验前按时段过滤，并在额度延后时保留翻页进度。常开日历（含稀疏秒线、成交合成 K 线）照旧一段一块。
  - **查询的历史边界**（`QueryEngine._plan_history_range`）跳过非默认身份，`available_from_ms` 用不上：往左翻到 2016 年之前会一直显示「待补」。
    Alpaca 这边对 2016 年之前的范围不发请求。
    已修：跳过的原因是学到的历史边界按不带身份的键读，而补数据按带身份的键写，规划股票序列会用上同一交易所同一代码默认序列学到的边界。
    现在查询、补数据和策略解析用同一个键（`HistorySeriesKey.for_kline`：默认身份的键不变，其他身份算进 `params_hash`），查询对所有身份都做规划，
    Alpaca 往左翻到 2016 年之前显示「已到头」。
- **和 CCXT 的 `alpaca` 重名。** CCXT 自带一个 `alpaca` 交易所（Alpaca 的加密货币行情）。内置插件先注册，按注册表规则优先，
  CCXT 的这个交易所就不再出现（CCXT 交易所从 105 个变成 104 个）。之前用它存的加密货币 K 线留在本地，但不会再更新。

## 8. 凭据

- 把 `readonly_accounts/credentials.py` 的 Keychain 存储泛化成**宿主凭据库**，按 provider 和字段分记录；
  Windows 用凭据管理器（DPAPI）。和 1.1 的 Windows 只读账户（PL-5）共用一份实现。
- 设置页新增「数据源」：填 key、测试连接、显示权限和额度（实时还是延迟、WS 标的上限、剩余 credit）。
  环境变量仍可覆盖，界面显示当前值来自哪里。
- 注入方式按契约声明：请求头、查询参数（只在供应商要求时，例如 Twelve Data WS 握手）、WS 登录帧。
  沙箱插件只拿到凭据句柄，网关注入后再发出；日志和诊断脱敏（沿用 Twelve Data 的做法）。
- 不提供共享 key，不转发数据。免费档一般禁止再分发，`SymbolInfo.redistribution` 保留供应商声明。

## 9. 免费数据来源（2026-11-26 核实，额度会变）

| 品种 | 来源 | key | 实时 | 历史 | 接入方式 |
| --- | --- | --- | --- | --- | --- |
| 金、银、铂、钯、铜、原油、天然气、美股/港股/韩股（合约价格） | Binance TradFi 永续 | 否 | WS | REST + 月度归档 | 现有 Binance 插件，D0 |
| 同上（链上） | Hyperliquid HIP-3 | 否 | 是 | 是 | 现有 CCXT，D0b |
| 美股/ETF（交易所行情） | [Alpaca Basic](https://docs.alpaca.markets/docs/about-market-data-api)：IEX 实时、200 次/分、WS 30 个标的 | 免费注册 | 分钟 K 线（IEX） | 2016 年起 SIP，不能查最近 15 分钟 | 内置，D7 |
| 美股/外汇/商品 | Twelve Data Basic：8 次/分，800 credit/天，WS 最多 8 个标的 | 免费 | 仅价格 tick | 是 | 已接入 |
| 美股/港股（有券商账户） | [长桥 OpenAPI](https://open.longbridge.com/zh-CN/docs/quote/pull/history-candlestick)：账户默认 LV1，有 K 线推送 | 账户 | 是 | 有月度标的配额 | 可信包或社区 |
| 国内期货（au、ag、sc 等） | [天勤 TqSdk](https://doc.shinnytech.com/tqsdk/latest/usage/index.html)，快期账户 | 免费账户 | 是 | 免费版有限（具体额度未核实） | 可信包，D8 |
| 黄金/原油 CFD | [OANDA v20](https://developer.oanda.com/rest-live-v20/development-guide) 模拟账户（品种和地区限制未核实）；[Dukascopy](https://www.dukascopy.com/swiss/en/marketwatch/historical/) 免费历史 tick（XAU 1999 年起，Brent 2010 年起） | 模拟账户 / 否 | OANDA 有 | 是 | 社区 |
| 只适合补充 | [Finnhub](https://finnhub.io/pricing) 免费只有 WS 成交（K 线已收费）；[Massive（原 Polygon）](https://massive.com/pricing) 免费只有 5 次/分、仅日终 | 是 | 部分 | 少 | 社区 |
| CME 交易所级期货 | [Databento](https://databento.com/docs/knowledge-base/new-users/usage-based-pricing-and-data-credits)：送 $125 历史额度，实时订阅约 $179/月 | 付费 | — | — | 用户自带付费 key |

## 10. 需要确认的问题

2026-11-26 用户确认：Q1–Q7 全部按下列提议执行。

- **Q1 TradFi 合约的身份。** 提议：保持现有加密身份（交易所 binance、24×7、合约张数成交量），新增
  `underlying_class` 只用于分组和关联，不进序列身份。理由：数据语义确实是加密交易所的永续合约，不需要迁移存储。
- **Q2 TradFi 合约在品种选择器里的位置。** 提议：默认可见，单独分组（商品 / 美股 / 港股 / 韩股 / 其他），
  图表和策略结果标注"合约价格"。
- **Q3 CCXT 连接器发版方式。** 提议：1.2 先只拆边界，仍随应用打包，版本显示在诊断里；
  确实需要时再开独立更新渠道。
- **Q4 凭据库。** 提议：和 PL-5（Windows 只读账户）共用一份宿主凭据库，Windows 用凭据管理器。
- **Q5 第一个新的真实交易所来源。** 提议：Alpaca（不需要券商账户，是最好的免费美股来源），
  其次天勤（国内期货），长桥、OANDA、Dukascopy 留给社区或按需求再做。
- **Q6 沙箱 provider 的 WebSocket。** 提议：v2 先只开放宿主代理的 HTTPS（轮询）和凭据注入，
  宿主托管的 WSS 作为下一步。
- **Q7 版本归属。** 提议：D0–D5 进 1.1（用户看得到的价值，不重组插件层）；D6 起随 1.2 的插件层合并一起做。

## 11. 分阶段

| 阶段 | 版本 | 内容 | 验收 |
| --- | --- | --- | --- |
| D0 | 1.1 | Binance 原生目录和 CCXT 目录（`binance`、`binanceusdm`）都按 `underlyingType` 分类 `TRADIFI_PERPETUAL`；`underlying_class` 分组和品种搜索里的"合约价格"标注；合约规则沿用 `binance_contract_rules` | XAUUSDT、CLUSDT、AAPLUSDT：图表、Pine/Python 策略、FOLLOW、回放、练习账户、月度归档都跑通 |
| D0c | 1.1 | "合约价格"标注跟到图表标题、策略报告、回放和练习账户（按品种查 `underlying_class`）。资金费率不用改：历史资金费按实际结算时间记账，结算周期从结算记录推断（1/2/4/8 小时），XAU 是 4 小时；界面不提供带非零费率的固定资金费回测，回放"固定资金费"沙盒的周期由用户自己填（默认 8 小时） | 上面三个合约在这四处都看得到标注；XAUUSDT 的资金费记录按 4 小时结算 |
| D0b | 1.1 | 其他 CCXT 交易所的 TradFi 合约按 `venue_underlyings.py` 分类，并逐家核对交易时段；Hyperliquid HIP-3 加载 | 至少一个非 Binance 交易所的黄金、原油合约可用，非 24×7 的品种不报缺口 |
| D1 | 1.1 | SeriesRef 贯穿策略测试、研究来源、回放、数据准备、练习账户；hash 规则按 §3 | 用 Twelve Data AAPL 1m（环境变量 key）跑通图表 → 策略测试 → 回放 → 练习账户；现有运行和回放的 hash 不变 |
| D2 | 1.1 | 完整性改用日历；持续策略去掉加密限定，改看日历和能力 | 美股休市、节假日、半日市不报不完整；Binance 和 OKX 现有结果不变 |
| D2e | 1.1 | 导入数据声明交易日历：内置 A 股日线日历（`cn.a-share.exchange-date.utc`，来自 `exchange_calendars` XSHG，按交易日期的 00:00 UTC 标日线）；CSV 导入按日历判断缺口，清单和 data_epoch 记录日历；日历数据集暂不派生周期 | A 股日线休市不算缺口、停牌仍是缺口，策略回测跨休市完成；没有日历的数据集 data_epoch 不变 |
| D2f | 1.1 | 导入日历上的数据集缺少的交易日按该股票停牌处理（日历的 `missing_sessions_are_suspensions`）；快照报告列出运行范围内的停牌，结果总览显示 | 跨停牌的策略回测跑完，停牌日没有成交；没有导入日历的数据集行为不变 |
| D2g | 1.1 | K 线回测不再受 365 天限制，只受 `BACKTEST_MAX_BAR_ROWS`（20 万根）限制；逐笔、盘口回测，以及固定资金费率或历史合约数据的回测，仍按 `BACKTEST_MAX_HORIZON_DAYS` | A 股日线回测能一次跑完整段上市历史；逐笔回测超过 365 天仍被拒绝 |
| D2h | 1.1 | A 股交易规则 `market_rules=CN_A_SHARE_V1`（现金现货账户上的 K 线回测）：100 股一手，科创板每笔不少于 200 股、北交所每笔不少于 100 股、按 1 股递增，持仓不足时一次卖完（板块按品种代码判断，记在运行配置的 `market_board`，执行时和数据集的品种核对），部分成交向下取整；当天买入的股票下一个交易日起才能卖出（T+1），需要当天买入股份的卖单留到下一个交易日；佣金每笔委托最低 5 元，分几次成交时合并计算（佣金率为 0 时不收）；买单预留资金和累计手续费上限按之后两周内最低的印花税率估算，成交按当天税率；印花税按成交日当时的税率（2008-09-19 起只向卖方收，2023-08-28 起 0.05%）；不收过户费。A 股日历上币种为空或 CNY、品种代码是 A 股股票（沪深主板、创业板、科创板、北交所）的数据集用 `CN_A_SHARE_STANDARD_V1` 预设，基金、债券和指数照旧用普通现货预设，用规则的运行必须给出股票代码（初始资金 100 万元，每次 50% 权益，佣金 2.5 bps）；A 股日历上的数据集结果都以人民币计，用这些规则的数据集须满足同样的条件，回测从 1991-10-10 起（此前沪深印花税不同，研究页对非 Pine 策略的默认范围从这天开始）。只用于内置、Python 和外部策略，Pine 策略（图表、研究页和原生 Pine）不按这些规则成交；练习账户模型和逐笔回测也不支持。用和不用这些规则的两次回测不能直接比较 | A 股日线回测的成交全是整手，费用和印花税按成交日计算，T+1 卖单顺延；其他数据集的预设和结果不变 |
| D2i | 1.1 | 导入日历上的日线派生周线和月线（`1w`、`1M` 及其倍数）：按 UTC 周一和自然月分桶，一个桶只包含数据中有的交易日，整周休市没有 K 线；日历对周、月回答含交易日的桶（`ExchangeDateCalendar` 的 `expected_opens` 等），整周停牌记为停牌；数据的最后一个桶要覆盖到它的最后一个交易日才收盘，这一判断只用导入时记入清单并计入 `data_epoch` 的 `calendar_tail`（数据之后的第一个交易日或已知日历的终点）；运行只取交易日落在范围里的周、月，原生 Pine 和 `request.*` 数据按其交易日严格核对整根 K 线；停牌按交易日报告。`2d` 等固定多日周期仍不派生 | 茅台的周线、月线与日线合成结果一致，春节整周休市不算缺口；周线、月线的策略回测和原生 Pine 跑完 |
| D2j | 1.1 | 批量导入长表 Parquet：多个文件（例如按年分区的全市场日线）上传成一个暂存批次，扫描出品种列里的品种，每个选中的品种导入成一个数据集；已有同一品种、周期、日历和单位的数据集时导入成它的新修订 | 用户的通达信 Parquet（37 个文件、5,919 只股票）一次扫描不到 1 秒；选中的股票按 A 股日历各成一个数据集，单只失败（例如 1991–1993 年深市周六交易日）只记在结果里，不影响其他股票 |
| D3 | 1.1 | §5 的名字判断全部改成能力（D3a 逐笔成交归档；D3b 回放训练；D3c 策略；D3d 高级行情） | 对 Binance/OKX 行为不变；无该能力的来源明确提示不支持 |
| D4 | 1.1 | 宿主凭据库 + 设置页「数据源」；Twelve Data key 迁到界面 | 不设环境变量即可使用 Twelve Data；macOS 和 Windows 都能用 |
| D5 | 1.1 | 模拟账户：现金股票、期货每手保证金、休市不成交和开盘跳空（D5a 休市和跳空；D5b 账户模型来自品种；D5c 现金股票；D5d 期货每手保证金） | 美股和期货品种在练习账户里能开平仓，财务结果有测试 |
| D6 | 1.2 | 契约 v2 + 宿主侧适配；本地 provider（与 #169 合并）；网关凭据注入；CCXT 连接器拆边界并做版本检查（拆成 D6a–D6e，见 §7.5） | mock provider v2 产出非加密身份序列，进入策略和回放；v1 manifest 仍可用 |
| D7 | 1.2 | Alpaca provider（内置）：SIP 历史；IEX 实时分钟 K 线，满 15 分钟后用 SIP 历史修正为 final（拆成 D7a1、D7a2、D7a3、D7b1、D7b2、D7c，D7c 并进 D7b1，见 §7.6） | 美股盘中实时 K 线；修正后序列与 REST 历史一致 |
| D8 | 1.2 之后 | 天勤 provider；单月合约与连续合约（换月规则） | 国内期货 au/sc 主连可用于策略和回放 |

## 12. 风险

- **身份传错会串源。** 例如股票序列被读成默认身份，或反过来。D1 必须测"同一个 symbol、不同 identity"互不干扰，
  以及旧的引用照常解析。
- **日历错误会造成假缺口或漏数据。** 节假日、半日市和夏令时由日历库负责（XNYS 用 `exchange_calendars`），
  provider 不能自己写死时段。
- **免费额度很小。** Alpaca 200 次/分、Twelve Data 8 次/分。回补规划（ADR-DATA-001）必须按来源额度排程，
  界面要显示"额度用完、何时恢复"，不能显示成网络故障。
- **TradFi 合约容易被误当成真实行情。** 标注必须跟到策略报告和回放里。
- **范围膨胀。** D0–D5 不碰插件层结构；契约 v2 和 CCXT 拆边界只在 1.2 和插件层合并一起做。
