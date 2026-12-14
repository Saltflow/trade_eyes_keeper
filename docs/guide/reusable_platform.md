# 共享运行组件

TEK 和 XBorder 分别管理配置、执行环境、授权、缓存与运行中的数据库。TEK 通过明确的 XBorder 导出结果接收估值与报告。仅部署原生引擎，不复制旧 TEK 投研流水线。

| 模块 | 职责 |
|---|---|
| `src/shared_contracts/`、`src/platform_composition.py` | 确定当前主机的存储与权限范围 |
| `src/task_runtime/` | 任务执行、来源访问限制与重试状态 |
| `src/data_hub/` | 来源身份、原件、解析缓存与引用 |
| `src/model_gateway/` | 模型调用准入、请求记录与费用证据 |
| `src/agent_runtime/` | Pi 进程与工具桥接 |

原件和派生文字分开保存。读取资料时保留来源、日期和授权域。模型调用按实际请求核对，业务记录与网关记录中同一次调用只计一次。不要把活动数据库、用户持仓或凭据复制给另一个项目。

相关说明见[资料目录](dataset_catalog.md)与[架构概览](../architecture_overview.md)。
