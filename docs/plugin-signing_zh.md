# 插件双签名与迁移

本文介绍默认信任策略。独立作者可在[隔离的发布者预览](PLUGIN_LOCAL_PUBLISHERS_zh.md)中验证受限签名包，使用独立指纹和有时限的本机授权。预览不向默认策略写入公钥。

CandleScope 要求 Ed25519 和 ML-DSA-65 同时通过验证。桌面更新、插件市场和官方插件发布者使用三组独立密钥。市场开关默认关闭，[市场地址列表](../backend/app/official-marketplace-roots.json)为空。宿主携带市场公钥不会发起订阅、刷新或下载。

[P6 发布流程](PLUGIN_SERVICES_MARKET_zh.md)提供发布者提案、市场追加签名、离线导入、激活和撤销示例。市场公钥需要在构建时批准。用户可在未被部署配置锁定的宿主上临时启用已预置的市场。导入新的签名索引不能增加信任根，也不会替用户批准跨包读取。

## 安装和升级

- 正式包使用 `candlescope.unified-bundle/2`。发布者签名覆盖清单和每个文件。导入、启用、启动、恢复、回滚及创建执行目录均核对签名和当前主机策略。市场包还要匹配受信任索引、已审批的发布者和当前有效的制品摘要。
- 旧版单签名和无签名包不会自动获得信任。管理页提示需要更新，保留原始包、历史和私有数据。取得发布者提供的新版后再审核和批准。旧扩展的主题和布局也需要签名新版。已退役的 Pyne 不可恢复或转换。
- 官方内置 Pine 和 Python 指标按原有内置包收据更新。用户主动停用、移除或另行固定的版本仍按原选择处理。旧的用户固定包未通过验证时保持停用。
- 签名只确认发布者身份和内容。安装人仍须批准具体摘要、信任级别和能力。完全信任代码拥有宿主进程的权限。沙箱、启动接管、市场健康观察和授权边界不变。
- 只在本机开发时设置 `CANDLESCOPE_PLUGIN_DEVELOPMENT=1` 并重新启动。例外仅包括用户重新批准的无签名、受限、无权限、无命令、无贡献、无依赖的 `data` 和 `sandbox-view` 包。不能冒用内置或已固定的 ID，不能覆盖正式安装，不能加载签名损坏的包。移除开关再启动即停止运行这些预览。请使用独立的测试配置目录。

## 插件作者

使用已安装 [后端依赖](../backend/requirements.txt) 的 Python。下面的示例在仓库根目录运行，输出放在自行选择的私有目录。私钥文件采用未加密的 PKCS#8 数据，只应存放在受限目录或密钥管理系统中。不要把私钥放入插件、提交到 Git、作为命令行参数值传入或写入日志。

```sh
tool=backend/scripts/unified_plugin.py
out="$(mktemp -d)"
python "$tool" keygen --key "$out/publisher.plugin-signing.key" --public "$out/publisher.pub"
python "$tool" build examples/unified-plugins/paper "$out/paper.cspkg" \
  --publisher example.publisher --key "$out/publisher.plugin-signing.key"
python "$tool" inspect "$out/paper.cspkg"
```

`inspect` 检查归档和自带签名，不认可归档自身声明的信任。向宿主维护者提供公钥、发布者 ID、允许的插件 ID 和必要权限，由维护者从独立渠道核对指纹，再随宿主发布。下面在隔离目录演示加入发布者及验证，应用不会读取该测试策略。

```sh
python "$tool" policy backend/app/official-plugin-trust.json "$out/host.json" \
  --add-publisher "$out/publisher.pub" --publisher example.publisher \
  --plugin-id candlescope.paper
python "$tool" --trust-policy "$out/host.json" verify "$out/paper.cspkg"
python "$tool" --trust-policy "$out/host.json" stage \
  --root "$out/store" "$out/paper.cspkg"
```

`build` 省略密钥时会生成只能检查的候选包。已有源码构建产物可用下列方式重新打包签名。先确认源代码、依赖和构建结果来自本人信任的来源。输出必须使用新文件名。

```sh
python "$tool" sign "$out/candidate.cspkg" "$out/signed.cspkg" \
  --publisher example.publisher --key "$out/publisher.plugin-signing.key"
```

## 信任策略与轮换

[宿主策略](../backend/app/official-plugin-trust.json) 独立于应用用户目录。审查后随宿主发布新策略，启动时生效。策略文件仅含公钥和限制。CLI 的 `policy` 每次改动创建新文件并递增修订号。应用没有远端修改本机策略的接口。

1. 为同一发布者生成全新的密钥对。以 `--add-publisher` 增加新公钥并保留旧公钥，重复 `--plugin-id` 指定范围。仅审核过的完全信任插件允许使用 `--full-trust`。市场权限和发布者权限相互独立，两个角色均不能复用另一角色的任一密钥。
2. 先分发同时包含新旧公钥的宿主，再用新密钥签发插件。内置包的两项发布者 Secret 必须与新公钥匹配。待旧版本退出后使用 `--revoke-key hybrid1:…` 撤销旧密钥。怀疑密钥泄露时直接吊销，重新发布受影响包。
3. `--revoke-package sha256:…` 阻止特定归档。要阻止同一内容在重新压缩或重签后运行，使用 `--revoke-content <已签名包>`。`--minimum <插件ID> <版本>` 设置最低 SemVer，可提高，不能用该命令降低。撤销在手动回滚时同样生效。
4. 市场签名密钥可使用 `--add-market <公钥文件>` 预置。地址文件版本为 2，仍须另行明确配置 HTTPS 地址、市场 ID 和启用状态。旧单签名缓存不作为新信任链起点。更换根密钥且无法验证历史索引时要分配新的市场 ID，独立建立索引和审批。不能删除本地记录来绕过序号校验，不能自动移交旧发布者的授权或私有数据。

## 线格式

两种签名分别调用 cryptography 的 Ed25519 和 [ML-DSA-65](https://cryptography.io/en/stable/hazmat/primitives/asymmetric/mldsa/) 接口。ML-DSA 的算法定义见 [NIST FIPS 204](https://csrc.nist.gov/pubs/fips/204/final)。下面的组合编码和域标签由 CandleScope 定义。

算法字段固定为 `ed25519+ml-dsa-65/v1`。公钥由 32 字节的 Ed25519 公钥和 1,952 字节的 ML-DSA-65 公钥顺序拼接，签名同序拼接 64 和 3,309 字节。两者均采用不带填充、规范化的 base64url。密钥 ID 为 `hybrid1:` 加组合公钥原始字节的 SHA-256 小写十六进制。禁止单签名回退、缺失字段、未知算法及多余签名字段。

两个算法分别对以下相同字节串签名。`\0` 代表单个零字节，JSON 使用 SDK 的 `canonical_dumps` 后编码为 UTF-8。

```text
CandleScope.plugins\0ed25519+ml-dsa-65/v1\0<purpose>\0<keyId>\0<canonical JSON>
```

| purpose | 签名方 | 规范化输入 |
| --- | --- | --- |
| bundle | 插件发布者 | 含 schema、publisherId、files 的对象。files 逐一固定除 bundle.json 以外各成员的文件名、字节数和 SHA-256 |
| artifact | 插件发布者 | pluginId、version、publisherId 和不含签名的 artifact 对象 |
| release | 插件发布者 | 去掉 signature 和 transparency 的发布记录，保留已签名的制品 |
| index | 市场 | 去掉顶层 signature 的完整索引，含发布者、发布记录、撤销清单及前序摘要 |

`bundle.json` 顶层包含 `schema`、`files`、`signature`。其中 `signature` 包含 `publisherId`、`algorithm`、`publicKey`、`keyId`、`value`。市场的分离签名包含 `algorithm`、`keyId`、`value`。先签包，再固定归档摘要和签制品，然后签发布记录并计算透明日志，最后签索引。市场数据格式 v1 与 v2 均强制新签名。

```sh
python "$tool" sign-statement release "$out/release.json" "$out/release.sig" --key "$out/publisher.plugin-signing.key"
python "$tool" verify-statement release "$out/release.json" "$out/release.sig" --public "$out/publisher.pub"
```

## 桌面构建

普通构建生成仅该构建可用的临时密钥，只向生成的应用写入限定两个内置 ID 的公钥。正式标签构建会在独立步骤核验预览制品、用官方发布者双签名重新封装，再验证最终安装目录。缺少任一私钥、与宿主公钥不匹配、残留预览密钥或内容不一致均会使正式打包失败。

| Actions Secret | 用途 |
| --- | --- |
| `CANDLESCOPE_PLUGIN_MARKET_ED25519_KEY` 和 `CANDLESCOPE_PLUGIN_MARKET_MLDSA65_KEY` | 保留给未来市场索引。桌面构建不读取 |
| `CANDLESCOPE_PLUGIN_PUBLISHER_ED25519_KEY` 和 `CANDLESCOPE_PLUGIN_PUBLISHER_MLDSA65_KEY` | 在推送正式或预发布版本标签时签发内置运行时 |

每个 Secret 是对应私钥的 PKCS#8 DER 标准 Base64 文本，不能与桌面更新签名密钥互换。插件签名不替代 Windows 或 macOS 的应用签名。
