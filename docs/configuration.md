# 运行配置

新环境从 [config.yaml.example](../config/config.yaml.example) 开始，填写本机 `config/config.yaml`。已有主机保留原配置和 `config/.env`。示例只展示结构，不能用来覆盖生产的监控池、渠道和规则。

| 配置 | 作用 |
|---|---|
| `stocks` | 监控池。代码使用字符串，保留港股前导零、市场标识和符号 |
| `scheduler` | 时区、采集时刻、缓存截止时间与补跑窗口。`three_daily` 是兼容名称，实际时刻来自配置 |
| `announcements` | 公告采集、内容提取、PDF 和调用预算 |
| `report.events.announcement_lookback_months` | 日报回看月数，默认 2，允许 1 至 24 的整数。详见[事件展示](guide/announcements.md) |
| `notification` | 邮件、飞书、Telegram 外发开关 |
| `interactive` | Bot 接收、白名单、限流与飞书助手。接收命令和推送分别配置 |
| `interactive.feishu.assistant.valuation` | XBorder 可选接口。默认关闭，启用需指定目标主机 `python` 与 `engine` 绝对路径 |
| `point_in_time_data` | 历史原始价格、复权价格、公司行为与披露时点数据 |
| `instrument_audit` | 已有画像目录、报告展示、采集超时和 SEC 请求身份 |
| `optimizer.markets`、`optimizer.reference_base_date` | 兼容现有参考账户的执行配置和基期。市场配置引用 [optimizer_constraints.yaml](../config/optimizer_constraints.yaml) 中的 `execution_profiles` |

## 采集和发报分开管理

保留 `daily_enabled: false`、`run_on_startup: false` 和各固定简报的 `enabled: false`。停用固定报告后，简报配置仍可提供采集时刻与手动简报 ID。不要为增加采集时刻而打开固定发报。

自动报告用受管触发器管理。可用动作是 `daily` 和 `brief`。条件中的代码用于判断和突出显示，报告使用完整监控池。普通个人规则可按明确指令直接管理。公告关键词和估值线需要单独预览并确认。通知发往所有已启用的渠道，无法限定为当前聊天内提醒。

## 本机与线上

线上时刻、启用渠道和监控池统计见[核对记录](development/tek_feature_audit_20261213.md)。不要把本地示例、历史报告或工具清单作为线上状态。凭据只放在目标环境，变更敏感设置后按[部署指南](deployment.md)复核。
