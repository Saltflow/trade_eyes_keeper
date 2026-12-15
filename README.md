# Trade Eyes Keeper · TEK

TEK 为自选标的提供跨市场行情监控、公告跟踪、持仓记录和报告通知。它把行情、公告和账户变动整理成日报与简报，在约定时间或条件满足时通知用户。用户也可以通过飞书管理标的、查看触发记录和核对投递结果。

## 线上在做什么

2026-12-16 上线 **TEK 1.24.1**（`fb3bd360`），服务器使用独立仓库的 XBorder 1.8.0（`ac7f01b`）。发布时监控池有 31 个标的，覆盖内地、香港、新加坡和美国，共 19 条生效规则。自动发报由受管触发器决定。详见[生产验收](docs/development/tek_feature_audit_20261213.md)和[版本记录](CHANGELOG.md)。

| 用户需求 | TEK 负责的工作 |
|---|---|
| 盯盘 | 维护自选池，采集价格和来源时间，标明延迟、最近收盘或数据缺口 |
| 看事件 | 跟踪公告、分红、分派及锁定事项，按规则筛选和通知 |
| 查持仓 | 记录实际账户和参考持仓，处理公司行为，核对变动。没有券商下单入口 |
| 收报告 | 手动或按条件生成日报、简报，查看归档、附件和各渠道回执 |
| 管理服务 | 飞书 Pi 助手、Bot 命令、配置预览与确认、任务及资料查询 |

## 与 XBorder 的分工

投研计算由 **XBorder** 负责，包括财报研究、标的画像、同业比较、估值与研究报告。TEK 按授权调用 XBorder 查询估值、获取报告、预览并确认挂线。行情比较、规则状态和通知归 TEK。接口关闭或 XBorder 拒估时，TEK 不自行补算。

在飞书私聊中可以直接问单只标的最近的公告或派息安排。日历缺少日期时，助手会查官方公告并给出原文入口。用 `/tek 自检` 核对信号和发报结果，用 `/tek 研究` 查看订阅。财报、重大公告和估值变化需要[按主题确认订阅](docs/guide/tek_agent.md)。各类 PDF 支持的渠道见[报告投递表](docs/guide/report_delivery.md)。

[飞书原生研究指南](docs/guide/xborder_feishu.md)提供查询、原版报告、同行比较、油价假设和挂线示例。TEK 已移除策略、回测、搜参和旧研究执行链，保留旧账本、画像和报告读取。估值和研究由服务器的 XBorder 原生引擎计算，资料可手动同步。

## 从这里开始

- [TEK 与 XBorder 路线图](docs/roadmap.md) · 报告体验、Agent 智能化、组合研究、行业覆盖和数据建设
- [快速开始](docs/guide/quickstart.md) · [配置](docs/configuration.md) · [飞书与 Telegram](docs/guide/feishu_telegram_setup.md)
- [架构与职责](docs/architecture_overview.md) · [部署核对](docs/deployment.md) · [完整文档索引](docs/README.md)

只查看本机状态可用 `python main.py --status`。`--once`、`--brief` 和服务模式可能产生真实投递，验证代码优先运行离线测试。
