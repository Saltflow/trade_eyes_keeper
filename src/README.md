# TEK 源码导航

从 [main.py](../main.py) 和 [架构概览](../docs/architecture_overview.md) 进入。

| 目录 | 职责 |
|---|---|
| `core/`、`session/` | 运行服务、报告工作进程、参考账户与会话 |
| `data/`、`instruments/`、`data_hub/` | 行情、公司行为、时点资料、已有画像读取和原件索引 |
| `triggers/`、`notification/` | 规则、事件、报告展示与投递 |
| `personal_monitor/` | 账户、持仓和历史记录 |
| `interactive/`、`agent_runtime/` | Bot、授权、预览确认与 Pi 桥接 |
| `valuation/` | XBorder 调用、结果校验、报告交付和挂线 |
| `task_runtime/`、`model_gateway/`、`shared_contracts/` | 任务、调用记录与共享边界 |
