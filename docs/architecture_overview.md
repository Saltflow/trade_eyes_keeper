# TEK 架构与职责

## 日常运行

```text
行情源与公告源 → 数据采集与存储 → 行情、事件、持仓视图
                                     ↓
飞书 / Telegram → 命令或 Pi 工具 → 受管规则或手动报告请求
                                     ↓
                              日报 / 简报执行进程
                                     ↓
                         邮件、飞书、Telegram → 回执与归档
```

`main.py` 组合运行服务。`src/core/runtime_service.py` 管理调度、Bot 和本地心跳。`src/triggers/` 保存规则、检查条件并记录执行结果。采集到新数据不会直接产生一份报告。报告任务由 `src/core/report_execution.py` 隔离执行，`src/notification/` 负责展示与投递。

参考账户从 `src/core/reference_config.py` 取得市场与基期，`src/core/ref_portfolio.py` 结合行情、现金和公司行为更新账本。`src/personal_monitor/` 保留账户、持仓与历史记录。主动通知统一交给受管规则。

## 投研边界

飞书 Pi → `src/interactive/assistant/` 校验权限 → `src/valuation/` 按需调用 XBorder → 校验返回结果 → 查询、归档或预览挂线。XBorder 负责估值、假设试算和研究内容。TEK 确认规则后以行情比较冻结价格线，或在支持的条件命中时请求 XBorder。

行情来源自带的 PE、PB、派息、财报披露时点等数据仍供监控使用。TEK 可以读取已有画像及报告。没有本地估值、回测或优化任务作为兜底。

## 运行状态

[生产审计](development/tek_feature_audit_20261213.md)记录最近核对结果。[部署指南](deployment.md)说明如何分别验证进程、规则、报告和回执。服务通过出站连接接收 Bot 消息，不开放 HTTP 管理端口。
