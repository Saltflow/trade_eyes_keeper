# TEK 维护说明

## 2026-12-15 · 盘前换日与分红详情

- 当腾讯 A 股或港股快照已换到当天、交易所还未开盘时，报告按交易日历核对同一证券最近两个完整交易日的未复权日线。只展示上一完整交易日的开高低收并保留收盘时间。集合竞价的价格、成交量和时间不混入昨收，开盘后不沿用昨收。
- 若参考价不等于实际收盘，只有沪深基金除息日、币种、唯一分红记录和每份现金差额全部相符才允许换算核对。未确认时保留行情缺口。触发器仍使用自己的实时行情校验。
- 新交所分红详情直连遇到 DNS 或连接中断时可重新申请一次，沿用原截止时间、取消信号及主机限速。已返回响应、证书或代理失败时不重试。

## 2026-12-15 · 估值、公告原文与验收证据

- TEK 兼容 1.7.3 的行情回执。成功时逐项比对原件中的行情说明，失败时只将已知来源及状态码带入飞书。保留 1.7.2 及更早快照的原契约。自定义假设按模型指纹核对，当前配套修订为 `408b93cfd20e7317`。后台预算 600 秒，前台仍等 10 秒。
- XBorder 负责估值。收盘日和月线使用腾讯普通行情接口，复权历史继续单独核验。境内 ETF 的指数观察日须和报价日一致。收入同比只在既定 730 日分子窗口及上年同日比较期内选择，窗外异常记录保留排除原因。当前比较期内的无效值仍会拦截。
- SGX 盘前零开高低且零成交的快照只在昨收与官方历史收盘价、证券及交易日收盘时间逐项匹配时还原昨收。保留历史来源时间，禁止盘中沿用。全池验收单列当日盘中日线，同时要求前一个完整交易日的数据存在。
- 新加坡 REIT 从 [REIT-TIREMENT](https://www.reit-tirement.com/) 读取单独标注的 P/NAV，核对代码、币种、报价日和每单位净资产，不计算企业 PE、PB 或 ROE。来源过期时留空。只读公告目录遇到连接中断时在同一截止时间内重连一次。公告原文在 GET 断连、响应长度不符或 PDF 尾部缺失时按原有预算重新申请，每次都执行主机限速。完整下载前不登记原件，不拼接残片。拒绝访问、限流和证书错误不自动重试。
- 全池估值同时核对原版 Markdown、快照身份、图文 PDF、页脚和引擎指纹。单独测试飞书任务时须验证后台完成回告、归档和预览，不能把预览当作外发回执。

## 2026-12-15 · 全池功能验收

- 在服务器候选副本运行 `python3 -B -u scripts/accept_tek.py`。额外受影响的估值证券用可重复的 `--symbol` 加入，不能用参数缩减监控池。逐项门槛和凭据见[发布与运行核对](../deployment.md)。单测、少量样本、历史邮件或退出码单独均不能确认成功。
- 逐只检查日报、简报、行情交易日、触发事实与公告原文。沪市 REIT 查上交所 REITS_BULLETIN，普通基金沿用基金目录。SEC EDGAR 的正式 HTML 报表沿用文档大小预算，普通网页保留原上限。不同源可同时下载，进程内 PDFium 调用互斥。
- A/H 股票复权日线整段不可得时，报告爬虫另取同一证券的普通日线，禁止与复权数据拼接。腾讯国际单条快照保留来源交易日，不能满足历史验收。分红事件读取传入当前配置，覆盖不全或解析失败要体现在日报数据就绪状态。
- Pi 桥按 UTF-8 片段累计输入字节数并保留换行字节预算，避免超长输入反复扫描引发超时。完整执行 Node 协议和 Python 子进程集成用例。
- 执行记录在 `data/deployment/acceptance/`。要分别报告真实数据覆盖、规则判断、渲染、外部投递和服务运行状态。闭市阻止旧价触发只能证明保护有效。估值只调用目标服务器的原生 XBorder，在隔离目录读写。不得通过放松时点检查、跳过失败标的或替换真实回执来获得通过标记。

## 2026-12-14 · 共用 A/H 行情

- A/H 证券映射、腾讯日月线、东方财富日线与月末汇总、收盘日历和报价校验统一维护在 `src/ah_quotes`。TEK 日报继续按原实时源顺序取价，独立研究仍由 XBorder 运行。两边各自存储缓存，不互读账户和凭据。
- 更新共用代码后，在 TEK 根目录运行 `python scripts/sync_ah_quotes.py ../dsh-plugins/packages/xborder --write` 更新 XBorder 随包源码。去掉 `--write` 仅校验。两边分别运行测试、打包、发布。XBorder 单独安装时需要新版 `engine/requirements.txt` 中的交易日历依赖。
- 回归覆盖收盘前后、错证券、错币种、过期报价、换源和比较缺失。上线前分别用没有 Yahoo 缓存、只有过期 Yahoo 缓存的环境跑电能实业与海油 A/H，核对主估值、同行、披露和证据清单。定时任务、估值公式和固定汇率不变。
- 手动同步工具也识别上述两个行情端点，只接收校验通过且在原有效期内的公开回执。数据源健康测试按交易所日历查最近收盘记录，周末和假日不再按自然日差误报。

## 2026-12-14 · 接收 XBorder 控股公司估值

- TEK 增加 XBorder 1.7.2 股票模型指纹 `9222c0baaacdbd7f`。旧版本保留精确匹配，已保存的自定义假设不跨指纹重放。替换引擎前先核对 `export-capabilities`，切换后按新版本重算。
- XBorder 在导出时区分控股业务模型 `holding` 与永续折现方式 `perpetual`。本地用电能实业和自定义油价的中国海油校验导出回执、原件和假设，财务代理仍受 TEK 原有准入限制。
- 组合试算、约束优化及港股股本变动解析均在 XBorder。TEK 不读取个人组合文件，不据此触发交易或改动监控线。

## 2026-12-14 · 三季报公告覆盖与日报核账

- 有截止时间的公告查询按巨潮、上交所、港交所、SEC、新交所分组并行。同源仍串行，保留原限速和取消信号。含三季报的慢任务使用一个慢刷新周期（300 秒），不改变生产采集时刻。港交所和 SEC 的代码目录仅在本轮复用。
- 新交所当前空窗实际返回成功业务码、计数 0 和列表字段显式 null。仅在两份成功响应相符时接受，缺字段、正计数空表、业务错误仍告警。网易合并披露的未审计财务业绩和股息公告算一件，单独股息及会议通知不算。
- 美股三季报按 SEC submissions 受理时刻换算上海日期，查询向前多读一个美国自然日。按 CIK、申报编号、表格、提交日和报告期末对照 Company Facts 的财年和财季。缺失或冲突保留为未覆盖。日常公告展示仍使用申报日。
- 线上核查读取 triggers.refresh 的 source_checks 和 announcement_coverage。手动复核可提交同一任务，使用 source_recheck=true、全部当前慢依赖和对应快照键。前后校验依赖，单独记录结果，不启动价格评估、不替换定时样本、不补发。复核通过只表示该次查询完整。
- 3 号规则自 10 月 31 日生效。按历史监控池、上海日期和原 day_offsets 对照事件键及 daily 回执。合并日报按运行编号去重，另核验投递状态。晚于最后采集的披露仍可能错过当日，次日再次覆盖前一天。未获授权时不改采集时刻或发送历史报告。

## 2026-12-14 · 美股普通股的服务器取数

- 服务器对字母代码的美股普通股向 XBorder export 传入 XBORDER_US_CLOSED_SESSION，绑定单一证券与最近已收盘的纽约交易日。TEK 不算估值。基金和 BRK-B 等特殊股类保持原入口，未验证证券类型时停止。
- 美股来源策略由 XBorder 执行。SEC 名单、submissions、Nasdaq Trader 目录交叉确认普通股，10-K 的资产及净利润核对美元单位，最新 10-K 或 10-Q 的 DEI 封面股数用于每股分母。腾讯证券原始日线必须精确命中交易日和交易所，报价币种必须为 USD。证据冲突、过期或缺失均拒绝出价，不把盘中价当收盘价。
- 1.7.2 的股票模型指纹覆盖 caveats.py。核对 be2fe58、c385907 与本次修订，计算模块无变更，仅增加港股和美股来源披露。按 Git 归档字节分别核验三版指纹，保存的自定义油价假设须与运行时和发布原件的模型版本完全相同，不做版本迁移。
- US_CLOSE 明示替代来源、报价日与限制。不使用未复权行情拼接历史倍数或全收益，未取到行业名单时不生成自动同业比较。首页提示财务代理增速假设。回归范围包括动态识别、内置标的、币种及股数冲突、报告币种与数据缺口。

## 2026-12-14 · 估值后的 PDF 追问

- 查询同会话、同发起人 24 小时内已成功发布且未取消的普通快照。简单 PDF 追问复用匹配的原件。裸代码仅前导零不同却跨市场时先澄清。明确市场后才进入对应路径，不能把六位深市代码自动转换为港股。渲染超过前台等待时间时，在当前对话预算内继续等预览，附件投递仍用独立确认和回执。
- 报告读取、预览和发送确认按快照发布时点复核原件、哈希、归属和引擎指纹，保留 24 小时有效期。读取原件不依赖后续被覆盖的行情缓存。当前估值、价格线和触发器仍执行当前交易日校验。PDF 保留港交所股本日期、来源及局限，取证明细 JSON 只保留于原件。
- 验收重放 15:58 的 000006 原句与明确的港股 00006 PDF 请求，检查无二次估值、预览对应原快照、未确认无文件投递。跨收盘后核对交易用途仍拒绝旧报价。

## 2026-12-14 · 估值回传和港股证据

- 13:31 的 00006 请求约 12.75 秒后因 Yahoo chart HTTP 403 退出，超过 10 秒前台等待时间。原有运维告警与提问者的回传分开验收。只在已认证的 `get` 返回排队或运行时登记 `valuation_followups`，按 job 等待全部子任务及原对话结束。心跳独立于执行序号扫描，在同一事务写入 `execution_health_outbox` 的 `valuation:<job>` 事件和排队标记。撤销、同步完成、历史任务和 status 查询不会新增事件。
- 发送时按原消息重新读取 chat、sender，复算 scope，复核白名单，只读 status。明确失败按原有队列策略重试，未知回执不盲重发。验收须核对该事件的飞书回执和最终正文，不能用运维事件、任务成功或测试计数代替。
- 配套 XBorder 港股取数必须在目标引擎生效。TEK 只传日历截止日，保持来源、价格、财报、股数观察日、快照指纹及可比性校验。验收需在服务器执行完整 export、read_package 和真实私聊投递。原始 13:31 失败保留，补算使用新任务号，不能改写旧回执。

## 2026-12-14 · 午间报价、SGX 历史与 SEC 公告

- 当日 12:37 的历史日报有 20 个报价缺口。沪深 16 个标的的腾讯快照源时间在 12:05，SGX 四只沿用了 11:00 采集的 10:59 快照。核查报价必须同时看交易所时段、源时间、实际采集时间和缓存有效期。
- 只有腾讯沪深与 SGX 官网在各自当日午休中发布的快照，可以在当次午休内按延迟采样展示。保留带时区源时间，并注明发布时间不代表成交时间。不得外推到下午复市、其他市场来源或实时触发。上午时段的报价仍按距午休开始最多 20 分钟判断。复核依据为当日线上源记录与[上交所交易时段](https://english.sse.com.cn/start/trading/schedule/)和[新交所交易时段](https://www.sgx.com/securities/trading)。
- 港股行情在同一腾讯请求里获取 `r_hk` 和 `hk`。复市后普通源仍可能停留于上午。按代码、源时间、完整且一致的价格字段过滤后，选时间最新的一整条，时间相同优先实时流。保留普通源的延迟标识。实时行情调用方共享此策略，触发器原有时间和条件判断不变。
- SGX 行情按原来的批次边界和官网声明的两分钟延迟取较短的缓存时间，旧缓存还需核对实际抓取时间。保留历史行情日缓存与失败退避。XND.SI、XUS.SI 的一年历史在 2026-10-13 首个有效价格前各有 7 条全零占位记录。只剔除开头开高低收、前收、量额均为数字零的记录，日期留在 `omitted_leading_zero_dates`。全空、序列中间异常或最新报价不合法均不能通过。
- SEC 的 DEF 14A 与其修订表单将会议日记为 `meeting_date`，披露日仍取 filingDate。参见[伯克希尔股东大会委托书](https://www.sec.gov/Archives/edgar/data/1067983/000119312526106253/d882687ddef14a.htm)和[英伟达股东大会委托书](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000036/nvda-20260512.htm)。财报期晚于披露日的校验不变。
- 日报对明确的公告采集失败或覆盖不全记录 `announcement_issues`，与报价问题和投递回执分开显示。旧接口的 `selection_only` 仅表示有筛选结果，不证明覆盖完整。运维通知只列汇总数量和渠道状态，不附持仓、收件人或上游错误正文。

## 2026-12-14 · 派息日报漏报核对

- `triggers.refresh` 对规则依赖的三季报公告、公开派息和分红状态日历，分别保存可用性、行数、缺口数和可识别的预算耗尽原因。任一来源不完整时记录 `partial`，其余可用证据照常交给评估器。有效空结果与无法读取分开。用 `/tek 自检 规则编号` 读取当前会话的相关来源和动作回执。
- 运行健康检查按来源合并持续故障，部分覆盖恶化为不可用时再次告警。缺失结构化回执的异常任务仍走通用告警。告警仅发送到原配置运维路由，不展示具体规则、标的、收件人或上游错误原文。
- 对通知时间前已存在的无条件公开派息日报规则，读取最近报告中的日历和已保存的目标，按监控池和时区匹配。当日到期并超过一次采集任务的最大执行时间（沿用 600 秒）后，核对当前规则版本、事件、动作、日报任务的关联。缺少任务进入健康告警。检查只读，不凭历史快照补发。没有已知计划时只判断来源可用性，无法证明是否漏掉某次派息。
- 线上验收应逐项查证应发规则与日期、采集回执、动作和任务关联、最终状态、各配置渠道回执。入队只证明任务已创建。未送达、回执未知、跳过或仅部分渠道成功都要单独说明。一次性规则不能靠重复执行或手工修改已触发标志来验证。

## 2026-12-14 · 分红规则采集

- 09:50 采集包含三季报和公开派息日，串行执行时耗时 122.4 秒，超出共享的 120 秒采集预算，公开派息日仍在等待数据。带时限的查询现将派息日历和公告并行读取，共用取消信号和截止时间，最后由调用方合并。规则判定、收件人和发送机制保持不变。
- `tests/triggers/test_dividend_fact_adapter.py` 覆盖公告超时且派息日历可用的场景。服务器使用独立进程和 40 秒测试窗口复核，公告覆盖未知，派息日历部分可用，选中 12 月 14 日的 09999，未写规则或发送消息。该修改与线上问答版本分开提交。

## 2026-12-14 · 分红查询

- 首次线上提问只取了 341 条快照记录的第一页。不可从分页正文、历史行情或等待中的触发器推断无派息。新增 `data_read` 的 `dividend:upcoming`，支持追加五、六位代码，按需刷新已有公开日历。原始 `dividend:public` 保留分页及只读快照行为，附带分页前的近期事件汇总。
- 日期查询复用 `dividend_lifecycle.targets` 在完整记录上选取公开事件。按会话单轮缓存，记录来源与覆盖，来源失败时标注待复核。飞书自然语言只读分支不写规则。回归见 `tests/interactive/test_dividend_calendar.py` 和 `tests/interactive/test_assistant_business_data.py`。

## 2026-12-14 · TEK 报告和助手

- [报告投递表](../guide/report_delivery.md)区分附件、正文和平台回执。去除流程用语只针对 XBorder 研报，日报与简报改邮件排版并保留原字段。
- [飞书私聊命令](../guide/tek_agent.md)由 `feishu_handler` 校验后直接分发。信号自检读取同版本动作与最新诊断。心跳只显示汇总。[耗时记录](../guide/agent_latency.md)与会话终态一起提交，外部发送前后仍有独立的持久化边界。
- `valuation/research_watch.py` 使用现有执行器，不新增常驻进程。本机 dsh 安装未发现独立 Superagent 源码，参考其 `@deepseek-ai/dsh-schedule` 的固定间隔和漏轮合并机制。授权、基线、事件去重、预算与发送状态在 TEK 管理，计算只交给 XBorder。私聊通配符不自动授权后台任务。
- 回归用例见 `tests/valuation/test_research_watch.py`、`tests/triggers/test_signal_check.py`、`tests/interactive/test_assistant_latency.py` 和 `tests/notification/test_report_delivery.py`。勿用真实订阅或群发作为部署探针。

## 2026-12-13 · 项目职责收拢

以[线上功能审计与验收](../development/tek_feature_audit_20261213.md)为运行基线。发布前生产版本 `38b200a5`，本地变更起点 `2487d199`。下方 Pi 各阶段为历史实现记录，当前使用服务器原生 XBorder。后续发布请按[部署指南](../deployment.md)重新核对。

- TEK 维护行情、公告、披露时点、持仓、参考账户、日报、简报、受管规则、Bot 和投递证据。报告使用完整监控池。采集时刻与投递时刻分开核对。
- 删除策略、回测、参数优化及旧投研执行链。命令解析、工具注册、规则动作和旧提案重放都需要拒绝这些入口。旧调度识别只用于迁移和防止冲突。
- `src/core/reference_config.py` 兼容原有账户与基期配置。`src/data/` 保留公司行为、现金、实物分派及数据校验。`src/instruments/audit.py` 只读取已生成的画像。历史资料只读，不能据此生成新的估值结论。
- 2026-12-14 按用户决定删除旧 TEK 研究链，撤销迁入 XBorder 的研究副本。仅使用原生 XBorder 1.7.2，行情资料可手动同步。详见[使用说明](../guide/xborder_feishu.md)。
- 保留 [XBorder 客户端](../design/pi_xborder_agent.md) 的按需查询、报告、假设和挂线。未启用时不注册估值工具。无合格快照时不得推算价格。挂线写入和报告发送各需单独确认。
- 维护时重点运行 `tests/test_scope_boundary.py`、`tests/test_import_smoke.py`、`tests/test_reference_config.py`、`tests/triggers/test_core.py`、`tests/interactive/test_trigger_tools.py`、`tests/interactive/test_assistant_valuation.py` 与 `tests/validation/`。核对 `src/interactive/assistant/knowledge.py` 的文档白名单和实际路径。

## 资料与历史

[时点数据口径](point_in_time_data.md)与[公告规则](../guide/announcements.md)适用于监控维护。旧版长日志、研究试验、部署快照和架构图可在 Git 历史中按提交查阅，包括本文件在 `2487d199` 的版本。历史状态不能代替当前主机检查。

## 2026-12-14 · 飞书深度研报与路线图

- [路线图](../roadmap.md)记录报告整理、渠道可达性、邮件美化、Agent 智能化及 XBorder 组合与行业覆盖规划。
- 图文研报按已校验的 XBorder 正文结构排版，图表复用同一快照的点位，年度 ROE 取原文表格的连续年度。仅使用静态文本和本地图片。页脚改用标的代码与页码，Linux PDF 元数据绑定快照，后台保留摘要校验与投递回执。
- 股票与基金图文版使用 `illustrated=true`。原件、历史重发、单独确认和权限边界保持不变。详细用法见[飞书指南](../guide/xborder_feishu.md)。

## 2026-12-14 · 原生研究

- 生产已发布 `4988efcc`。510300、601318 和 00883 均在生产执行队列完成三情景查询与原版报告读取，另已核对飞书私聊测试卡片回执。下文各阶段的“本地未发布”描述对应开发当日。
- XBorder 官方 1.7.2 Git 包的油气模型指纹为 8a6f6e655d1ef04d，按版本和完整能力声明校验，禁止旧配方换模型执行。
- valuation_report 支持只读分页和股票原版 Markdown。Linux PDF 通过隔离 WeasyPrint 子进程离线排版，核验页脚与嵌入字体。飞书报告与挂线仍独立确认。
- 服务器独立运行。对上游 403 明示不可刷新，手动传入的公开响应保留原始日期与哈希。未安装常驻桌面程序。

## XBorder 接口实现记录

### Pi 基金估值 P8（2026-12-13，本地未发布）

- TEK 允许 XBorder 1.7.2（`be2fe58`）。股票仍用 `export/1`，BRK.B 接受 1.7.1 或 1.7.2 的 `reference/1`，油价配方版本约束不变。未安装新版引擎。实际运行取决于配置的 Python 和 engine，旧引擎收到基金查询会返回 `unsupported`。
- `valuation_get` 示例为 `{"op":"get","product":"reit","symbols":["508091"]}` 和 `{"op":"get","product":"etf","symbols":["159655","510300","515180"]}`。一次请求只查同类，默认 stock。异步任务沿用 status/cancel。读取 `data.items[].fund`，保留快照的单位、报价时间、资料日期、模型、评级、参考标记、限制、来源及原件摘要。查询的 `scenarios` 和 `hurdles` 分别筛选情景名和已发布门槛率，未发布的利率返回 `fund_rate_unsupported`。两者不组合成新的估值，报告始终读取完整快照。
- `docs/design/xborder_export_v3.schema.json` 固定上游 1.7.2 原版。其 8 条路由是 508091、C38U.SI、159655.SZ、VOO、520650.SS、520550.SS、588510.SS、G3B.SI。510300、510500、512810、515180 实际沿用 `xborder.export/1` 的 etf 分支，TEK 保留原 schema，并从已验证的原件提取质量和每档门槛。未生成股票字段或改写上游包。
- `fund.scenarios` 和 `fund.hurdles` 均为 price/rate 点。`discount_only` 只改变折现率。`scenario_grid` 保留原始九点表，三档取各情景的 buy 点，门槛取基准行。`fixed_base` 的经营情景和固定基准门槛分别读取，TEK 不计算折现值。参考估值保留 reference=true 及原始拒算条件。报价按最近闭市交易日检查，资料日可早于报价日。
- 518660 仅有官方净值参考，返回 `unsupported/not_valued`，无快照。指数模型按上游 `providers/etf.py` 和 `fund_coverage.py` 核验连续 7 个完整年度及每年最少 60 个交易日，缺年、样本不足、模型停算或无估值不补价。其他模型按各自的持仓、分派或生命周期契约核验。数值要求随引擎升级复核。
- `valuation_report` 使用 `{"op":"prepare","snapshot_id":"…"}`。预览列出三档、门槛口径和限制，附件仅为同快照、同 SHA-256 的 XBorder Markdown，不重算。保留原会话确认、查找和历史重发流程。基金 `trigger_supported=false`，即使套用股票请求也返回 `unsupported/fund_trigger_unsupported`，不签发确认令牌。
- `tests/valuation/funds/*.json.gz` 封存 2026-12-13 的 12 份真实估值导出与 1 份黄金参考导出。解压后为 receipt 和 files，后者按文件名保存 UTF-8 原文及原换行。回放见 `tests/valuation/test_funds.py`。实机验收覆盖 12 只基金的查询、缓存复读、预览、附件逐字节核对和挂线拒绝，以及黄金拒估、601318 和 BRK.B 股票查询。外发仅测模拟传输。

### Pi 参考估值 P7（2026-12-13，本地未发布）

- TEK 的普通股票导出接受 1.5.1、1.6.0、1.7.1。独立参考契约仅接入 XBorder 1.7.1 的 BRK.B（规范代码 BRK-B，USD/股）。油价配方仍按 P4 原版能力与模型指纹核验。未更换已安装的引擎。
- 契约副本见 `docs/design/xborder_reference_v1.schema.json`，对应 XBorder `8d93324`。成功回执含 `status=ok`、`schema=xborder.reference/1`、`reference=true`。信封的标记是 `quality.reference`。核验原件、摘要、报价交易日和来源证据后发布。独立原件使用 `as_of`、`reference_policy` 和 `quality.sources`，未声明的 `generated_at` 与 `model_version` 留空。
- `valuation_get` 请求示例 `{"op":"get","symbols":["BRK.B"]}`。返回 `value_kind=reference`、完整 `quality` 及每档 `price/rate/basis`。本次 R15 集团股东回报法给出 B 级参考估值、非完整内在价值。按 P7 约定仅接受原始折现率悲观 9%、基准 7%、乐观 5%，变更需先复核导出契约。每个价格只对应其自身的折现率。请求悲观和基准同为 7% 时须澄清，坚持同率需要其他模型。禁止推算其他档价或填入股票买价、回报率矩阵。
- `valuation_report` 使用原有 `prepare`、确认、历史与重发流程。参考报告展示报价、三档、限制及拒算条件，仅附验过 SHA-256 的原版 `report.md`，不生成股票图表、HTML 或 PDF。
- `valuation_trigger_preview` 沿用 `stock_price`。普通股票使用 `hurdle`，参考估值每档独立传 `rate`。例如 `{"action":"create","kind":"stock_price","lines":[{"snapshot_id":"…","scenarios":["low"],"rate":0.09},{"snapshot_id":"…","scenarios":["base"],"rate":0.07}]}`。价格只能取自原快照，规则冻结 `condition.scenario/rate`、`snapshot_ref.quality` 和原文路径。默认一次、90 天、完整 brief，须在原会话另行确认。实时行情未知不会命中。确认与命中摘要保留 B 级限制。

### Pi 油价命中估值 P5（2026-12-13，本地未发布）

- 仅监控港股 00883（XBorder 规范代码 `0883.HK`，HKD）。例如“等 Brent 跌到 50 美元/桶再用默认模型估值 00883”。方向不明、上涨或公司实现油价须澄清。工具仍为 `valuation_trigger_preview` 与后续独立的 `确认估值规则 <令牌>`。默认一次、90 天、完整 brief，可明确选择 daily。股价线及普通规则不能写油价条件。
- 请求示例 `{"action":"create","kind":"oil_price","oil":{"symbol":"00883","benchmark":"Brent","series_id":"brent","op":"lte","value":50,"unit":"USD/bbl","on_hit":"default_model"}}`。WTI 使用 `WTI` 和 `wti`。固定配方须先让同一用户在原会话用 P4 `prepare_profile` 单独保存公司实现油价，再传 `"on_hit":"fixed_profile","profile_id":"…"`。阈值与公司假设独立，默认模型不接受外部价覆盖。创建时已满足须先提示，确认时从未满足变为满足须重览。
- `src/data/oil_prices.py` 仅采 Yahoo Finance chart 的 NYM 近月连续期货 BZ=F / CL=F，按供应商序列换月，非现货或指定交割月。BZ=F 元数据可能不含合约月份，不能据此推导具体月份。使用 `regularMarketPrice` 与 `regularMarketTime`，不使用日线或前收兜底。交易时段取 Yahoo 的 regular，时区 America/New_York。按 [Yahoo NYMEX 延迟说明](https://help.yahoo.com/kb/finance/article-exchanges-data-delays-sln2310.html) 30 分钟加 TEK 普通实时行情容差 120 秒，默认最大年龄 1920 秒。此为 P5 接入策略，`oil_prices.max_age_seconds` 可调，预览展示并冻结，源延迟变化时须复核。超过窗口、未来、缺失、换月不明均 unknown，序列口径或频率改变暂停。周末可预览陈旧值并等待新鲜样本。预览和确认各按需读一次，无生效依赖时后台零采集。
- 复用 TriggerRuntime 计时器及现有时段，区间模式每 30 秒。独立 `triggers.oil` 只读有效且未消费的 `commodities.<series_id>.last` 依赖。有效命中在同一事务保存油价、occurrence 和 fired_once。只有该动作等待，`claim_pending` 排除 waiting。按 occurrence 唯一提交 `valuation.export --refresh`，不共享手动任务，配方重新核验作用域、哈希、版本和实际生效证据。报告按终态释放，原有质量检查及渠道校验不变。估值失败、报告阻断或结果未知保留回执，不自动重算或重发。原会话 `trigger_manage get` 查命中与报告回执，`valuation_get status` 查估值任务。
- 离线回归 `tests/valuation/test_oil.py` 和 `tests/interactive/test_assistant_valuation.py`。行情来源与原响应 SHA-256 见 `tests/valuation/oil/yahoo.json`。2026-12-13 实读的最新报价均为 12 月 11 日 UTC，按陈旧处理。2020-03-04 / 05 的 Brent 日线收盘值仅供受控时钟回放，配合独立的 2026 年 P4 固定包核验命中与完整监控池排版，不能解释为当年的历史估值。未观察自然命中，未实投。上线前须另核实目标环境持续可用性、供应商使用及分发许可。

### Pi 固定实现油价 P4b（2026-12-13，本地未发布）

- `valuation_assumption` 继承 P1 开关、研究权限和本条飞书原文校验。参数见 `src/valuation/valuation_assumption.json`。例如“现在按公司实现油价 50 USD/bbl 试算 00883 估值”。只接受一个 `realized_oil_price_usd_bbl` 绝对价格，覆盖显式预测期 low/base/high。含糊的油价、外部基准、部分情景和未来触发不执行试算。原文和认证会话由宿主提供。
- `prepare_profile` 只运行已安装引擎的 `export-capabilities` 并保存配方。新表 `valuation_profiles` 按 scope 和 message 唯一，保留原文、请求编号、配方原件与摘要、能力和模型版本。返回的 profile_id 不代表已适用或生效。宿主只在 `evaluate` 中提交估值任务，轮到执行时再次核验能力，生成包外临时文件，调用 `python -m xborder export <symbol> --json … --out … --profile …`。任务状态和取消沿用 `valuation_get`。配方与默认任务分开，默认 latest 排除配方快照。
- 1.5.1、1.6.0 无配方继续消费 v1。带配方仅接收 1.6.0、能力版本 1、模型 oil_gas / f4b0c06a44113ed7。两份官方 Schema 见 `docs/design/xborder_profile_v1.schema.json` 和 `docs/design/xborder_export_v2.schema.json`，规范化与摘要见 `src/valuation/profiles.py`。升级先复核官方 export-profile-v2.md、能力清单与下列等式，再更改允许版本。
- `profile_audit.py` 按 1.6.0 的 export_profile、drivers、oil_reserves 和 workbench 只读验算。默认价格取披露样本 P20、中位数、P80。逐期从目标价除以最新披露锚核对系数，按特别收益金原表（65 美元/桶起点及各档速算扣除数）、收入敞口、税后利润、补库支出对照现金流。价格相对误差上限 1e-14 与生产端一致，逐期每股现值加总与总额折现后除股数按 P4a 的 1e-12 核对。等式只决定证据能否通过，不修改生产端的价格、现金流或参数。失败不发布快照、不回退默认。模型拒估保留 unvalued。核验后的逐期记录、profile_id/hash、模型版本及回执随快照保留。报告标题、假设、残余期说明和审计页标示配方。
- 离线回归 `tests/valuation/test_profiles.py` 使用官方 P4a 的 00883 默认与 50 缩减样本，删去无关资料和本机路径后重算受影响的摘要。真实验收另设 `TEK_P4B_PACKAGE`、`TEK_P4B_PYTHON`、`TEK_P4B_CACHE` 为官方包、解释器和有效同源缓存的绝对路径，运行 `tests/interactive/test_assistant_valuation.py::test_official_00883`。测试复制缓存并使用真实 Pi 桥、队列和引擎，模型回复与会话为测试输入。核对默认、50、默认缓存命中及独立会话重算默认，保留三套原件和 evidence.json。无油价规则、对外投递或自动部署。
- 2026-12-13 本机实测，报价日 2026-12-11。默认、50、再次默认的 18 条来源 URL 和内容摘要一致。2026-12-12 至 2032-12-31 每个情景 7 期，50 / 66.47 = 0.7522190461862495，现金桥比较价 86.32 USD/bbl。按 7% 档，悲观、基准、乐观的默认值依次为 20.5597、30.7071、37.2875 HKD/股，固定 50 后为 13.7937、18.7588、19.8187 HKD/股。再次默认恢复原路径。按各期现金流、剩余储量逐年开采、净现金、股数与汇率独立核对三次计算的 5%、7%、9% 共 27 个价格，最大相对误差小于 5e-16。以上仅为输入与输出对照。

### Pi 单股估值报告 P3（2026-12-13，本地未发布）

- 沿用 P1 开关、研究权限和原飞书会话。工具参数见 `src/valuation/valuation_report.json`。用 `prepare(snapshot_id, include_html=false)` 生成草稿，`find(symbol)` 查本会话本人历史，`resend_preview(report_id, include_html=false)` 绑定原日期和原附件。异步任务用 `valuation_get` 的 status 查询，渲染可 cancel。确认后的投递不允许用 cancel 撤回。
- 宿主成功展示摘要、可用缩略图和附件清单后激活 15 分钟一次性令牌，凭同一用户在原会话的后续独立原文“确认发送估值报告 <令牌>”处理 `confirm_send`。令牌只存摘要。事务绑定确认消息及投递任务，重放查询原回执。手动投递只走飞书应用 IM，逐件核对消息编号。上传中、失败、部分成功及送达未知不得当作全部送达。普通受管日报、简报及其全渠道规则不变。
- `valuation.render` 与 P1 共用估值队列。直接消费 P1 校验通过的三件套字节，首发确认重验快照，历史重发仅核对归档。HTML 无外链资源，PNG 和 PDF 均在本地生成。运行需要系统中文字体（微软雅黑、Noto Sans CJK 或文泉驿）、Pillow、pypdf 以及支持 CSS @page 页脚的 Chromium。Windows 可用已安装的 Playwright Chromium headless shell 或 Edge。Linux 需由宿主提供可用的 Chromium 和中文字体。缺失或 PDF 校验失败保留原快照，拒绝发布报告。
- 私有目录 `valuation/reports/<report_id>/` 保存 view.json、manifest.json、report.html、report.pdf 及实际存在的 PNG。数据库使用 valuation_reports、valuation_report_tokens、valuation_report_receipts。按设计 §4.2 从归档完成计 90 天，到期立即拒绝访问，在后续生成或查询时清理。原快照另按收包时间计龄，保留规则、提案或命中引用的证据。外部渠道已经收到的副本不受本地清理控制。
- 601318.SS 回放核对 P1 原包、模型指纹、十面板、三档矩阵及五图。该包没有有效同行或可加总的保险分部，展示缺项及基准分红路径。Windows 本地检查 390 × 844 首屏及 8 页 PDF 的中文、快照页脚和跨页来源表。Pi 使用实际 Node 桥与固定模型响应，投递使用模拟飞书 HTTP 回执，未实投或部署。

### Pi 静态估值价格线 P2（2026-12-13，本地未发布）

- 沿用 P1 开关，要求同时具备研究和受管触发器权限。用 `valuation_trigger_preview` 预览整组，`kind=stock_price` 的每项只接受快照编号、情景数组和十进制年率。支持 create、replace、renew、pause、resume、remove。只读查询沿用 `trigger_manage.list/get`。普通管理工具不能修改估值子规则。
- 宿主核验并展示原版预览，成功后激活 15 分钟。仅原用户在原会话另发独立原文“确认估值规则 <令牌>”可提交。`valuation_trigger_confirm` 仅接受 confirmation_token。入口、队列及提案库保留摘要，重放返回原回执。若确认时行情新转为满足、受众或规则版本变化，需重新预览。
- 设计 §2.3、§3.3 确认的默认设置为每线 once、90 天、全渠道完整 brief，可选择 daily 或 edge。edge 默认冷却 86400 秒，覆盖范围沿用现有受管规则。冷却内重入只记抑制，持续满足不补发。到期暂停，续期保留已消费的一次规则，明确替换才能重置。采样使用现行轮询或 three_daily，不能保证捕获两次采样期间的触价。
- `valuation_proposals`、`valuation_groups`、`valuation_lines` 与原触发器、状态、命中和待执行动作同库。新建、续期和替换按身份重验 P1 原件、版本、时效、口径及报价币原值。运行时只比较同证券、同币种的未复权最新成交价与冻结阈值，不依赖引擎。缺价、过时、未来、停牌或错币记未知，保留前次有效真假。收到拆并股、单位变化、输入撤销等不可比证据时暂停。现行腾讯行情不保证提供公司行动标记。
- 同一采样按用户、会话、受众摘要及报告种类合并，独立事件关联同一报告 run_id。工作进程复核绑定后由邮件、飞书、Telegram 在完整报告顶部显示 `_trigger_context.valuation_hits`。池外证券只出现在摘要，不更改监控池。渠道失败或未知保留原回执，不重新消费、不自动全量重发。
- Windows 隔离回放核对了本机 1.5.1 原件。601318.SS 的 2026-12-11 报价快照在 7% 下悲观为 81.61820130527218 CNY，基准为 154.5181729824904 CNY。用快照中的 54.98 作固定测试输入，两条线分别登记命中，合并一个 brief。用 12 月 1 日本地报告档案验证 26 行布局，报价均有缺口，仅验证渲染。BRK-B 因股本口径未通过而拒估，预览返回 `threshold_unusable`。回放未启动新估值、未实投、未验证生产自然命中或 Linux。

### Pi 按需股票估值 P1（2026-12-13，本地未发布）

- `interactive.feishu.assistant.valuation` 默认关闭。启用需同时开启助手，在该项下由宿主配置 `enabled: true`、固定解释器绝对路径 `python`、含 `xborder/` 和 `requirements.txt` 的绝对目录 `engine`。引擎环境须独立满足 1.5.1 依赖。宿主须保留 `docs/design/xborder_export_v1.schema.json` 和 `src/valuation/*.json`。不在生产配置中写入开发机路径。
- 现有研究权限或全权限助手注册 `valuation_get`。只接受认证消息中的明确代码，`BRKB` 须澄清。主体和原会话共同限定查询、状态、取消以及快照复用。情景和十进制年率仅筛选原件，明确刷新才传 `--refresh`。该入口无触发器创建、渠道发送、假设或商品任务。
- 依据设计 §6（Q16、Q24），宿主受理预算 3 秒，工具前台最多等 10 秒，单标的执行预算 300 秒。原消息累计最多 5 只，独立 valuation 队列共享现有 SQLite 租约，最多并行 2 个。受理从工具调用计时，模型、Pi 冷启动和渠道延迟另计。取消解除本请求的订阅，最后一位订阅者撤销才终止计算。
- `valuation_jobs → valuation_items → execution_runs → valuation_snapshots` 关联消息、任务和发布证据。包位于助手库同级 `valuation/<snapshot_id>/`，来源缓存独立。摘要、股类、币种、交易日、来源、股数依据和情景核验通过后登记收包时刻。复用区间为 UTC 的 [收包时刻, 收包时刻 + 24 小时)，命中不续期。重启未知状态只核验已登记的快照，不自动重算。
- Windows 实测指定安装包 1.5.1 与 Node 24 Pi 桥。模型回复使用固定输入，未接生产渠道。601318.SS 通过快照读取，BRK-B 因股本证据不足返回 `unvalued`。回归样本 `tests/valuation/fixtures` 从 601318 本机原件裁剪，保留报价精度，来源和报告节选后重算摘要。未验证 Linux 生产运行。
