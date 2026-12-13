# 文档索引

整理日期：2026-11-04。当前使用方式以入口指南和源码合同为准；带日期的开发、审计与报告记录只说明当时的结果。

## 架构与运行

| 文档 | 内容 |
|---|---|
| [架构图独立页](architecture_overview.md) | 当前源码总图与业务分图；五个可复用包、队列/账本归属、触发器、Ke 展示、统一研究及历史环境证据 |
| [XBorder 整合设计](design/xborder_integration.md) | 只读快照、触发器事实、日报 overlay、身份映射、数据共享与部署选项；契约草案，未实现 |
| [Pi Agent 按需调用 XBorder](design/pi_xborder_agent.md) | 股票估值查询、静态价格线、专业报告、固定假设与油价条件。P1–P5 已在本地和仓库实现，生产未启用 |
| [架构与模块职责](architecture.md) | 当前执行机制、业务合同、发布边界与依赖债务 |
| [数据/Pi/执行底座新旧对比](design/reusable_data_research_runtime.md) | 迁移前重复归属、目标边界与本地实现映射；生产尚未发布 |
| [共享资料与可复用平台使用](guide/reusable_platform.md) | 本地统一authority、资料引用、全局容量、模型网关、Pi注入和跨命名空间源包导出；生产尚未发布 |
| [快速开始](guide/quickstart.md) | Python 环境、配置模板、运行和查看结果 |
| [部署与运行](deployment.md) / [首次部署](guide/setup.md) | 服务、依赖、发布及核验 |
| [配置参考](configuration.md) | 主配置、环境变量、市场策略与执行设置 |
| [飞书与 Telegram](guide/feishu_telegram_setup.md) | Bot 凭证、权限及命令 |
| [个人监控隔离测试](guide/personal_monitor_feishu_test.md) | 测试隔离与当前停用状态；不自动恢复本机任务 |

## 业务指南与合同

| 文档 | 内容 |
|---|---|
| [当前报告与手动回测](llm/mainline_strategy_search_backtest.md) | 优化器已删除；保留报告、显式回测和历史产物只读边界 |
| [财报流程](guide/financial_pipeline.md) | 提取、跨年整合、摘要、第三阶段文件交接 |
| [一键年报研究](guide/research_pipeline.md) / [统一编排设计](design/research_pipeline_orchestration.md) | A/HK/US年报、跨批缓存、共享预算、Pi候选维修、进度和故障隔离 |
| [调查建模](design/research_investigation.md) / [正式研究](guide/research_report.md) | Agent 自主调查与公司模型、v7 通用约束、固定三轮与一次模型返工；业务验收案例与实机边界 |
| [单公司摘要](design/company_summary_contract.md) / [横评](design/peer_research_v1.md) | 阶段输入输出合同 |
| [财报数据 V2](design/fundamental_data_contract_v2.md) | 提取结构与边界 |
| [公告](guide/announcements.md) / [A 股源资料采集](guide/ashare_source_backfill.md) | 数据抓取、归档、缺口与回填 |
| [数据集目录](guide/dataset_catalog.md) / [逐时点数据](llm/point_in_time_data.md) | 数据发现及防前视合同 |
| [策略插件](../src/strategy/README.md) | 显式回测使用的策略合同 |
| [跨股票分派账本](development/in_kind_ledger_20261031.md) | 统一权益与结算、港股通估算政策、真实三事件及完整搜参验收边界 |

## 变更、验收与退役

- [Pi/XBorder P1–P5 实施记录（2026-12-13）](development/pi_xborder_implementation_20261213.md) 记录 TEK 提交、XBorder 1.6.0、实测与回放证据、启用及回滚方式。未生产部署、未实投，未观察到油价自然命中。
- [共享资料与通用平台落地验收](development/reusable_platform_acceptance_20261101.md)：本地真实接入、跨项目源包、共享队列、缓存复用、故障红绿测试及历史保护。
- [统一研究编排验收](development/research_pipeline_acceptance_20261101.md)：缓存、预算、故障隔离、20路压力、历史保护及实机验收边界。
- [统一研究实机补验](development/research_pipeline_live_acceptance_20261101.md)：Linux/Pi、Docker候选、真实API、人民币10元合计守卫、零预算复用及交接缺陷修复。

- [v1.20.0实物分派发布](development/in_kind_release_20261031.md)：同一提交对齐本地、GitHub与生产，最小估算开关同步及配置/账户保护证据。
- [基本面量化实验终止](development/failed_quant_experiments_retirement_20261030.md)：旧估值/行业评分/消融、MOE训练、Ke及状态回放因效果始终未正删除，后续不再尝试。
- [项目变更记录](llm/proj4llm.md)：按日期记录实现和验收，不作为当前状态总表。
- [财报与prompt缓存审计](development/financial_prompt_cache_audit_20261030.md)：真实阶段命中率、公共前缀断点、零丢失排列实验及费用优化边界；未执行付费改版验证。
- [公共运行层迁移记录](development/shared_runtime_migration.md)：历史失败、生产部署证据及本机未完成项。公共层已于 10 月 28 日部署，本机测试任务随后主动停用，旧测试源码退役仍未完成。
- [飞书研究问答修复](development/feishu_research_qa_20261029.md)：去模板短路、强制Pi检索、真实模型回放与两文件发布候选；尚未部署。
- [旧研究退役与历史只读](development/research_retirement_20261024.md)：旧包已从60个文件清到4个只读文件（198行），其余实现和手工入口删除；历史查询和已有资料保留。
- [基本面量化复盘](reports/fundamental_quant_postmortem_20261023.md)：历史问题与经验，不能按其中旧入口启动任务。
- `development/` 中其他带日期记录、`reports/`、`archive/`：历史审计、验收与产物说明；旧命令和状态不代表当前能力。
- `design/` 及 `llm/` 中研究性合同：设计或实验边界，是否接入生产以架构页和具体发布证据为准。

HTTP 管理/OTP 已下线；旧基本面研究、PDF 会话、Pi 专用研究包装及自动引用复核执行器已退役。指定旧量化评分、MOE训练和Ke实验已终止。策略优化、Solver、候选晋升/激活及优化通知已整体删除；历史优化产物保留只读。通用助手/Pi桥、财报数据流程、手动回测及 Ke 展示仍沿用现行入口。
