# Pi/XBorder P1–P5 实施记录

2026-12-13 · [首版设计与验收条件](../design/pi_xborder_agent.md) · [分阶段开发记录](../llm/proj4llm.md)

**P1–P5 已在本地和仓库实现。TEK 未生产部署，生产未启用估值，XBorder 未部署到 Linux `/opt`。** 飞书、邮件和 Telegram 均未真实投递。P5 已做受控回放，尚未观察到油价自然命中。首版整体验收仍有未完成项。

## 1. 交付清单

TEK 五个提交已推送至 `master`，本次核对的远端提交为 `97495a31`。五个 Pi 工具由[助手服务](../../src/interactive/assistant/service.py)按权限注册，参数契约见 [src/valuation/](../../src/valuation/) 下的同名 JSON。

| 阶段与提交 | 工具与行为 | 主要实现（相对 TEK 的 `src/`） |
|---|---|---|
| P1 `9e60ffac` | `valuation_get` 按需查股票、查状态、取消手动任务。合格快照按收包时间复用 24 小时，启动、日报和过期均不主动估值 | `interactive/assistant/valuation_tools.py`，`valuation/` 下的 identity、jobs、runner、contracts、snapshots |
| P2 `8ea80294` | `valuation_trigger_preview`、`valuation_trigger_confirm` 分开预览与确认。逐线冻结报价币原值，独立记账，同次采样可合并完整 brief 或 daily，比较时不重估 | `interactive/assistant/valuation_trigger_tools.py`、`valuation/triggers.py`、`triggers/valuation_bindings.py`、`notification/valuation_context.py` |
| P3 `c433d661` | `valuation_report` 从快照生成图文草稿、查找归档、预览重发。手动发送须原用户在原飞书会话另行确认，逐件记回执 | `interactive/assistant/valuation_report_tools.py`，`valuation/` 下的 reports、report_view、charts、renderer、artifacts，`notification/valuation_delivery.py` |
| P4b `bc71f3aa` | `valuation_assumption` 的 `prepare_profile` 只查能力并保存配方，`evaluate` 才发起试算。默认任务与配方任务隔离，核验失败不回退默认模型 | `valuation/profiles.py`、`valuation/profile_audit.py`、`valuation/runner.py`、`valuation/contracts.py` |
| P5 `97495a31` | 复用 P2 工具创建 `oil_price` 条件，仅支持 00883。首次有效命中才按事件提交一次刷新估值。外部油价只作触发条件，固定公司实现油价须另选配方 | `data/oil_prices.py`、`triggers/runtime.py`、`triggers/store.py`、`valuation/oil_events.py` |

### P4a · XBorder 独立版本

- `dsh-plugins/packages/xborder` 的提交 `f6767c6` 对应标签 `v1.6.0`。本机 DSH `desktop` profile 已安装 `dsh-xborder` 1.6.0。TEK 另行指定解释器和引擎目录。
- 发布包 `dist/dsh-xborder-1.6.0.tgz` 的 SHA-256 实测为 `7731ec56b34f0bcbcd2bf0df724bff85ebb8bd5b67f99c33c34bdfbcac9fedab`。
- 无配方沿用 [xborder.export/1](../design/xborder_export_v1.schema.json)。带配方先查 `export-capabilities`，再用 `export --profile` 接收 [xborder.profile/1](../design/xborder_profile_v1.schema.json)，输出含 `profile_audit` 的 [xborder.export/2](../design/xborder_export_v2.schema.json)。TEK 核对配方摘要、能力版本 1、`oil_gas` 模型指纹 `f4b0c06a44113ed7` 和逐期生效值。

## 2. 验收证据

以下为 2026-12-13 交付记录中的各次测试结果。测试范围有重叠，各行独立列示。

| 范围 | 结果 |
|---|---|
| TEK [tests/valuation](../../tests/valuation/) | 230 passed |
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

### 601318 与 BRK-B · 查询、价格线和报告

- P1–P3 使用当时安装的 1.5.1。真实 `601318.SS` 快照报价日为 2026-12-11，7% 档悲观、基准分别为 81.61820130527218、154.5181729824904 CNY/股。以快照价 54.98 回放，两条线分别命中，合并为一份 brief，新增估值次数为零。
- P3 用同一原包核对十个面板、五张图、移动端首屏及 8 页中文 PDF。有效同行与可加总保险分部缺失，报告标明缺口。飞书 HTTP 回执由测试模拟。
- 裸代码 `BRKB` 需澄清。真实 `BRK-B` 因股本证据不足仍为 `unvalued`，挂线预览返回 `threshold_unusable`。已验证拒估处理，设计 §9.2 要求的 BRK-B 双线正例仍缺。

### P5 · 行情实读与受控回放

12 月 13 日实读 Yahoo Finance 的 Brent `BZ=F` 和 WTI `CL=F`，分别为 83.04、77.20 USD/bbl。两笔时间戳均落在 12 月 11 日 UTC，系统判为陈旧，记作 `unknown`。[样本与原响应摘要](../../tests/valuation/oil/yahoo.json)保留了来源和时间。

[油价回放](../../tests/valuation/test_oil.py)在受控时钟下使用 2020-03-04 至 03-05 的 Brent 收盘价 51.13 → 49.99 USD/bbl，估值结果取自独立的 2026 年 P4 固定包。该回放仅验证事件处理，不能据此推断 2020 年估值或生产自然命中。

- 确认前和未命中时均为零次估值。首次满足 ≤50 后，默认模型和固定配方两个独立案例各提交一个任务。重复样本和重启均未新增任务。
- 超时、配方不符和进程中断保留失败或未知回执。完整 brief 回放保留 26 行监控池和顶部结果，池内报价留空，仅核对布局与回执处理。

## 3. 未完成项与风险

- **部署和投递**仍需在目标 Linux 环境验证独立引擎、中文字体、Chromium、完整报告质量检查与各渠道回执。手动报告仅发原飞书会话，受管规则使用全部已启用渠道。离线完成状态无法证明送达。
- **油价源**使用 Yahoo 自行换月的近月连续期货，不能当作现货或指定交割月。上线前需核实使用与分发许可、持续可用性、延迟、时段和换月行为。缺失、陈旧、未来或换月不明的样本不能触发。P5 仍待观察自然命中。
- **BRK-B** 仍需可验证的股本依据、同股类行情和可用估值快照，才能补验双线。不得用其他股票的回放替代。

## 4. 启用与回滚方式（本次未执行）

1. 在目标主机独立安装并核对 XBorder 版本、包摘要及依赖，保留上一版本。TEK 需携带上述 Schema 和 `src/valuation/*.json`。先检查导出、能力清单及本地渲染依赖。
2. [助手配置](../../src/interactive/assistant/settings.py)中 `interactive.feishu.assistant.valuation.enabled` 默认 `false`。启用需同时开启助手，在 `valuation` 下设置 `python` 为解释器文件绝对路径、`engine` 为包含 `xborder/` 与 `requirements.txt` 的目录绝对路径，再开启估值。工具需研究权限或全权限，规则操作还需受管触发器权限。
3. 回滚前先暂停已确认的估值规则，核对在途任务、命中与投递回执，再关闭估值入口。保留冻结快照、配方、归档和回执，避免重复计算或重发。关闭助手入口不能替代暂停已有规则。
4. TEK 与 XBorder 分别回退并复核兼容性。1.5.1 仅适用无配方 v1，回退后保持配方相关操作停用。恢复前重新核验版本、权限、有效期和受众，不自动补跑停用期间的估值。
