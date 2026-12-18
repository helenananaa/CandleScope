# CandleScope Rust/WASM SDK

> **冻结（ADR-PLUGIN-002）。** 这个 crate 只说 `candlescope.plugin/2`，统一宿主（`candlescope.unified-entry/1`）
> 上起不来，新插件不要用它。保留它只因为 aho-corasick 参考包依赖它：旧适配器
> `examples/plugins/aho-corasick-adapter` 的供应链锁按字节锁定了 `Cargo.lock`、`Cargo.toml` 和 `src/lib.rs`，
> 统一包 `examples/unified-plugins/aho-corasick` 用它的 JSON 编解码并 `include!` 旧适配器源码，
> `windows-unified-plugin.yml` 每次都编译它。不要改这三个文件。

这是 CandleScope `wasm-component` 首版 SDK。它只依赖 Rust 标准库，目标固定为
`wasm32-wasip2`，通过 stdin/stdout 上的 `candlescope.plugin/2` + `jsonl/1` 与 Host 通信。

- Rust：`1.97.1`
- Component/WASI：`wasm32-wasip2`、`wasi:cli/run`
- 单条消息：最多 1 MiB
- JSON：拒绝重复键、越界深度、超大容器和非安全整数 generation
- stdout：仅协议帧；日志必须写 stderr
- 不声明网络、目录、环境变量或子进程能力

SDK 不启动包管理器、不下载依赖，也不把 WASI 权限升级为本地应用权限。
