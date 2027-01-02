# 受限插件的本机发布者授权

[公共扩展平台 P3](https://github.com/helenananaa/CandleScope/issues/1039) 实现 [ADR-PLUGIN-003 §6.2](adr/ADR-PLUGIN-003-public-extension-platform.md) 的本地签名包渠道。本文说明准入规则和验收方式。正式默认策略仍由[宿主固定策略](plugin-signing_zh.md)决定。独立发布者授权仅在用户主动创建并选择的隔离预览配置中提供。默认启用需另行完成策略评审和安装版验收。

## 安装人快速开始

安装人需要包含本功能的桌面应用。[P7 TypeScript 序列入口](PLUGIN_SCANNERS_zh.md)还需由宿主提供核验过的 Windows x64 Node。Python 样例无需安装 Node。Windows 下在可执行文件所在目录运行以下命令，或给单独的快捷方式加上同一参数。

```powershell
.\CandleScope.exe --publisher-preview
```

要验证 [P8 练习账户和逐笔演练](PLUGIN_PRACTICE_zh.md)，在具备条件的 Windows x64 解包版上还需传 `--practice-extensions`。仅打开发布者预览无法启用账户卡。建议为这项验证单独指定新的预览目录。

首次启动会在系统应用数据目录中创建 `CandleScope Publisher Preview`，其中 `desktop`、`data` 和 `platform` 分别存放窗口配置、应用数据和插件。再次带参数启动会回到同一预览配置。遇到缺少预览标记或目录不完整的现有目录时启动失败，避免接管原有数据。退出后不带参数、也不设置预览环境变量，即回到原配置。预览中的安装、授权及密钥不自动迁移。

[#1063 组合安装与只读授权](PLUGIN_COMPOSITION_zh.md)说明多包核验、保存版本和记住特定读取的操作。发布者收据、只读决定和运行中的会话标识各自独立。

1. 到「设置 → 插件与扩展 → 安装插件」，选择签名包。核对发布者、插件 ID、读取范围、域名和密钥目标。「技术详情」可查看精确的声明及制品摘要。
2. 使用独立可信渠道提供的完整指纹，包含 `hybrid1:` 和 64 位小写十六进制字符。若无法核实，取消安装。勾选本版本的授权并确认。
3. 在「我的插件」查看授予对象和截止时间。实时指标的使用见[接入说明](PLUGIN_LIVE_STUDIES_zh.md)。升级时导入新版，回退选择「查看旧版本」。停用后可重新启用。希望同时终止授权时选择「撤销授权」并确认。
4. 过期、缺失收据或撤销后，从「启用」重新审核。系统凭据库不可用时，先恢复其可用性。普通版本不提供本机授权入口。不能用开发开关绕过审批。

## 独立作者快速开始

> 开发中的受限数据源或指标可先在 [P11 离线调试工具](PLUGIN_DEVELOPMENT_LAB_zh.md)里重放固定用例，再使用本页的正式构建和审核流程。

在仓库根目录使用已安装后端依赖的 Python。下面用 PowerShell 演示一个独立的收盘价计算包。请使用自己的发布者和插件 ID。示例路径须尚未存在，作者目录可以成为独立仓库。

```powershell
$tool = 'backend/scripts/unified_plugin.py'
$project = Join-Path $HOME 'my-live-average'
$key = Join-Path $HOME 'my-publisher.plugin-signing.key'
$pub = Join-Path $HOME 'my-publisher.pub'
$package = Join-Path $HOME 'my-live-average-0.1.0.cspkg'

python $tool scaffold $project --plugin-id example.live-average --name 'Live average'
python $tool keygen --key $key --public $pub
python $tool build $project $package --include-python-sdk --publisher example.research --key $key
python $tool inspect $package
```

- `scaffold` 默认生成 `close-average`，也可传入 `--template social-data`。后者只用于模拟，切勿向示例域名发送真实密钥。替换实现时同步更新清单、版本、授权范围、展示信息和许可声明。详见 [SDK 契约](../packages/candlescope-plugin-sdk/docs/live-studies.md)。
- 多资产示例选 `--template activity-scan` 或 `--template activity-scan-ts`。后者自动带上 TypeScript 适配器，构建时省略 `--include-python-sdk`。用 `python $tool scan-support` 可预检本机运行环境。
- 练习扩展选 `--template practice-balance` 或 `--template practice-ticket`。二者只包含清单和 JSON 数据，构建时省略 `--include-python-sdk`，详见 [SDK 契约](../packages/candlescope-plugin-sdk/docs/practice.md)。
- `keygen` 只需执行一次。用同一发布者密钥签发后续版本。请按[签名说明](plugin-signing_zh.md)保护未加密私钥。构建会携带作者目录中的全部文件，密钥、缓存、虚拟环境及本地配置均应留在目录外。构建器会拒绝直接放在源码内的签名密钥路径。
- 发布 `.cspkg`，经独立可信渠道提供发布者 ID、插件 ID 和生成时的 `result.keyId`。发布者轮换密钥时，经独立渠道重新发出新指纹。已经泄露的密钥不应再次使用。
- 收到制品的开发者可以执行以下检查。将变量设为**独立取得**的值，不要从刚下载的制品里提取后回填。

```powershell
$fingerprint = Read-Host 'Publisher fingerprint'
python $tool verify-local $package --publisher example.research --plugin-id example.live-average --fingerprint $fingerprint
```

`fingerprintMatched` 表示所给身份与制品一致。此命令不会写入授权、启动进程或修改宿主策略。普通 `verify` 继续要求宿主固定信任。要隔离多个作者的测试，可用 `python $tool preview-init <全新目录>` 创建另一份预览配置，仅在启动此次应用的子进程中将 `CANDLESCOPE_PLUGIN_PREVIEW_ROOT` 设为该绝对路径。不要把此变量设为系统级环境变量。

## 从作者到安装人

1. 作者用既有签名工具生成发布者密钥对。私钥留在作者的受限目录。作者把签名包交给安装人，另经独立可信渠道提供发布者 ID、插件 ID 和**完整**的 `hybrid1:` 指纹。例如可在双方已有的可信联系渠道核实这三项。与压缩包同源的说明文件及下载页面都不能独立证明发布者身份。
2. 安装人打开隔离配置中的插件中心，导入 `.cspkg`。宿主先按现有格式验证全包内容、Ed25519 和 ML-DSA-65 两个签名。此时只允许暂存和审核。包内的公钥、名称或作者自述均不能建立信任。界面列出发布者、插件、版本、入口、权限作用域和贡献。首次授权必须输入独立获得的完整指纹，没有预填或一键采用包内指纹的选项。
3. 每次安装或更换版本都需用户确认具体归档摘要与权限。审核结果绑定当前注册表修订、签名身份、授权范围及变更类型。确认时在所有者锁内重新验包、检查信任上限、比对指纹与审核结果。审核期间发生的轮换、过期和并发修改均不得利用旧的同意。
4. 成功后沿用统一生命周期的注册表、事务日志、依赖计划、受限执行器和宿主网关。安装并不授予全局信任。权限只用于一个发布者的一把密钥与一个插件 ID。另一个插件即使由同一密钥签名也必须单独审核。

## 准入与拒绝

需要供另一个包使用某个实时字段时，参阅 [P6 跨插件服务](PLUGIN_SERVICES_MARKET_zh.md)。本机包不能满足其他包的强制依赖。可选服务需要双方独立安装并由用户额外确认。安装收据不会自动批准共享，接收包也不会取得提供方的密钥。

| 检查 | 规则 |
| --- | --- |
| 来源 | 本机授权适用于独立发布者的受限包。官方保留名称、已固定的发布者、插件 ID、市场和宿主密钥、已撤销的密钥或制品以及低于宿主版本下限的包均不能借此进入。保留已有官方包和市场包各自的审批途径 |
| 权限 | 不接受完全信任、进程内代码或未获宿主支持的能力。受限进程仍需平台提供隔离。网络、密钥、行情输入有各自的声明与调用检查。不能借本机渠道替换其他渠道的安装、接管依赖或复用其存储 |
| 桌面确认 | 复用本地管理保护。写入需要回环来源、当次桌面会话、CSRF 和用户操作标记。仅后台读取能力不能授权。候选包本身没有批准方法 |
| 持久化 | 注册表只保存本次批准的标识与公开元数据。独立的系统凭据库存放与该决定对应的收据。普通文件不能添加可用的授权。缺少收据、收据不符或系统存储不可用时停止授权，不能退回明文文件 |
| 离线 | 一次独立核验有效期为 30 天，区间为左闭右开。普通升级不顺延。到期后拒绝新调用，由宿主停止实例。重新核验后才能继续。没有可用的撤销服务时，离线主机无法获知外部最新撤销，不能宣称实时撤销。已知泄露时应立即在本机撤销 |

## 更新、轮换与恢复

- 同一发布者、密钥与授权范围内的代码更新，仍须批准本次制品。权限范围包含具体目标、密钥声明和入口能力。扩大范围或改变能力声明须核对新范围、再次输入独立指纹。旧客户端的普通启用请求不能代替本机授权。
- 更换密钥时，要求发布者 ID 不变，显示轮换提示并独立核验新指纹。旧的同意不能用于新密钥。更换发布者须先移除旧安装，再按首次安装流程核验。
- 版本回退使用插件中心的历史记录，重新检查签名、当前策略和本次权限。撤销或到期后不能自动启用历史版本。回退与升级都分配新实例。
- 停用停止运行并保留安装记录。撤销同时取消本机授权并停止该安装，保留包、历史和原始数据。重装、轮换、权限变化或失效后的重新授权使用新的私有目录和凭据命名空间。撤销不替用户删除第三方服务上的密钥。需要彻底废弃服务密钥时，还应到服务提供方撤销。
- 运行中按实例和授权状态检查新请求，撤销后不能靠旧句柄或后台任务继续取数。现有管理记录仍可用于检查、停用和移除。宿主安全模式优先。

## 生效与故障处理

| 环节 | 检查 |
| --- | --- |
| 候选包 | 普通安装、开发预览、市场和独立发布者各有原有的准入边界。本机预览使用 `/manage/unified/stage` 和 `/review`，需要核验时不返回候选包的自报指纹。仅有暂存文件不会启动任何入口 |
| 版本批准 | `/change` 的 `approve-local` 需要本次审核决定与版本确认。授权范围固定清单中除版本和展示名称外的声明，包括入口、依赖、权限、命令和完整的贡献配置。仅代码升级可沿用未到期的核验，修改清单声明可能要求重新核验 |
| 运行 | 执行计划与物化过程重新验包。运行实例检查授权身份、代次与到期时间。运行中的单调时钟限制剩余时长。后台所有者约每 2 秒复查系统收据。其他包不得通过依赖声明自动采用独立预览中的插件 |
| 撤销与清理 | `revoke-local` 在同一注册表提交中停用并撤销。凭据库暂时锁定时，拒绝使用旧收据，待清理记录只允许拒绝授权。后续访问或重启时重试，删除前比对原决定 |
| 恢复 | 注册表原子替换决定事务结果。异常退出后只保留生效一侧的收据。启动失败时保留可供复核的历史版本，不静默恢复旧权限。系统凭据库中的授权收据与数据源密钥分开管理 |

## 验证边界

在干净的隔离配置中，用未加入宿主策略的新发布者完成打包、审批、受限进程调用、更新、权限变更、轮换、历史回退、重启、过期、撤销与恢复。验证错误指纹、篡改、保留 ID、跨渠道接管、缺少收据、过期会话和旧修订均被拒绝。分别列出源码、浏览器、受限进程和安装版证据。正式版默认配置不读取预览收据或预览包。

信任边界覆盖不可信插件包、网络响应和陈旧审核。已取得操作系统用户权限、控制可信桌面会话或拥有完全信任执行权限的代码不在此隔离保证之内。宿主依赖本机时钟和系统凭据库。没有受信的外部时间服务时，无法在主机和系统快照均被回退之后证明实际离线时长。

## Windows 验收记录

2026-12-31 检查 `33864acbad3d73008266d12a7529b1715dc40a04`，Windows 11 x64、Python 3.12.16、Node 24.22.3、Electron 43.3.0。桌面构建使用该提交的文件和项目锁定的 Electron，独立构建采集的摘要见下表。使用本机生成的测试发布者和示例数据，全程未接入真实供应商。

| 证据 | 输入和实际结果 |
| --- | --- |
| [授权契约与本机集成](../backend/tests/test_local_publishers.py) | 31 项通过，包括指纹、身份冲突、撤销、版本下限、作用域变更、凭据库不可用、过期、回拨和中断恢复。其他配置中相同的归档和注册表无法代替系统收据 |
| 第三方数据源 | Windows AppContainer 中运行签名 Python 样例，使用模拟传输及测试凭据。更换目标域名后，原实例请求失效，原密钥和私有目录不能被新授权使用。未重新填写密钥时新域名没有收到请求。到达离线期限后停止服务并清空缓存 |
| [桌面配置隔离](../frontend/desktop/publisher-preview.test.mjs)与[界面](../frontend/src/features/extensions/__tests__/localPublisher.test.tsx) | 首次创建和重开、已有目录保护、常规配置不变、独立指纹输入、收盘价上限与网络目标对照均通过 |
| [桌面应用验收](../frontend/scripts/desktop-publisher-smoke.mjs) | 从新目录启动解包版，使用随应用提供的 Python、Windows 系统凭据库和实际插件中心。13 步通过。新预览配置自动分配独立的本地界面端口，重启后沿用原端口。普通配置拒绝独立发布者，预览拒绝篡改包和错误指纹 |
| 版本与授权 | 同一发布者的均线插件从 0.1.0 升至 0.1.1 后截止时间不变，再回退。0.2.0 将读取窗口从 256 根扩大到 2,048 根，要求重新核验。1.0.0 更换密钥，原授权不沿用 |
| 重启与清理 | 重启能复用未到期的收据。撤销并再次重启后没有执行。重新核验后使用新的私有目录。完成卸载后逐项检查，6 个测试收据均已从系统凭据库移除 |

复测时在 `frontend` 目录使用本次构建的程序、可运行作者工具的 Python 和已安装的 `playwright-core` 模块目录。输出必须是尚不存在的独立目录。测试创建临时签名材料和新配置，保留验收报告即可，不要发布整个工作目录。

```powershell
node scripts/desktop-publisher-smoke.mjs --executable $application --python $python --playwright-module $playwright --out $newOutputDirectory
```

| 本次解包版文件 | SHA-256 |
| --- | --- |
| `CandleScope.exe` | `c3b1838bd54ca62bfbdec1f4ac951ca8bbc150a35c28f13a90007117a6459ab2` |
| `resources/app.asar` | `b94099c5484e60fd1e7776cfef931c8502f67a0ef6cf4a9685ab198ec1540cf3` |
| `resources/backend/app/official-plugin-trust.json` | `c41f2b9c920baf7b0f5c477eaa3308ccb29a94c534f6cb511d963a5de28bf64d` |
| 验收样例 `independent.close-average` 0.1.0 | `82dc29bfba7e87d7f1e1ae55b6ee59b87b705cb0acad76ce42b95b7f3c5d184b` |
| 验收样例 `independent.close-average` 0.1.1 | `80aad693c6b9cd954e9ea9786a4dc1ebbf2697778d92618a5590950f436d4843` |
| 验收样例 `independent.close-average` 0.2.0 | `f2916304a09c3d5f1e97093d9e4f434f055e9afc19fdfeb1a0f2f94a6d8ac49f` |
| 验收样例 `independent.close-average` 1.0.0 | `f7cf43dfa3c077e349da0d51a17e4f6cf6f4df8b67b783ebc769d16b0e6095fb` |

每次验收生成临时发布者，摘要仅标识对应的测试文件。本机解包版没有 Windows 代码签名。插件自身的双签名检查保持启用。现有 [Windows 工作流](../.github/workflows/windows-desktop.yml)已接入 PR 和手动运行的安装版检查。本机未执行系统安装器，也未执行远端工作流或 macOS 验收。官方默认准入仍保持不变。
