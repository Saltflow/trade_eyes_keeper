# TEK 文档

判断实际运行能力先看[生产核对](development/tek_feature_audit_20261213.md)，再查当前主机的服务状态、有效配置、规则与回执。仓库实现与生产启用情况分开记录。

| 任务 | 阅读顺序 |
|---|---|
| 检查信号、订阅研究和排查投递 | [飞书私聊命令](guide/tek_agent.md) · [会话耗时](guide/agent_latency.md) · [报告渠道](guide/report_delivery.md) |
| 查看后续规划 | [TEK 与 XBorder 路线图](roadmap.md) |
| 了解产品 | [定位](../README.md) → [系统架构](architecture_overview.md) |
| 本机验证 | [快速开始](guide/quickstart.md) → [配置](configuration.md) |
| 接收报告和管理规则 | [Bot 设置](guide/feishu_telegram_setup.md) → [公告与事件](guide/announcements.md) |
| 查资料和历史记录 | [数据目录](guide/dataset_catalog.md) → [共享组件](guide/reusable_platform.md) |
| 了解 XBorder 接口 | [飞书使用与手动同步](guide/xborder_feishu.md) → [调用与挂线](design/pi_xborder_agent.md) → [分阶段验收记录](development/pi_xborder_implementation_20261213.md) |
| 发布和排障 | [部署](deployment.md) → [代码维护说明](llm/proj4llm.md) |

`development/`、`reports/` 和 `archive/` 中的旧记录保留当时的验收、故障与决策，可能提及已退役的命令或旧监控池。旧版说明和架构图可从 Git 历史查阅。
