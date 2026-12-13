# Pi/XBorder P1–P5、P7 与 P8 实施记录

2026-12-13 · [首版设计与验收条件](../design/pi_xborder_agent.md) · [分阶段开发记录](../llm/proj4llm.md)

**TEK P8 `fb82ea10` 已接入 XBorder 1.7.2 的基金估值查询和报告，基金触发器尚未接入。** 本机 DSH 已安装 1.7.2。TEK 未生产部署，生产未启用估值，XBorder 未部署到 Linux `/opt`。飞书、邮件和 Telegram 均未真实投递。P5 已做受控回放，尚未观察到油价自然命中。

## 1. 交付清单

P1–P5 交付时核对的 TEK 远端 `master` 为 `97495a31`。P7 沿用原有的五个 Pi 工具，由[助手服务](../../src/interactive/assistant/service.py)按权限注册，参数契约见 [src/valuation/](../../src/valuation/) 下的同名 JSON。

| 阶段与提交 | 工具与行为 | 主要实现（相对 TEK 的 `src/`） |
|---|---|---|
| P1 `9e60ffac` | `valuation_get` 按需查股票、查状态、取消手动任务。合格快照按收包时间复用 24 小时，启动、日报和过期均不主动估值 | `interactive/assistant/valuation_tools.py`，`valuation/` 下的 identity、jobs、runner、contracts、snapshots |
| P2 `8ea80294` | `valuation_trigger_preview`、`valuation_trigger_confirm` 分开预览与确认。逐线冻结报价币原值，独立记账，同次采样可合并完整 brief 或 daily，比较时不重估 | `interactive/assistant/valuation_trigger_tools.py`、`valuation/triggers.py`、`triggers/valuation_bindings.py`、`notification/valuation_context.py` |
| P3 `c433d661` | `valuation_report` 从快照生成图文草稿、查找归档、预览重发。手动发送须原用户在原飞书会话另行确认，逐件记回执 | `interactive/assistant/valuation_report_tools.py`，`valuation/` 下的 reports、report_view、charts、renderer、artifacts，`notification/valuation_delivery.py` |
| P4b `bc71f3aa` | `valuation_assumption` 的 `prepare_profile` 只查能力并保存配方，`evaluate` 才发起试算。默认任务与配方任务隔离，核验失败不回退默认模型 | `valuation/profiles.py`、`valuation/profile_audit.py`、`valuation/runner.py`、`valuation/contracts.py` |
| P5 `97495a31` | 复用 P2 工具创建 `oil_price` 条件，仅支持 00883。首次有效命中才按事件提交一次刷新估值。外部油价只作触发条件，固定公司实现油价须另选配方 | `data/oil_prices.py`、`triggers/runtime.py`、`triggers/store.py`、`valuation/oil_events.py` |
| P7 `30e55a67` | 接收 [xborder.reference/1](../design/xborder_reference_v1.schema.json)，支持 BRK.B 参考估值查询、原版报告、逐档价格线与命中摘要 | `valuation/` 下的 contracts、reference、snapshots、reports、triggers，`notification/valuation_context.py` |
| P8 `fb82ea10` | `valuation_get` 支持 ETF、REIT 查询和缓存复读，`valuation_report` 按完整快照预览并附原版 Markdown。基金挂线返回 `unsupported` | `valuation/` 下的 funds、contracts、identity、snapshots、reports、triggers |

### P4a · XBorder 独立版本

- `dsh-plugins/packages/xborder` 的提交 `f6767c6` 对应标签 `v1.6.0`。P4a 验收时本机 DSH `desktop` profile 使用 `dsh-xborder` 1.6.0。
- 发布包 `dist/dsh-xborder-1.6.0.tgz` 的 SHA-256 实测为 `7731ec56b34f0bcbcd2bf0df724bff85ebb8bd5b67f99c33c34bdfbcac9fedab`。
- 无配方沿用 [xborder.export/1](../design/xborder_export_v1.schema.json)。带配方先查 `export-capabilities`，再用 `export --profile` 接收 [xborder.profile/1](../design/xborder_profile_v1.schema.json)，输出含 `profile_audit` 的 [xborder.export/2](../design/xborder_export_v2.schema.json)。TEK 核对配方摘要、能力版本 1、`oil_gas` 模型指纹 `f4b0c06a44113ed7` 和逐期生效值。

### P7 · XBorder 1.7.1 与 TEK 兼容范围

- XBorder `8d93324` 对应标签 `v1.7.1`。发布包 `dist/dsh-xborder-1.7.1.tgz` 的 SHA-256 为 `63c2bf1d9a1c0a4dd511f6b287c6555edd765516f11723631571c68591db4289`。P7 验收时本机 DSH `desktop` profile 使用 `dsh-xborder` 1.7.1。
- P7 时普通股票导出接受 1.5.1、1.6.0、1.7.1。独立参考契约仅接入 1.7.1 的 BRK.B。油价配方仍按 P4 的 1.6.0 能力与模型指纹核验。
- `valuation_get` 返回 `value_kind=reference`、质量说明及每档的 `price/rate/basis`。`valuation_report` 展示限制和拒算条件，仅附校验过摘要的原版 [report.md](../../tests/valuation/reference/report.md)，不生成普通股票图表、HTML 或 PDF。

### P8 · XBorder 1.7.2 与基金导出契约

- XBorder `be2fe58` 对应标签 `v1.7.2`。本机 DSH 已安装 `dsh-xborder` 1.7.2，安装包 SHA-256 为 `2276a19d6a118f4d1ecee9008b30b410128b04ca1e50046b2b5a3790d5185328`。TEK 运行时另行指定 Python 解释器和引擎目录。
- TEK 从两种导出契约读取基金估值，查询结果写入 `data.items[].fund`。普通股票继续使用 `export/1`，BRK.B 的 `reference/1` 接受 1.7.1 和 1.7.2，油价配方版本约束不变。

## 2. 验收证据

以下为 2026-12-13 交付记录中的各次测试结果。测试范围有重叠，各行独立列示。

| 范围 | 结果 |
|---|---|
| TEK P8 [tests/valuation](../../tests/valuation/) | 312 passed |
| TEK P7 [tests/valuation](../../tests/valuation/) | 264 passed |
| TEK P1–P5 [tests/valuation](../../tests/valuation/) | 230 passed |
| TEK P1–P5 联合回归（Node 24） | 1159 passed, 1 skipped |
| XBorder 1.6.0 Python | 2230 passed |
| XBorder 1.6.0 Node | 135 passed |

真实引擎与同源缓存用例 [test_official_00883](../../tests/interactive/test_assistant_valuation.py) 需显式提供环境。下述 P4b 实测单独记录。Pi 桥使用实际 Node 运行时，模型回复和会话为测试输入。

### 00883 · 真实引擎与同源资料

P4a/P4b 使用 1.6.0 和港股 `0883.HK` 的真实资料，报价日为 2026-12-11。默认、固定公司实现油价 50 USD/bbl、移除覆盖后重算三次的 18 条来源摘要一致。下表为 7% 档的快照对照，单位为 HKD/股。

| 情景 | 默认 | 固定 50 | 移除覆盖后 |
|---|---:|---:|---:|
| 悲观 | 20.5597 | 13.7937 | 20.5597 |
| 基准 | 30.7071 | 18.7588 | 30.7071 |
| 乐观 | 37.2875 | 19.8187 | 37.2875 |

三个情景各 7 期，共 21 条实现油价均为 50 USD/bbl。引擎按披露锚 66.47 换算系数 `50 / 66.47`，残余储量期继承末年影响。独立复核三次计算的 5%、7%、9% 共 27 个价格，最大相对误差小于 `5e-16`。

### P8 · 12 只基金的查询、报告与拒绝边界

下表中的 12 只基金均通过估值查询、缓存复读和报告预览，附件 `report.md` 与同一快照的 XBorder 原件逐字节一致。P8 还验证了 601318 和 BRK.B 的查询结果。见[封存导出](../../tests/valuation/funds/)和[基金回放测试](../../tests/valuation/test_funds.py)。

| 导出契约 | 数量 | 标的 |
|---|---:|---|
| [xborder.export/3](../design/xborder_export_v3.schema.json) | 8 | REIT 为 508091、C38U.SI。ETF 为 159655.SZ、520550.SS、520650.SS、588510.SS、G3B.SI、VOO |
| [xborder.export/1](../design/xborder_export_v1.schema.json) 的 ETF 分支 | 4 | 境内 ETF 为 510300.SS、510500.SS、512810.SS、515180.SS |

508091 REIT 的 B 级参考估值按原始折现率列示，单位为 CNY/份。悲观档（9%）为 **2.308552**，基准档（7%）为 **2.663208**，乐观档（5%）为 **3.119601**。

- **拒估。** 黄金 ETF 518660 仅有净值参考，返回 `unsupported`（`not_valued`），不生成估值快照，不计入上述 12 只。指数历史不足、无法核验或上游无估值时明确拒绝，不补价。
- **拒绝挂线。** ETF、REIT 查询和报告均标明 `trigger_supported=false`，不显示可挂线选项。即使套用股票规则，预览也返回 `unsupported`（`fund_trigger_unsupported`），生成 0 个提案，不签发挂线确认令牌。

### P7 · BRK.B 参考估值与 601318 标准估值

BRK.B（规范代码 `BRK-B`）的[参考快照](../../tests/valuation/reference/envelope.json)采用 R15 集团股东回报法，覆盖评级为 B（reference B）。模型使用固定的 B 股等价股本，回购可减少或停止，母公司取得子公司上划资金的持续性尚未验证。结果仅供参考，非完整内在价值。

| 情景 | 原始折现率 `rate` | 参考值（USD/股） |
|---|---:|---:|
| 悲观 `low` | 9% | 252.114038 |
| 基准 `base` | 7% | 286.419737 |
| 乐观 `high` | 5% | 326.231372 |

三档各自绑定原始折现率，只有基准档为 7%。表中价格保留六位小数，挂线冻结快照原值。作为对照，`601318.SS` 的[标准股票快照](../../tests/valuation/fixtures/bundle.json)按要求年回报率 `hurdle=0.07` 读取基准价，显示为 **154.5182 CNY/股**。

[P7 离线测试](../../tests/valuation/test_reference.py)按悲观 9%、基准 7% 分两行预览并确认 `stock_price`，用等于悲观档价格的受控报价核对两条线的命中摘要。请求两档同为 7% 时先澄清，不发令牌。坚持同率则返回 `unsupported`。报告发送使用模拟回执。

### P1–P3 · 早期查询、价格线和报告

- P1–P3 使用当时安装的 1.5.1。真实 `601318.SS` 快照报价日为 2026-12-11，7% 档悲观、基准分别为 81.61820130527218、154.5181729824904 CNY/股。以快照价 54.98 回放，两条线分别命中，合并为一份 brief，新增估值次数为零。
- P3 用同一原包核对十个面板、五张图、移动端首屏及 8 页中文 PDF。有效同行与可加总保险分部缺失，报告标明缺口。飞书 HTTP 回执由测试模拟。
- 裸代码 `BRKB` 需澄清。1.5.1 当时因股本证据不足对 `BRK-B` 返回 `unvalued`，挂线预览返回 `threshold_unusable`。这条记录保留早期拒估路径，P7 的 B 级参考结果见上表。

### P5 · 行情实读与受控回放

12 月 13 日实读 Yahoo Finance 的 Brent `BZ=F` 和 WTI `CL=F`，分别为 83.04、77.20 USD/bbl。两笔时间戳均落在 12 月 11 日 UTC，系统判为陈旧，记作 `unknown`。[样本与原响应摘要](../../tests/valuation/oil/yahoo.json)保留了来源和时间。

[油价回放](../../tests/valuation/test_oil.py)在受控时钟下使用 2020-03-04 至 03-05 的 Brent 收盘价 51.13 → 49.99 USD/bbl，估值结果取自独立的 2026 年 P4 固定包。该回放仅验证事件处理，不能据此推断 2020 年估值或生产自然命中。

- 确认前和未命中时均为零次估值。首次满足 ≤50 后，默认模型和固定配方两个独立案例各提交一个任务。重复样本和重启均未新增任务。
- 超时、配方不符和进程中断保留失败或未知回执。完整 brief 回放保留 26 行监控池和顶部结果，池内报价留空，仅核对布局与回执处理。

## 3. 未完成项与风险

- **部署和投递**仍需在目标 Linux 环境验证独立引擎、中文字体、Chromium、完整报告质量检查与各渠道回执。手动报告仅发原飞书会话，受管规则使用全部已启用渠道。离线完成状态无法证明送达。
- **油价源**使用 Yahoo 自行换月的近月连续期货，不能当作现货或指定交割月。上线前需核实使用与分发许可、持续可用性、延迟、时段和换月行为。缺失、陈旧、未来或换月不明的样本不能触发。P5 仍待观察自然命中。
- **BRK-B** 仍需核实同股类实时行情。设计 §9.2 要求悲观、基准两档均按 7% 取价，P7 的 9% 与 7% 双线回放不能满足该条件。不得插值补档。
- **监控池**有 26 个标的，不能据此认定全部可触发。估值触发范围仍限股票静态价格线和 00883 油价条件。P8 的 ETF、REIT 验收仅覆盖查询、报告及拒绝挂线等边界。

## 4. 启用与回滚方式（本次未执行）

1. 在目标主机独立安装并核对 XBorder 版本、包摘要及依赖，保留上一版本。TEK 需携带上述 Schema 和 `src/valuation/*.json`。先检查导出、能力清单及本地渲染依赖。
2. [助手配置](../../src/interactive/assistant/settings.py)中 `interactive.feishu.assistant.valuation.enabled` 默认 `false`。启用需同时开启助手，在 `valuation` 下设置 `python` 为解释器文件绝对路径、`engine` 为包含 `xborder/` 与 `requirements.txt` 的目录绝对路径，再开启估值。工具需研究权限或全权限，规则操作还需受管触发器权限。
3. 回滚前先暂停已确认的估值规则，核对在途任务、命中与投递回执，再关闭估值入口。保留冻结快照、配方、归档和回执，避免重复计算或重发。关闭助手入口不能替代暂停已有规则。
4. TEK 与 XBorder 分别回退并复核兼容性。回退至 1.6.0 或 1.5.1 时保持参考估值相关操作停用。1.5.1 仅适用无配方 v1，还须停用配方相关操作。恢复前重新核验版本、权限、有效期和受众，不自动补跑停用期间的估值。
