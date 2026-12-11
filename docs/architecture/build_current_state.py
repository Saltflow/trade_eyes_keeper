"""Build the offline, source-anchored architecture atlas without importing the app."""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
NODES = {}


def reference(spec):
    path, _, symbol = spec.partition("|")
    source = ROOT / path
    assert source.is_file(), path
    content = source.read_text(encoding="utf-8-sig")
    line = 1
    if symbol:
        if symbol.isdigit():
            line = int(symbol)
            assert line <= len(content.splitlines()), spec
        else:
            tree = ast.parse(content)
            matches = [n.lineno for n in ast.walk(tree)
                       if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                       and n.name == symbol]
            assert matches, spec
            line = min(matches)
    return {"path": path, "line": line, "symbol": symbol,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}


def n(key, title, subtitle, kind, role, refs, boundary, location=""):
    NODES[key] = dict(id=key, title=title, subtitle=subtitle, kind=kind, role=role,
                      refs=[reference(s) for s in refs.split(";")],
                      boundary=boundary, location=location)


n("sources", "行情与公开披露来源", "市场路由 · 公告状态接口", "external",
  "StockWebCrawler 按市场选择行情来源；AnnouncementFetcher 提供公告及来源状态。普通 A 股：新浪→QQ；A 股 ETF：QQ→新浪；HK：新浪港股→QQ→Yahoo→QQ 国际；US：新浪美股→Yahoo→QQ 国际；SG：SGX。",
  "src/data/web_crawler.py|fetch_stock_data;src/data/announcement_fetcher.py|fetch_announcements_status;src/data/sgx.py",
  "外部服务是 I/O 边界；此次未请求来源，未核验实时可达性或数据覆盖。路由来自实现分支，不采用旧注释中的来源清单。")
n("fetch", "采集与数据装配", "StockDataFetcher / DataSource", "process",
  "经 DataSource 读取或补充历史，计算技术指标并补基本面；fetch_to_session 汇入 Session，导出合并历史 CSV。实时报告报价通过另一入口冻结。",
  "src/core/data_fetcher.py|StockDataFetcher;src/data/data_source.py|DataSource;src/data/technical_indicators.py",
  "历史数据、展示基本面与报告原始实时价具有不同用途；本次未执行采集。")
n("session", "报告会话", "SessionManager → SessionContext", "process",
  "SessionManager 创建并在进程内维护会话。SessionContext 承载 stocks_data、公告、配售、分红日程、错误及报告报价质量；get_all_dataframe 汇总股票行。",
  "src/session/session_manager.py|SessionManager;src/models/schemas.py|SessionContext",
  "_sessions 是内存字典，不是持久化数据库。")
n("quotes", "报告报价快照", "prepare_report_quotes / assess_quote", "process",
  "按配置标的冻结原始实时价格、来源时间与质量判定到 Session；参考组合使用 memoized 报价适配。报告展示与净值估值共用这一轮报价。",
  "src/core/report_quotes.py|prepare_report_quotes;src/core/report_quotes.py|assess_quote",
  "强制报告不绕过报价质量检查；本次未验证实时行情。")
n("report", "日报 / 简报业务", "run_daily_task / run_brief_report", "process",
  "业务函数创建 Session、获取报告上下文、冻结报价、读取参考持仓并调用 NotifierManager。日报可应用公司行为并保存参考持仓，再生成展示状态。",
  "main.py|run_daily_task;main.py|run_brief_report;src/core/ref_portfolio.py|RefPortfolioManager",
  "常规报告没有自动进入研究/参数搜索的必经调用；公司行为更新不等同策略调仓。")
n("builders", "事件与就绪投影", "report_builders / report_policy", "process",
  "report_builders 统一事件行、事件文本及数据就绪投影；report_policy 提供各渠道共用的价格与基本面展示。",
  "src/notification/report_builders.py|build_daily_event_rows;src/notification/report_builders.py|report_data_readiness;src/notification/report_policy.py",
  "不是全部 HTML/PDF 的唯一生成器；HTML、卡片、文本和 PDF 各有渲染入口。")
n("notifier", "通知分发与回执", "NotifierManager", "process",
  "依启用渠道实例化通知器，分发 daily/brief，汇总各渠道 sent/failed/unknown/partial/skipped 等结果。",
  "src/notification/manager.py|NotifierManager;src/notification/manager.py|_dispatch",
  "_trigger_context 存在时使用三种 trigger 专用适配，否则使用普通通知器；本次未发送。")
n("email", "邮件 HTML", "EmailNotifier", "external",
  "构建日报/简报 HTML，添加日报 PDF 附件，经 SMTP 发送并保存本地邮件副本。",
  "src/notification/email_notifier.py|send_daily_report_from_session;src/notification/email_notifier.py|_build_email_body;src/notification/email_notifier.py|_send_email",
  "本地图示仅描述实现路径；不代表收件箱已接收。")
n("pdf", "PDF 编译", "LaTeX → XDV → PDF", "process",
  "generate_daily_pdf 读取 report_daily.tex；xelatex -no-pdf 编译两遍后由 xdvipdfmx 生成 PDF bytes，交给邮件附件链。",
  "src/notification/daily_pdf.py|generate_daily_pdf;src/notification/daily_pdf.py|_compile_pdf;src/templates/report_daily.tex",
  "飞书/TG 普通报告不以 PDF 为必经依赖；本次未运行 TeX 编译。")
n("chat", "飞书 / Telegram 报告", "卡片 / 分段文本", "external",
  "普通飞书报告生成基本面表和事件卡片；TG 生成基本面和事件文本；两者组合分段投递回执。",
  "src/notification/feishu_notifier.py|_send_report;src/notification/telegram_notifier.py|_send_report",
  "实际渠道开关、凭证与外部送达状态未核验。")
n("trigger_delivery", "触发报告渠道", "Email / Chat / Telegram adapters", "external",
  "_trigger_context 驱动 TriggerEmailNotifier、TriggerChatNotifier、TriggerTelegramNotifier；沿用完整报告业务，检查绑定并记录投递状态。",
  "src/triggers/email_delivery.py;src/triggers/delivery.py;src/triggers/telegram_delivery.py",
  "公告分类上下文与普通触发上下文不是同一个字段；不能据事件类型推断使用哪一组渠道实例。")
n("cli", "CLI 与业务入口", "main.py / report_cli", "control",
  "--once/--brief 先走轻量 report_cli 入共享执行器；服务模式启动 RuntimeService；另外提供画像审计和 PIT 回填显式入口。",
  "main.py|17;main.py|_build_argument_parser;src/core/report_cli.py|main",
  "当前参数表没有 --optimize。此图不沿用旧运行示例。")
n("jobs", "报告队列与子进程", "reports.daily / reports.brief", "control",
  "注册 report lane、共享 reports concurrency key；_report_handler 启动 main.py --report-worker，worker 直接调用日报/简报业务并写结果。",
  "src/core/report_execution.py|register_report_jobs;src/core/report_execution.py|_report_handler;src/core/report_execution.py|run_report_worker",
  "有效报告 job 只有 daily/brief；每次请求携带配置快照，敏感值由 worker 从当前配置恢复，页面不展示内容。")
n("executor", "共享任务执行器", "ExecutionRuntime / ExecutionStore", "control",
  "SQLite 持久队列、ModuleSpec/JobSpec 注册、lane 调度、owner 心跳、租约、取消和结果。core.execution 仅兼容映射到 task_runtime.execution。",
  "src/task_runtime/execution.py|ExecutionRuntime;src/task_runtime/execution.py|ExecutionStore;src/core/execution.py",
  "库可被不同 Authority 实例复用；应用运行 DB 和共享材料/模型 DB 不应画成同一个固定物理文件。")
n("bots", "出站 Bot 接收", "Feishu WS / Telegram polling", "external",
  "飞书 SDK 的出站 WebSocket 与 Telegram getUpdates 长轮询接收消息，进入命令或 assistant 工具。",
  "src/interactive/feishu_bot.py|FeishuBot;src/interactive/telegram_bot.py|TelegramBot;src/interactive/assistant/service.py",
  "RuntimeService 没有装配 HTTP 管理监听器；当前连接与授权配置未核验。")
n("trigger", "普通触发器运行时", "TriggerRuntime", "control",
  "timer 提交 evaluate/refresh/due 工作；加载事实、评估规则、记录 occurrence/action，合并待处理 action 并事务提交报告任务，reconcile 跟踪结果。",
  "src/triggers/runtime.py|TriggerRuntime;src/triggers/runtime.py|_submit_pending;src/triggers/runtime.py|reconcile",
  "当前宿主仅在 register_reports 且 Feishu Bot 存在时装配；不能推断实际运行规则。")
n("ann_runtime", "公告分类运行时", "AnnouncementRuntime", "control",
  "timer 将 announcements.slot 交给 announcement_sources lane；run_slot 执行采集、admission、批次冻结和提交。",
  "src/triggers/announcement_runtime.py|AnnouncementRuntime;src/triggers/announcement_service.py|run_slot",
  "与普通 TriggerEvaluator 独立；由 announcements.trigger_enabled（代码缺省 True）控制装配。实际开关未读取。")
n("runtime", "服务生命周期", "RuntimeService", "control",
  "持有服务进程锁，注册报告、出站 Bots、普通/公告触发器及健康记录，管理 executor、scheduler 与 Bot 线程的启动停止。",
  "src/core/runtime_service.py|RuntimeService;src/core/runtime_service.py|run",
  "已核查代码装配；本次没有启动服务或检查生产存活状态。")
n("deploy", "部署入口", "ci_cd_deploy.py", "control",
  "执行部署前检查、配置同步、源文件同步、发布清单生成，装配 systemd 并校验 MainPID 与本地 heartbeat。",
  "ci_cd_deploy.py|deploy;ci_cd_deploy.py|_pre_deploy_checks;ci_cd_deploy.py|_build_runtime_verify_command",
  "这里只记录部署实现；未执行 dry-run、部署、SSH 或远程核验。")
n("systemd", "systemd 服务定义", "trade-eyes.service", "control",
  "部署脚本构建 /etc/systemd/system/trade-eyes.service，ExecStart 指向 python3 main.py --service，Restart=on-failure，并处理旧 health 服务与 cron 迁移。",
  "ci_cd_deploy.py|_build_runtime_systemd_command;scripts/server_init.sh",
  "服务文件由脚本生成；不是当前远端服务内容的读取结果。")
n("build", "进程固定发布身份", "build_info / release.json", "store",
  "write_release_manifest 保存版本、commit、源文件哈希与 deployment_id；get_build_info 缓存每进程发布身份。",
  "src/core/build_info.py|write_release_manifest;src/core/build_info.py|get_build_info",
  "代码 HEAD 与已部署身份是两种证据；本次只记录本地 HEAD，不声称部署一致。",
  "data/deployment/release.json（代码默认）")
n("heartbeat", "本地运行证据", "service_status.json / stop request", "store",
  "状态文件包括 freshness、Bot 线程、execution 和健康通知；stop request 绑定进程身份，服务读取并处理。",
  "src/core/runtime_service.py|read_service_status;src/core/runtime_service.py|runtime_directory;src/core/runtime_service.py|request_service_stop",
  "未读取实际状态文件；文件路径来自代码。", "<storage.data_dir>/runtime/service_status.json；service_stop.json")
n("scheduler", "非报告调度生命周期", "ScheduleManager", "control",
  "启动与 reload 移除 daily/startup_task/optimize/brief_*/fundamental_quant* 旧任务；保留非报告任务与 scheduler 生命周期。",
  "src/core/schedule_manager.py|ScheduleManager;src/core/schedule_manager.py|_retired_job",
  "旧固定报告配置可以被读取，但不会注册报告回调；自动报告由 managed triggers 负责。")
n("settings", "配置与业务装配", "ConfigStore / authority_for", "control",
  "ConfigStore 提供运行配置和受控更新；platform_composition 将项目存储/时间策略注入可复用库。",
  "src/core/config_store.py|ConfigStore;src/platform_composition.py|authority_for;src/platform_composition.py|collection_expiry",
  "本次没有读取 config/.env 或展示配置秘密；路径覆盖与启用状态未确认。")
n("runtime_db", "应用运行 SQLite", "execution + triggers + announcements", "store",
  "报告执行、普通规则、公告规则和各自状态表共享配置中的应用运行 DB 文件；表职责独立。",
  "src/core/report_execution.py|runtime_path;src/triggers/store.py|TriggerStore;src/triggers/announcement_store.py|AnnouncementStore",
  "路径是代码默认，不是本次打开数据库的结果。", "<storage.data_dir>/runtime/feishu_assistant.sqlite3；缺省 data/runtime/feishu_assistant.sqlite3")
n("csv", "行情缓存与历史导出", "CSV / CSV.meta", "store",
  "DataSource 保存每标的行情 CSV 和抓取元数据；StockDataFetcher 导出合并完整历史。",
  "src/data/data_source.py|DataSource;src/core/data_fetcher.py|fetch_to_session",
  "缓存复权历史与原始报告实时价不等价；不能将 CacheManager 的保留期套到全部存储。",
  "cache/data/{code}.csv + .csv.meta；data/{code}_history.csv（代码默认）")
n("cache", "多类缓存", "CacheManager", "store",
  "分别保存 data、analysis、analysis_financial、announcement_content、announcement_extraction、pdf_files、historical/data 与 metadata。",
  "src/data/cache_manager.py|CacheManager",
  "保留期读取配置（默认 7 天）；各读写和清理方法有独立范围。目录存在不证明数据有效。", "<storage.cache_dir>/…（缺省 ./cache）")
n("pit_market", "时点市场仓", "PointInTimeMarketStore", "store",
  "存储原始/复权价格、公司行为、来源和诊断，供严格历史回测与季度特征读取。",
  "src/data/market_history.py|PointInTimeMarketStore;src/data/backtest_data.py|prepare_backtest_data",
  "需要遵守市场 cutoff；本次未检查仓内数据完整率。", "data/point_in_time/market/{safe_code}.csv、.actions.json、.meta.json（缺省）")
n("pit_fin", "时点财报仓", "PointInTimeFundamentalStore", "store",
  "按报告期、真实披露日和来源保留财报及修订；as_of 读取当时已公开的资料，无披露日期的行不写入。",
  "src/instruments/point_in_time.py|PointInTimeFundamentalStore",
  "当前最新基本面不等同历史时点财报；本次未验证实际披露覆盖。", "data/point_in_time/fundamentals/{safe_code}.statements.json（缺省）")
n("backfill", "时点数据回填", "PointInTimeBackfillService", "process",
  "按显式入口获取市场历史及披露财务，分别写入两个 PIT store；可选择不回填市场历史。",
  "src/data/point_in_time_backfill.py|PointInTimeBackfillService;scripts/backfill_point_in_time.py",
  "本次没有执行回填或新增事实数据。")
n("authority", "共享存储身份", "AuthorityRef", "store",
  "authority_for 选择 root/scope；AuthorityRef 提供 execution、requests、models 账本路径及按 scope 隔离的材料根。",
  "src/shared_contracts/authority.py|AuthorityRef;src/platform_composition.py|authority_for",
  "可由参数、配置或环境覆写；默认目录不是所有部署的固定路径。",
  "缺省 data/shared_platform；execution.sqlite3 / requests.sqlite3 / models.sqlite3 / materials/<scope_id>")
n("materials", "材料与解析对象", "DataHub / AuthorityHTTP", "store",
  "按内容地址保存 objects、来源 aliases、parsed 与 renditions；AuthorityHTTP 应用请求策略，材料生产任务使用共享执行库。",
  "src/data_hub/materials.py|DataHub;src/data_hub/http.py|AuthorityHTTP;src/data_hub/runtime.py|run_material_task",
  "下载/解析 callback 是外部 I/O 边界；材料与模型输出分账。", "<authority_root>/materials/<scope_id>/{objects,aliases,parsed,renditions}")
n("catalog", "数据文件目录索引", "DatasetCatalog", "store",
  "扫描并索引业务文件与材料，支持目录构建和文本读取；SQLite 保存目录索引而非替代所有原始数据文件。",
  "src/data/dataset_catalog.py|DatasetCatalog;scripts/build_dataset_catalog.py",
  "本次未构建/更新索引。", "data/dataset_catalog/catalog.sqlite3（代码默认）")
n("archive", "邮件与附件归档", "HTML / MIME bytes / hashes", "store",
  "EmailNotifier 为邮件正文生成唯一命名的本地副本，附件 bytes 与哈希保存在附件目录。",
  "src/notification/email_notifier.py|_save_email_copy;src/notification/email_notifier.py|815",
  "本地归档存在与远端送达是不同事实；本次未读取业务邮件。", "data/email_archive/*.html；data/email_archive/.attachments（默认）")
n("worker_files", "每次报告运行产物", "request / result / phase / log", "store",
  "报告 handler 为每次执行保存 request.json、result.json、phase.json、worker.log，用于子进程通信和结果留痕。",
  "src/core/report_execution.py|_report_handler;src/core/report_execution.py|run_report_worker",
  "页面只引用代码，不嵌入请求配置、日志或任何凭证。")
n("fixtures", "固定测试资料", "tests/fixtures", "boundary",
  "公告、披露、财务契约、研究与报告回放资料；同时包含保存的来源材料和显式合成用例。测试代码读取这些文件进行离线检查。",
  "tests/fixtures/baostock_profit_scope.json;tests/test_research_pipeline_history_flow.py;tests/triggers/test_announcement_categories.py",
  "测试输入不作为生产事实库。此次只验证架构页面；没有运行业务测试或真实报告。", "tests/fixtures/（当前受跟踪文件见覆盖索引）")
n("portfolio", "参考持仓与个人持仓", "RefPortfolioManager / personal store", "store",
  "参考组合 YAML 由日报/简报读取并做公司行为更新；个人持仓模块保留数据与历史回执。个人报价工具复用公开来源。",
  "src/core/ref_portfolio.py|RefPortfolioManager;src/personal_monitor/store.py;src/personal_monitor_runtime.py",
  "独立 personal-monitor 通知运行时已不承担通知；所有定时/条件报告走 managed pipeline。",
  "data/ref_portfolio_a.yaml、ref_portfolio_hk.yaml、ref_portfolio_us.yaml；个人存储路径由 store 配置")
n("rule_tools", "规则管理入口", "TriggerTools", "control",
  "assistant 将 trigger_manage 分发给 TriggerTools，归一化规则并写普通 TriggerStore；规则生命周期与执行状态分开。",
  "src/interactive/assistant/trigger_tools.py|TriggerTools;src/interactive/assistant/service.py|2233",
  "只描述工具接线；实际用户规则与授权对象未读取。")
n("rules", "规则模型与依赖", "normalize_spec / schedule", "process",
  "校验 condition、schedule、event 和 action，收集字段依赖；managed action 保留 optimize 值但拒绝执行，执行仅 daily/brief。",
  "src/triggers/models.py|normalize_spec;src/triggers/models.py|collect_dependencies;src/triggers/schedule.py",
  "dividend.next_payment 限 once + 单个 daily；dividend.lifecycle 限单个 daily/brief。")
n("facts", "普通触发事实", "FactSnapshot / load_trigger_facts", "process",
  "合并行情、免费历史/估值、已完成报告快照、公告与公开分红计划；昂贵字段依赖已准备的报告快照。",
  "src/triggers/facts.py|load_trigger_facts;src/triggers/facts.py|FactSnapshot;src/triggers/catalog.py|build_report_field_catalog",
  "普通公告事件读取关闭 content fetching 与 LLM extraction；缺失事实不凭空填补。")
n("evaluator", "价格 / 日期 / 通用事件", "TriggerEvaluator", "process",
  "评估条件三值结果、日期计划和事件 occurrence，交由普通规则账本记录 action。",
  "src/triggers/evaluator.py|TriggerEvaluator;src/triggers/evaluator.py|event_occurrences",
  "announcement.classified 不走此 evaluator；它有独立 collection/admission/release 链。")
n("next_dividend", "下一笔公开派息", "dividend.next_payment", "process",
  "从公开分红计划确定下一笔目标并生成到期 occurrence，不依赖个人持仓。",
  "src/triggers/evaluator.py|dividend_target;src/triggers/facts.py|793;src/data/dividend_events.py|DailyDividendEventResolver",
  "只支持单次完整日报动作；未验证实际目标日期。")
n("lifecycle", "分红生命周期", "dividend.lifecycle", "process",
  "将 ex_date/payment_date 归一化成事件目标与 edge/once occurrence；使用公开分红事实。",
  "src/triggers/dividend_lifecycle.py|targets;src/triggers/dividend_lifecycle.py|normalize_event;src/triggers/evaluator.py|516",
  "不推断个人持仓权益；单个 daily/brief 动作。")
n("trigger_store", "普通规则账本", "TriggerStore", "store",
  "持久化规则、评估状态、occurrences 和 actions；claim_pending 获取待提交动作。报告提交与 action 标记使用同一 SQLite 事务。",
  "src/triggers/store.py|TriggerStore;src/triggers/store.py|record_occurrence;src/triggers/store.py|claim_pending",
  "与 AnnouncementStore 使用同配置文件路径但独立表结构。")
n("snapshots", "报告事实快照", "capture_report_snapshot", "store",
  "已完成报告准备过程将公开数据快照提供给普通触发器事实读取，避免在评估中重复昂贵准备。",
  "src/triggers/snapshots.py|capture_report_snapshot;src/triggers/facts.py|489",
  "快照可用性与当前市场实时价不是同一判断；此次未检查实际快照。")
n("ann_rule", "分类公告规则与身份", "announcement.classified", "control",
  "announcement_manage 独立入口，preview/confirm 冻结规则与已确认的证券身份绑定。",
  "src/interactive/assistant/announcement_tools.py|AnnouncementTools;src/triggers/announcement_bot_service.py|preview_rule;src/triggers/announcement_rule_schema.py|normalize_announcement_rule",
  "不是普通 TriggerStore 的 event 变体；使用独立 schema 与 store。")
n("planner", "依赖计划", "plan_announcement_dependencies", "process",
  "由 active 规则、确认身份和 slot 形成查询计划，交给 collection adapter。",
  "src/triggers/announcement_dependencies.py|plan_announcement_dependencies;src/triggers/announcement_identity.py",
  "planner 本身不联网、不写数据库。")
n("collection", "公告采集与匹配", "collect_with_fetcher → collect_announcements", "process",
  "adapter 先调用 planner，再使用 AnnouncementFetcher 状态接口采集，返回 documents、逐规则 matches 与 diagnostics。",
  "src/triggers/announcement_fetch_adapter.py|collect_with_fetcher;src/triggers/announcement_collection.py|collect_announcements;src/data/announcement_fetcher.py|fetch_announcements_status",
  "外部来源在此进入；本次未调用来源接口。")
n("admission", "公告准入决策", "admit_announcements", "process",
  "结合 documents、matches 与已持久状态，输出逐文档/路由决策和 observation、occurrence、quota、cooldown 状态变更提案。",
  "src/triggers/announcement_admission.py|admit_announcements",
  "此层生成提案，由 store 原子提交；不直接渲染报告或发送消息。")
n("ann_store", "公告状态与批次", "AnnouncementStore.apply_admission", "store",
  "独立公告 rules/states/batches/admissions/releases 表保存规则及准入结果。",
  "src/triggers/announcement_store.py|AnnouncementStore;src/triggers/announcement_store.py|apply_admission",
  "与普通 triggers 共用应用 DB 文件，但不是同一规则账本。")
n("release", "冻结待释放批次", "freeze_release / due_releases", "store",
  "将 batch 冻结为 payload、hash 与 request_id；提供 immediate 和到期 release，提交时保留请求身份。",
  "src/triggers/announcement_store.py|freeze_release;src/triggers/announcement_store.py|freeze_immediate;src/triggers/announcement_store.py|due_releases",
  "冻结与提交是不同步骤；release 存在不代表通知已送达。")
n("ann_submit", "公告报告适配", "make_submit_callback", "control",
  "把 frozen release 放入 _announcement_context，通过 submit_report 提交既有 daily/brief，保持原 request_id。",
  "src/triggers/announcement_submit.py|make_submit_callback;src/triggers/announcement_service.py|run_slot",
  "适配器不自行渲染或发送；后续由完整报告业务处理。")
n("ann_slots", "公告时段与编排", "slot / summary / run_slot", "control",
  "工作日采集 slot：09:50/11:00/13:30/14:30/19:00；周末：10:00/14:00/19:00。09:50 summary 每自然日处理；周末 09:50 只 release summary，周末采集仅 A 市场。run_slot 先处理旧到期批次，再采集/准入/冻结/提交。",
  "src/triggers/announcement_dependencies.py|27;src/triggers/announcement_runtime.py|next_announcement_slot;src/triggers/announcement_service.py|run_slot",
  "next slot 不回补漏掉时段；代码时段不是本次观测到的生产触发记录。")
n("strategy", "策略注册与插件", "TradingStrategy → TradePlan", "process",
  "discover_strategies 导入 plugins 注册表；策略按统一 API 生成 TradePlan，供回测执行。",
  "src/strategy/registry.py|discover_strategies;src/strategy/api.py|TradingStrategy;src/strategy/registry.py|get_strategy",
  "当前有 11 个具体策略插件；存在策略实现不代表正在生产激活。")
n("backtest", "共享回测引擎", "Backtester / evaluate_all_groups", "process",
  "使用 raw/qfq 行情、执行价格政策、公司行为与实物分配，产生 EvaluationReport 和 PortfolioTrace。",
  "src/backtest/engine.py|Backtester;src/backtest/engine.py|evaluate_all_groups;src/backtest/execution.py|FillPricePolicy;src/backtest/in_kind.py|build_in_kind_schedule",
  "此次没有运行回测，不声明全量标的验收。")
n("features", "季度基本面与估值特征", "QuarterlyPricingDatasetBuilder", "process",
  "同时读取 PIT 市场和财报仓，按评价日 as_of 选财报；资本成本与估值路由为策略上下文和独立筛选脚本提供特征。",
  "src/fundamental_embedding/dataset.py|QuarterlyPricingDatasetBuilder;src/fundamental_embedding/capital_cost.py|estimate_robust_beta;src/fundamental_embedding/dcf_entry_calibration.py|1016;src/strategy/capm_dcf_value_context.py|392;src/fundamental_embedding/valuation_router.py|route_valuation_model;src/strategy/justified_pb_value_context.py|58",
  "库调用，不是单独的常驻后台服务；不能用最新财报替换历史时点资料。")
n("research_runner", "固定策略研究任务", "ResearchRunner.prepare / run", "control",
  "准备标的和基准 PIT bundles，冻结策略、参数和代码，构造 Docker 命令运行共享回测 worker。",
  "src/interactive/assistant/research.py|ResearchRunner;src/interactive/assistant/research.py|prepare;src/interactive/assistant/research.py|docker_command",
  "研究输出 formal_acceptance=False；不同于正式全量策略验收。")
n("research_docker", "离线回测容器", "research_worker / Dockerfile", "process",
  "ResearchRunner 使用 --network=none 和 --read-only；容器 worker 的 run_registered 选择策略并调用 evaluate_all_groups。镜像由 docker/feishu-research 定义。",
  "src/interactive/assistant/research_worker.py|run_registered;src/interactive/assistant/research.py|docker_command;docker/feishu-research/Dockerfile",
  "此次未构建或启动镜像；Dockerfile 不证明本机/生产镜像已安装。")
n("research_output", "研究回测输出", "report.json / nav.csv", "store",
  "worker 写报告 JSON 和净值 CSV，记录其研究任务范围与非正式验收属性。",
  "src/interactive/assistant/research_worker.py|416;src/interactive/assistant/research_worker.py|438",
  "本次未执行新研究，也未验证旧产物可重放。")
n("search", "历史策略与参数契约", "search config / artifacts / workflow", "boundary",
  "保留参数配置、历史策略产物读取和显式手工 walk-forward。current_strategy 研究分支可读 latest_strategy.yaml 及其产物。",
  "src/search/__init__.py;src/search/artifacts.py|load_latest_strategy_run;src/search/workflow.py;src/search/config.py|load_market_optimizer_config",
  "旧 optimizer 实现和命令 API 已退役；这里不做参数搜索或自动发布。", "data/optimizer/latest_strategy.yaml（显式读取路径；内容未核验）")
n("experiment", "本地 Ke 诊断实验", "prepare / replay", "boundary",
  "ke_local_trial 用固定规则准备与重放，调用 Backtester.simulate；ke_curve_render 生成回报曲线。",
  "src/experiments/ke_local_trial.py|prepare;src/experiments/ke_local_trial.py|replay;src/experiments/ke_curve_render.py|generate_return_curve_png",
  "不搜索、不激活、不发送；缺失历史估值保持不可用，不构成正式策略晋级验收。")
n("profiles", "标的画像与类型", "InstrumentAuditService", "process",
  "公司/基金/REIT 分类和画像审计；日报读取最近已完成画像作为展示上下文，PIT provider 另有自己的历史契约。",
  "src/instruments/audit.py|InstrumentAuditService;src/instruments/classifier.py|classify_instrument;src/instruments/models.py",
  "当前画像仅供报告展示，不向历史回测注入最新成分/财报。")
n("financial", "显式财务提取入口", "financial_pipeline.py", "control",
  "CLI 提供财务 extract/context/summary 工作流；fundamental_data 负责披露契约、验证、财务 CSV、summary 与 freeze/hash 产物。",
  "scripts/financial_pipeline.py|main;src/fundamental_data/api_pipeline.py|run;src/fundamental_data/history.py|assemble_history;src/fundamental_data/v2_schema.py",
  "与 daily/brief 分开。Codex native transport 仅显式选用时参与；本次没有付费调用或提取。", "输出根由 CLI 参数指定")
n("pipeline", "多阶段研究流水线", "Pipeline / run_research", "process",
  "SourceService 经 discovery、evidence、summaries、peer、research 到 delivery；host 驱动冻结研究运行，Store 记录任务、产物和文件哈希。",
  "src/research_pipeline/engine.py|Pipeline;src/research_pipeline/engine.py|run_research;src/research_pipeline/host.py|supervise;src/research_pipeline/cli.py|main",
  "paid=False 时 run_research 只返回计划；与日常报告及固定策略回测是不同入口。")
n("research_store", "研究运行账本", "ResearchSpec / Store", "store",
  "持久化研究 spec、状态与产物登记，保留各阶段输出。",
  "src/research_pipeline/store.py|Store;src/research_pipeline/models.py|ResearchSpec",
  "本次未读取研究账本或重放历史模型。", "缺省 data/fundamental_data/shared_research/research.sqlite3；根可配置")
n("workspace", "研究工作区", "ResearchWorkspace / investigate", "process",
  "以受控工具读取/搜索材料，保存、执行和选择模型；investigate 使用 ConversationHarness 驱动对话。",
  "src/research_pipeline/investigation.py|ResearchWorkspace;src/research_pipeline/investigation.py|investigate",
  "模型执行必须经过 ModelSandbox；宿主不直接执行生成的模型 Python。")
n("model_sandbox", "研究模型离线沙箱", "ModelSandbox", "process",
  "使用 Docker --network none、--read-only 执行模型文件，不自动 pull 镜像。",
  "src/research_pipeline/model_sandbox.py|ModelSandbox",
  "与固定策略回测容器是不同调用入口；本次未确认沙箱镜像或执行结果。")
n("harness", "共享对话 Harness", "ConversationHarness", "process",
  "Python host 持有工具与模型调用，ConversationHarness 约束调用生命周期并与 Node Pi bridge 协调。",
  "src/agent_runtime/harness.py|ConversationHarness;src/agent_runtime/contracts.py;src/interactive/assistant/harness.py",
  "assistant 封装与研究工作区复用共享实现；Node bridge 不是业务工具的权限主体。")
n("pi", "Node Pi 桥", "bridge.mjs / shared-runtime.mjs", "process",
  "Node bridge 通过 framing 协议与 Python host 交换对话、模型和工具请求；Python harness 使用精简环境启动它。",
  "tools/feishu-pi/bridge.mjs;tools/feishu-pi/shared-runtime.mjs;tools/feishu-pi/framing.mjs",
  "需要 Node 及相应包；本次只读取源码，没有启动 Pi 或发送模型请求。")
n("gateway", "模型授权与调用账本", "GatewayLedger / ModelExecutor", "store",
  "网关登记授权、预算保留、请求身份、捕获路径与结果；research ModelExecutor 使用共享执行器和 transport 完成单次调用。",
  "src/model_gateway/ledger.py|GatewayLedger;src/model_gateway/transport.py|perform;src/research_pipeline/runtime.py|ModelExecutor",
  "账本请求身份与 provider 实际返回分开；此次未请求模型或验证余额。", "<authority_root>/models.sqlite3；captured artifacts 由调用链指定")
n("request_policy", "来源请求策略", "RequestPolicy / AuthorityHTTP", "control",
  "共享策略账本管理来源请求等待与阻断，AuthorityHTTP 和材料生产在绑定 Authority 下执行。",
  "src/task_runtime/request_policy.py|RequestPolicy;src/data_hub/http.py|AuthorityHTTP",
  "这是请求策略和执行库边界，不等同公告业务 admission。", "<authority_root>/requests.sqlite3")
n("retired", "当前源码边界", "残留目录 ≠ 现役模块", "boundary",
  "当前 git 跟踪源文件中没有 src/health_server、src/alerting、src/fundamental_quant 或 src/search/solvers Python 实现。工作目录可保留缓存目录。",
  "src/search/__init__.py;src/core/runtime_service.py|run;src/core/schedule_manager.py",
  "目录存在不作为运行证据；旧 HTTP/optimizer 不画成现役服务。此结论按本次文件清单，不追溯历史。")


def edge(a, b, label, control=False):
    label = {"daily / brief": "报告任务", "_trigger_context": "触发路由",
             "submit_report": "提交报告", "run_registered": "调用回测",
             "investigate": "研究调用", "PDF bytes": "PDF附件",
             "价值策略上下文": "策略特征", "as_of 财报": "时点财报"}.get(label, label)
    return dict(a=a, b=b, label=label, control=control)


VIEWS = []


def view(key, title, eyebrow, description, rows, edges, note):
    VIEWS.append(dict(id=key, title=title, eyebrow=eyebrow, description=description,
                      rows=[dict(label=label, nodes=nodes.split()) for label, nodes in rows],
                      edges=[edge(*e) for e in edges], note=note))


view("overview", "端到端全景", "01 / SYSTEM CONTEXT",
     "报告生产、自动触发和部署控制分层展开。策略/研究是独立入口，点击节点查看实际调用边界。",
     [("数据与报告", "sources fetch session notifier"),
      ("自动化与执行", "bots trigger jobs report"),
      ("生命周期与独立分析", "deploy runtime executor strategy")],
     [("sources","fetch","来源数据"),("fetch","session","装配会话"),("session","notifier","报告输入"),
      ("bots","trigger","规则工具",True),("trigger","jobs","daily / brief",True),("jobs","report","worker",True),
      ("report","notifier","渠道分发"),("deploy","runtime","部署装配",True),("runtime","executor","启动 / 管理",True),
      ("executor","jobs","调度报告",True)],
     "通知包含 Email/PDF、飞书和 TG（详见报告视图）。普通触发与分类公告是独立运行链。策略节点为独立分析入口，没有画入报告必经链。")
view("storage", "数据与存储", "02 / DATA & STORAGE",
     "按写入者与读者区分 CSV、缓存、时点数据和 SQLite。所有位置是代码默认或配置表达式。",
     [("行情与材料", "fetch csv cache materials"),
      ("历史时点", "backfill pit_market pit_fin catalog"),
      ("持久账本", "executor runtime_db authority research_store"),
      ("业务产物与测试边界", "archive worker_files portfolio fixtures")],
     [("fetch","csv","缓存 / 导出"),("backfill","pit_market","市场包"),("backfill","pit_fin","披露财报"),
      ("executor","runtime_db","应用绑定"),("authority","materials","按 scope 定位",True),
      ("materials","catalog","文件索引")],
     "Session 是进程内对象。应用 runtime DB 与 Authority 的 execution/requests/models DB 分别展示；没有读取任何生产数据库、持仓或邮件内容。")
view("reports", "报告生产链", "03 / REPORT PRODUCTION",
     "Session 提供数据，事件构建与展示政策被各渠道复用；PDF 只画在已确认的邮件附件链。",
     [("入队与准备", "cli jobs report session"),
      ("数据 / 事件 / 投递选择", "quotes builders notifier trigger_delivery"),
      ("渠道及邮件附件", "pdf email chat archive")],
     [("cli","jobs","提交",True),("jobs","report","子进程",True),("report","session","创建 / 填充"),
      ("quotes","session","冻结报价"),("session","builders","输入投影"),("builders","notifier","共享展示"),
      ("report","notifier","调用分发",True),("notifier","trigger_delivery","_trigger_context",True),
      ("notifier","email","普通邮件",True),("notifier","chat","普通聊天渠道",True),
      ("pdf","email","PDF bytes"),("email","archive","本地副本")],
     "图中的 builders→notifier 表示通知器各渠道共享展示依赖，不表示 manager 先生成唯一通用正文。数据就绪与渠道回执最终投影到 worker 结果。")
view("triggers", "普通触发器", "04 / MANAGED TRIGGERS",
     "价格、日期、通用事件和公开分红规则经过事实读取与 evaluator，落账后进入完整报告执行器。",
     [("规则控制", "bots rule_tools rules trigger_store"),
      ("时钟与事实", "trigger facts evaluator jobs"),
      ("事件专用语义", "snapshots next_dividend lifecycle report")],
     [("bots","rule_tools","认证消息",True),("rule_tools","rules","归一化"),("rules","trigger_store","保存规则"),
      ("trigger","facts","刷新 / 读取",True),("facts","evaluator","事实与时钟"),("evaluator","trigger_store","occurrence"),
      ("trigger_store","jobs","claim / 提交",True),("jobs","report","执行",True),
      ("snapshots","facts","已准备快照"),("next_dividend","evaluator","派息目标"),("lifecycle","evaluator","日期边缘")],
     "TriggerRuntime 负责评估和报告动作汇组；报告完成后 reconcile 更新 action 状态。dividend.next_payment 仅 once + daily；optimize 是拒绝执行的保留值。")
view("announcements", "分类公告链", "05 / ANNOUNCEMENT.CLASSIFIED",
     "独立的 planner → collection → admission → store → release → report executor 链，不经过普通 TriggerEvaluator。",
     [("计划与采集", "ann_rule planner collection admission"),
      ("持久化与释放", "ann_store release ann_submit jobs"),
      ("运行时与外部来源", "ann_runtime ann_slots sources report")],
     [("ann_rule","planner","规则 / 身份"),("planner","collection","查询计划"),("collection","admission","文档 / 匹配"),
      ("admission","ann_store","原子变更提案"),("ann_store","release","冻结批次"),("release","ann_submit","payload / ID"),
      ("ann_submit","jobs","submit_report",True),("jobs","report","daily / brief",True),
      ("ann_runtime","ann_slots","slot job",True),("ann_slots","collection","run_slot",True),("sources","collection","公告状态")],
     "折返箭头连接 admission 与 store。run_slot 先提交旧到期 release，再采集并处理新批次。相同 DB 文件中的公告表与普通规则表相互独立。")
view("deployment", "运行时与部署", "06 / RUNTIME & DEPLOYMENT",
     "部署脚本提供服务定义；RuntimeService 管理执行器、Bot 和触发器，本地文件承载状态与发布身份。",
     [("部署与入口", "deploy systemd cli runtime"),
      ("生命周期组件", "scheduler executor bots trigger"),
      ("公告与事实记录", "ann_runtime heartbeat build settings")],
     [("deploy","systemd","生成服务",True),("systemd","cli","--service",True),("cli","runtime","构造宿主",True),
      ("runtime","trigger","条件装配",True),("runtime","bots","启动接收",True),
      ("runtime","executor","启动队列",True),("runtime","scheduler","非报告任务",True),
      ("runtime","ann_runtime","独立开关",True),("runtime","heartbeat","状态写入"),
      ("deploy","build","发布清单"),("settings","runtime","配置",True)],
     "TriggerRuntime：register_reports 且 Feishu Bot 存在。AnnouncementRuntime：独立 trigger_enabled。未执行部署或远程检查，图不声称生产正在运行此 HEAD。")
view("analysis", "策略与历史分析", "07 / STRATEGY & POINT-IN-TIME",
     "固定策略研究、历史时点特征和本地实验分开呈现；没有现役自动优化调度节点。",
     [("研究入口与执行", "research_runner research_docker backtest research_output"),
      ("策略依赖", "search strategy features profiles"),
      ("历史资料与边界", "experiment pit_market pit_fin retired")],
     [("research_runner","research_docker","冻结输入",True),("research_docker","backtest","run_registered",True),
      ("backtest","research_output","报告 / NAV"),("search","strategy","显式策略指针"),
      ("strategy","backtest","TradePlan"),("features","strategy","价值策略上下文"),
      ("pit_market","features","时点价格"),("pit_fin","features","as_of 财报"),
      ("experiment","backtest","固定规则 replay",True)],
     "策略和数据准备不代表已激活。ResearchRunner 输出 formal_acceptance=False；未执行回测、优化或全标的验收。profiles 是当前展示画像，未接到历史特征输入。")
view("research", "研究与共享平台", "08 / RESEARCH & SHARED LIBRARIES",
     "显式财务提取、多阶段模型研究、共享 Agent / 模型 / 材料库各自有入口与账本。",
     [("显式业务入口", "financial pipeline workspace model_sandbox"),
      ("模型与会话", "research_store gateway harness pi"),
      ("共享支撑", "materials request_policy authority executor")],
     [("pipeline","workspace","investigate",True),("workspace","model_sandbox","模型执行",True),
      ("pipeline","research_store","状态 / 产物"),("pipeline","gateway","模型调用",True),
      ("workspace","harness","对话工具",True),("harness","pi","帧协议",True),
      ("materials","request_policy","来源策略",True),("authority","gateway","模型账本路径",True),
      ("authority","executor","共享任务路径",True),("materials","pipeline","证据材料")],
     "财务 CLI 与研究流水线并列，图不推断前者是后者必经步骤。模型 Docker 与固定策略 Docker 入口不同。共享执行库可实例化于不同 Authority；本次没有模型、网络或容器执行。")


def main():
    tracked = subprocess.check_output(["git", "-c", "core.quotepath=false", "ls-files"], cwd=ROOT, text=True, encoding="utf-8").splitlines()
    refs = {r["path"]: r for node in NODES.values() for r in node["refs"]}
    groups = {}
    for path in tracked:
        if path.startswith(("src/", "scripts/", "tools/", "docker/", "tests/", ".github/", "hooks/")) or path in {"main.py", "ci_cd_deploy.py", "pyproject.toml", "requirements.txt"}:
            parts = path.split("/")
            group = "/".join(parts[:2]) if parts[0] in {"src", "tools", "docker"} and len(parts)>2 else parts[0]
            groups.setdefault(group, []).append(path)
    inventory = [dict(group=g, count=len(paths), anchored=sum(p in refs for p in paths), files=paths)
                 for g, paths in sorted(groups.items())]
    for v in VIEWS:
        ids = [i for row in v["rows"] for i in row["nodes"]]
        assert len(ids) == len(set(ids)), v["id"]
        for i in ids:
            assert i in NODES, i
        for e in v["edges"]:
            assert e["a"] in ids and e["b"] in ids, e
    used = {i for v in VIEWS for r in v["rows"] for i in r["nodes"]}
    assert used == set(NODES), sorted(set(NODES)-used)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    branch = subprocess.check_output(["git", "branch", "--show-current"], cwd=ROOT, text=True).strip()
    data = dict(nodes=NODES, views=VIEWS, inventory=inventory, commit=commit, branch=branch,
                audited="2026-12-11", uniqueFiles=len(refs),
                counts=dict(nodes=len(NODES), appearances=sum(len(r["nodes"]) for v in VIEWS for r in v["rows"]),
                            edges=sum(len(v["edges"]) for v in VIEWS),
                            sourceFiles=sum(p.startswith("src/") for p in tracked),
                            inventoryFiles=sum(g["count"] for g in inventory)))
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    template = (OUT / "atlas.template.html").read_text(encoding="utf-8")
    (OUT / "current-state.html").write_text(template.replace("__ATLAS_DATA__", payload), encoding="utf-8", newline="\n")
    (OUT / "source-evidence.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps({"commit":commit, "referenced_files":len(refs), **data["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
