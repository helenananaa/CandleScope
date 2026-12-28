# Mock FX Provider 统一包

下方命令只生成供检查的候选包。安装前请按[双签名指南](../../../docs/plugin-signing_zh.md)完成签名和宿主公钥登记。

Platform v2 的 `candlescope.mock-fx-provider` 示例作为 `hostApiVersion` 2 统一包
（ADR-PLUGIN-001 P3）。`provider.py` 用 SDK 的 `serve_unified_platform_plugin` 运行 v2 的
`MockFxProviderPlugin`；贡献配置与 v2 清单相同：两个场所的外汇品种，24x5 日历，只有历史。
不请求任何能力。

sidecar 只看得到包内文件，所以打包前把 SDK 放到入口旁边：

```sh
cp -R examples/unified-plugins/mock-fx-provider /tmp/mock-fx
cp -R packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk /tmp/mock-fx/
find /tmp/mock-fx -name __pycache__ -prune -exec rm -rf {} +
python backend/scripts/unified_plugin.py build /tmp/mock-fx /tmp/mock-fx-provider.cspkg
```

`backend/tests/test_unified_providers.py` 用同样的方式打包并在真实 sidecar 里运行它。
