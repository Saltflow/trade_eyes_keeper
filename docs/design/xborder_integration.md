# trade_eyes ↔ XBorder 只读整合设计

导出字段、分型和可取性以 [XBorder 1.4 导出契约](xborder_export_v1.md)、[JSON Schema](xborder_export_v1.schema.json) 和[真实样例](fixtures/xborder_export/) 为准。第 6 节列的是拟议能力，1.4 的 ETF 没有可用 IRR，只有基准情景执行区间分类。日级准入仍见本文第 5.1 节。

状态：契约与阶段草案，未实现、未部署、未创建生产规则。核对日期：2026-12-12。本轮仅更新设计，不执行安装。

## 1. 目标与边界

### 已确认决策

- **首批同时包含 C 日报 overlay 与 B 触发器事实**，以 A 只读快照、D 身份映射为共同基础，即 A+B+C+D；实现按第 7 节分阶段验收，不将任何一项降为后续可选交付。用户/规则仍须显式启用使用。
- **部署形态确定为生产 Linux 运行 XBorder engine**。桌面同步和独立 sidecar 仅保留为对比方案，不作为首批默认或自动回退。
- **首批覆盖全部三类产品：普通股票、A 股 ETF、公募 REIT**。使用三个独立适配器；股票 bundle、ETF 指数口径、REIT 有限期现金流分别验证，不能套用统一字段或假定三者现金流相同。全部产品类别纳入交付不等于每个标的必有可用估值，缺资料仍如实拒绝。
- **日级研究快照**：按证券所属交易所交易日消费，默认一个交易日有效，具体边界见第 5.1 节；过期不出数值、不由该事实触发，不宣传为盘中实时研究。

E（数据层共享）仍在重复请求或数据漂移已有实测证据后评估，不属于首批四阶段交付。

研究/估值/画像/资产负债表与搜参能力的 roadmap 由独立 XBorder 仓库承接。本次清理不证明旧待办已逐项迁移或验收，也不删除 trade_eyes 中仍存在的研究、数据与手动入口。两库不合并；trade_eyes 消费研究结果，不重建估值模型，不自动改策略、持仓或交易，不恢复已退役的优化/晋升流程。

整合不增加另一套提醒服务。用户创建规则后，仍由现有受管触发器执行完整 `daily` / `brief` 报告，并使用配置中已启用的通知渠道；`optimize` 仅预留，不执行，没有 `reminder` 动作。

## 2. 已核对的现状

首次源码核对基线为 trade_eyes `6a0526c8d91d8355de4d9e790c1cecd7dab6ca16`；本轮本机 HEAD 为 `137532906cbbccf0df102a80e051355106eafda4`。`E:\CodeBases\dsh-xborder` HEAD 仍为 `5f3bc5b2fb4ed1bb0cddf2f1e6b5ee6e0c3edb63`，其 `package.json` 为 `dsh-xborder` 1.4.0；本轮补核缓存环境、ETF 与 REIT 字段及依赖。未检查远端运行状态，不能把源码支持或任务提供的部署背景写成此次生产验收。

### 2.1 XBorder：独立研究生产者

- DSH 插件 Host + Client，包内 Python engine；另有 Codex 工作台。CLI 的 `report <company> --out <Markdown路径> --json <JSON路径>` 输出研究报告和结构化结果；`identity` 提供证券/发行人信息，`recalculate` 对固定配方重算。CLI 必须在可导入包内 `engine/xborder` 的运行环境中使用，不依赖 trade_eyes 的 Python 包。
- 股票及 ETF 通常走 `cli._bundle_json`，含 `schema_version: 2`、`engine_version`、`generated_at`、`target`、`valuations`、`hurdles`、`cache_manifest`、`valuation_basis`、`model_failure`、`workbench` 等。包版本、engine 版本、JSON schema 和模型指纹是不同维度，不可相互替代。
- `valuations.<scenario>` 中有 `buy_price_quote`、`hurdle_prices_quote`、`current_irr`、`zone`、`price_currency`、`financial_currency`、`cash_flow_basis` 和 `terminal_mode`。`hurdle_prices` 是财报币种口径，不能直接与行情比价；报价币种字段和 CNY 比较字段也不可混用。
- REIT 在 `cmd_report` 中单独分支，返回有限期现金流 payload；当前估值 schema 包含 `reit-valuation-3`，不是股票 bundle。ETF 走指数资料；有限储量及其他模型也有不同终值含义。“7 年三情景”不是所有产品都适用的统一现金流期限。
- A/H、US、显式 `.SI`、日本内置池、A 股 ETF、公募 REIT 各有覆盖边界。日本不支持任意代码识别；身份可识别不等于资料齐全或模型可估值。当前 README 明确不默认搜索年报/中报/季报、不调用文本模型抽取，不能把旧调查建模 Agent 的能力假定为已存在接口。
- Host 路由 `/xborder/research` 接收研究请求，内部运行 CLI 后整理 JSON、Markdown 和图表；另有 `/xborder/auth`、`/xborder/recalculate`、`/xborder/cached`。Host 返回包装对象，不能当作原始 bundle 读取。认证 cookie 有效期 5 分钟，用作 bootstrap/CSRF；代码还允许经校验的同源浏览器请求，真正用户身份边界在 DSH 宿主。它不是可直接暴露给生产服务的机器认证 API。
- DSH/Codex 包装入口默认缓存为 `~/.cache/xborder-research`；直接运行 engine 时，`config.py` 使用 `XBORDER_CACHE_DIR`，未设置则落在 engine 项目下的 `data/cache`。生产必须显式设置隔离的绝对路径。README 的行情 15 分钟、财报 1 天是生产者取数缓存策略，不等于已冻结日级研究产物的消费 TTL。缓存回退可携带 `stale` / `refresh_failed`；缓存索引“有效”及进程返回 0 均不证明可用于触发器。

### 2.2 trade_eyes：监控、报告与事实消费者

- 受管触发器通过共享执行器、SQLite 状态与持久 occurrence/action 记录运行；事实采集与纯三值条件求值分离。`FactValue` 已有 `value/status/as_of/observed_at/source/error/security/path`。
- `trigger_manage` 支持规则管理及字段目录；创建时校验目录中的字段。当前 `VALUATION_FIELDS` 只有 `pe_ratio` / `pb_ratio`，没有 XBorder 命名空间，不能今天就用本文草案字段创建规则。
- 现有日报行情入口有独立的报价质量与就绪校验；XBorder 结果不能替代该行情快照或绕过报告门禁。触发原因与研究摘要可以随完整报告呈现，但不是另一条发送捷径。
- `data_hub` 管理来源资料与请求，`AuthorityRef` 明确资料和执行/请求/模型状态归属；PIT 财务历史要求真实披露日期并使用当时原始价格。两库没有因此自动共享数据库、缓存或授权。

### 2.3 证据与可用性限制

| 核对对象 | 当前依据 |
| --- | --- |
| XBorder CLI、字段、时钟 | 外部仓库 `engine/xborder/cli.py`、`models.py`；`ReportBundle.generated_at` 是 `date`，`target.as_of` 来自股数口径，不能当作通用行情时刻 |
| 身份、缓存、产品分支 | 外部仓库 `identity.py`、`config.py`、`cache.py`、`providers/etf.py`、`reit_valuation.py`、`reit_math.py`、`reit_metrics.py`、`model_versions.py` 及 README |
| Host 及认证 | 外部仓库 `index.js` 的路由、`AUTH_TTL_MS` 与授权检查 |
| 已有真实 JSON | 本仓库未跟踪产物 `xborder_01088_HK_20261126_research.json`：schema 2、engine 1.2.1；只核对字段与双币种形状，不作为 1.4.0 全产品样本或当前行情证据 |
| 触发器与管理 | [facts](../../src/triggers/facts.py)、[catalog](../../src/triggers/catalog.py)、[evaluator](../../src/triggers/evaluator.py)、[runtime](../../src/triggers/runtime.py)、[trigger_tools](../../src/interactive/assistant/trigger_tools.py) |
| 报告与数据边界 | [report_quotes](../../src/core/report_quotes.py)、[report_context](../../src/triggers/report_context.py)、[PIT](../../src/instruments/point_in_time.py)、[AuthorityRef](../../src/shared_contracts/authority.py) |

上述源码路径是事实依据，不是文件级实施清单。读取旧 JSON 不会刷新它；源 manifest 当时的 `stale: false` 不能直接证明当前可用，必须核验生产准入回执和日级消费有效期。现有资料尚不足以证明三类产品的独立适配均已验收；三类都必须在首批补齐真实样本回放。

## 3. 上下文图

下图为已确定的目标部署与数据流，不代表已上线。实线为首批目标链路，虚线仅为后置 E；Linux engine、日级快照存储、三个适配器及 overlay 均待实施。

```mermaid
flowchart LR
    User[用户]
    subgraph XB[生产 Linux 独立研究运行边界]
        Schedule[日级快照任务与交易所日历]
        Engine[固定版本 XBorder engine / 独立虚拟环境]
        Cache[独立研究缓存]
        Result[Markdown 与产品分型 JSON]
        Schedule --> Engine
        Engine <--> Cache
        Engine --> Result
        Result --> Snap[日级不可变快照存储 / envelope / identity]
        Snap --> Stock[股票 bundle 适配器]
        Snap --> ETF[A 股 ETF 指数适配器]
        Snap --> REIT[公募 REIT 有限期现金流适配器]
    end
    subgraph TE[trade_eyes 监控与报告]
        Manage[trigger_manage 用户规则]
        Typed[分型研究视图 / 依赖 / 日级 freshness]
        Facts[B 事实目录与三值求值]
        Overlay[C 显式启用的日报 overlay]
        Reports[完整 daily / brief worker]
        Channels[HTML 邮件 / PDF / 飞书 / Telegram]
        Data[Authority / PIT / market / dividend]
        Manage --> Facts
        Data --> Facts
        Typed --> Facts
        Typed --> Overlay
        Facts --> Reports
        Overlay --> Reports
        Reports --> Channels
    end
    User --> Manage
    User --> Overlay
    Stock --> Typed
    ETF --> Typed
    REIT --> Typed
    Mapping[D 发行人与上市证券映射] --> Snap
    Data -. E 经授权的数据出口 .-> Engine
    Result -. E fundamentals 与 peers 候选 .-> Data
```

## 4. 整合选项 A–F

已选路线为首批 **A+B+C+D**，F 采用**生产 Linux engine**；股票、ETF、REIT 适配器分别交付并共同进入首批验收。E 继续证据驱动后置。下述其他部署形态仅供比较，不是待重新选择的首批路线。

### A. 只读快照契约

**接口/契约：** 接收 Linux CLI 原始 JSON 与关联 Markdown；以产品类型和原始 schema 分派给股票、ETF、REIT 三个独立适配器，外加 integration envelope（见第 5 节）。原始产物不可变，消费端不访问生产者活动缓存，不从 Markdown 或 UI 文案抽取数值。首批三类产品必须全部适配；单标的缺口保留状态和原因，不以缩减产品类别代替适配验收。

**优点：** 研究和报告故障隔离，可离线重放，版本、来源和参数可追溯，不需要服务端长期持有 DSH cookie。

**代价：** 需要快照交换、完整性校验、保留策略与版本适配；跨机复制还需独立授权通道。

**风险：** 半文件、旧快照乱序覆盖、新外壳包装旧数据、模型版本变化、用户手工配方混入默认结果。通过成套原子发布、内容摘要、明确配方身份与源时钟校验处理；哈希只能证明完整性，不能证明发送者身份。

**适用阶段：** 第一阶段；所有后续选项的共同输入边界。

### B. 触发器事实适配

**接口/契约：** 将已通过 A/D 校验的快照映射为独立 `xborder` 事实目录；用户经 `trigger_manage` 显式创建/修改规则，选择证券、情景、hurdle 和有效期。具体字段见第 6 节。导入快照本身不会创建规则。

**优点：** 复用现有规则所有者、权限、三值求值、去重和报告投递，不重建调度/提醒系统。

**代价：** 需要新目录及依赖采集合同、状态解释、预览和回放验收；现有通用字段发现不足以证明新命名空间已可用。

**风险：** 陈旧 IRR/zone 冒充当前判断、A/H 混价、未知状态在否定条件下误命中、刷新造成重复通知。关键缺失、过期或不支持输出 `unknown`，仅最终条件为真才执行；保留现有 occurrence 语义，不把每次文件同步当作新事件。

**适用阶段：** A/D 验收后的受控试用；不要求报告 worker 同步运行研究，也不在条件求值时触发联网或模型调用。

### C. 日报 overlay

**接口/契约：** 在原有完整日报中显式启用研究段落/链接，按第 6.1 节分产品展示价格、回报及现金流含义，附基准交易日、模型/配方版本、有效状态与原文引用。四端指 HTML/邮件正文、PDF、飞书、Telegram，使用同一分型研究视图；分页/截断可以不同，数值、单位、日期、失效状态和引用必须一致。简报沿用其显式展示设置。一次报告固定使用同一 snapshot_id，不在排版中途更换版本。

**优点：** 保持主报告可用，读者能对照研究依据和报告行情，撤回只需关闭 overlay。

**代价：** 需要报告格式、链接权限和三情景展示规则；本机绝对路径不能作为跨渠道收件人的可访问链接。

**风险：** 把研究价格当实时行情、把模型判断变成策略指令、旧报告链接失效。两种报价分别标注日期/币种；overlay 缺失时显示不可用原因，不用 0 填充；不修改排序、策略或持仓。主报告仍执行自身就绪门禁。

**适用阶段：** 与 B 同属首批，按第 7 节先完成事实链路，再完成四端展示验收；不能将任一项推迟到下一批。过期数值默认不展示，仅显示状态/历史链接；是否允许显式标注的历史数值由用户决定，历史展示永不恢复触发资格。

### D. 身份与 A/H 映射共享

**接口/契约：** 版本化映射记录 `issuer_id`、所选 `listing_id`、交易所、股类、报价币种、财报币种、xborder ticker、trade_eyes symbol、有效日期、来源及确认状态。优先使用 XBorder `identity` 的发行人/上市证券关系，再与本仓库受监控证券核对，不假设 report JSON 已完整包含 identity 输出。

**优点：** 发行人资料可复用，上市证券仍独立定价；避免重复研究同一发行人时丢失所选股类。

**代价：** 需要别名治理、公司行为更新与冲突确认。XBorder 会规范化 `.SH`/`.SS` 与港股前导零，而 trade_eyes facts 会将点转换为连字符；这是不同的编码合同。

**风险：** 同名公司误合并、代码改名、ADR/股类混淆、A 股模型价格用于 H 股。issuer 相同不足以授权价格复用；交易所、币种、每股口径均须一致。歧义或缺映射阻断该证券，不能凭名称猜测。

**适用阶段：** 与 A 同期提供最小显式映射；以后再扩展为共享身份服务，不要求一开始共享数据库。

### E. 数据层共享

**接口/契约：** trade_eyes → XBorder：经授权的 PIT 财务、market、dividend 只读数据集，保留披露/修订/观察日期、raw/qfq/总回报口径、币种、金额倍率、每股与税前/税后定义、来源摘要；XBorder → trade_eyes：fundamentals/peers 候选，附原始来源、代理/推导标记、模型依赖、缺失状态和使用许可。

**优点：** 有机会减少重复请求、统一源证据、定位两库差异。

**代价：** 字段语义与授权治理远多于复制缓存；应先量测相同请求、缓存命中、差异金额/日期及原因，再决定共享哪些数据类别。

**风险：** 研究推导值污染来源事实、后见修订覆盖 PIT、重复扣税/分红、资料许可超出用途、双向循环引用。派生研究结果单独命名空间存储，不能覆写官方历史；没有可信披露时间的值不得进入 PIT 历史回测。记录上游 lineage，禁止同一派生值循环回灌。各自 authority、队列、预算和活动 SQLite 保持独立，不同步活动数据库。

**适用阶段：** 后期、证据驱动；不以本次删除 roadmap 为理由启动数据库合并或重复实现研究能力。

### F. 部署形态

已确定采用生产 Linux engine，通过 A 的交换契约接入；部署形态确认不等于本轮安装授权，以下仅设计，未执行安装、服务启动或服务器验证。

| 形态 | 接口/数据契约 | 优点 | 代价 | 风险 | 适用阶段 |
| --- | --- | --- | --- | --- | --- |
| 生产 Linux 运行 engine（已选） | 独立进程按日级任务生成不可变快照；Python/依赖/模型版本固定，缓存与工作目录隔离 | 少一次跨机传输，便于固定生成节奏 | Linux 依赖、网络/来源可达性、容量和日志验收 | 抢占报告资源、来源访问失败；不得在报告主线程同步研究 | 阶段 1 隔离准备与样本生产，阶段 4 启用生产定时任务 |
| 独立 sidecar/研究服务 | 独立研究任务身份与认证、结果引用及状态；交付同一 envelope | 故障、依赖与资源隔离，便于单独升级 | 服务治理、认证、预算/并发与网络维护成本 | 远程超时、未知提交状态导致重复任务；不能用 DSH cookie 充当服务凭据 | 持续刷新且独立容量有实际需求时 |
| 桌面 DSH 生成后同步 | 用户研究操作产出快照，通过授权通道发布成套文件 | 可作人工研究参考 | 同步、去重、权限与快照交接 | 桌面离线、日期过期、手工配方误用；收件端不能访问本机链接 | 非首批部署方案，不自动替代 Linux 产物 |

#### Linux engine 部署边界（设计）

| 项目 | 设计约束 |
| --- | --- |
| 安装与版本 | 运维选定只读版本目录，例如 `/opt/xborder/releases/<release-id>`；release-id 绑定仓库 commit、包/engine/schema/模型指纹与依赖清单。候选版本与活动版本分离，升级不原地覆盖，回滚仍执行快照版本与有效期检查 |
| 虚拟环境 | 每个 release 独立 venv，使用满足项目要求的 Python 3.10+；通过 engine 工作目录或明确模块搜索路径加载包，不污染 trade_eyes 环境。不需要 DSH、Node 或浏览器 Host 来生成 CLI 日级产物 |
| 依赖与网络 | 按 `engine/requirements.txt` 固定已验收的精确依赖版本及制品摘要；现有范围约束不是锁文件。ETF 需要 pandas/openpyxl，REIT/PDF 路径需相关解析依赖；Linux 时区数据库须可用。目标机逐源核验 SEC、行情/指数、SG/披露等所需网络、DNS/TLS、限流及失败行为；不能用开发机可达替代 |
| 缓存 | 服务环境显式注入 `XBORDER_CACHE_DIR`，建议 `/var/lib/xborder/cache`；独立服务账户拥有写权限，不放入 release，不借用 trade_eyes 缓存。直接 engine 缺此变量会落入包下 `data/cache`，部署检查必须阻断该配置缺口 |
| 数据与产物 | 建议 `/var/lib/xborder/snapshots` 为日级不可变快照区，临时工作区与发布区分离；CLI 的 `--out` 和 `--json` 必须显式指向工作区，校验后发布，不能依赖包内默认 reports 目录。trade_eyes 仅有读取发布产物的权限。目录为设计候选，最终绝对路径由运维确认；不复制或共享活动 SQLite |
| SEC contact | 经服务环境/受限环境文件注入 `XBORDER_SEC_CONTACT`，遵循现有单行 ASCII 校验；不用示例联系人，不写入源码、报告或日志。未配置时 SEC 相关生产取数标记缺配置，不冒称已具备该来源条件 |
| 任务与失败隔离 | 单一调度归属，按交易所日历和受监控证券集合生成；独立进程/资源预算、并发与超时约束。报告 worker 与触发求值不等待研究；一个产品/标的失败不阻塞其他合格快照。失败不发布半成品、不重置旧快照寿命，不自动启动重型模型或付费研究 |
| 日志与磁盘 | 记录 job/run、证券/产品、基准交易日、版本、来源状态、耗时、退出结果及 snapshot_id；脱敏并轮转。缓存、临时文件、快照、日志分别配置保留期/容量及空间告警；保留仍被规则/报告回执引用的证据，清理不能删除活动引用；磁盘不足拒绝新发布并报错，不破坏已发布文件 |
| 上线与恢复 | 阶段 1 只准备隔离安装/候选环境和手工样本，不接日报/触发器、不启用定时生产；阶段 4 才部署集成、启用定时任务和验证真实渠道。停用研究任务不停止已有监控/报告服务，过期产物保持不可用 |

## 5. 快照交换契约草案

下列 envelope 是拟议接口，不是现有 CLI 字段；原始 JSON 不改名、不抹去错误。未知 major/schema/product 拒绝数值消费，保留诊断；同 schema 下新增字段只能在语义兼容时忽略。

| 字段组 | 必要语义 |
| --- | --- |
| 版本 | `integration_schema_version`、原始 `schema_version`、`producer_package_version`、`engine_version`、`model_version`/指纹、`adapter_version`；缺模型身份时不推测兼容 |
| 身份/用途 | `issuer_id`、`listing_id`、`trade_eyes_symbol`、`instrument_type`、`mapping_version`、发布者与可见范围；证券解析必须唯一 |
| 产物 | `snapshot_id`、原始 JSON/Markdown 的摘要及引用、源文件摘要、`recipe_id`/参数摘要、情景集合；用户调整与默认研究是不同配方 |
| 时钟 | `snapshot_trading_date`、`exchange`、`calendar_id/version`、`exchange_timezone`；原始 `generated_at` 及精度，包装层精确 `generation_completed_at`、`published_at`、`exported_at`、`received_at`；输入自己的 `as_of/published_at/retrieved_at` 分开记录，不得互相代替 |
| 口径 | 报价/财报币种、汇率来源与时点/固定政策、每股口径、hurdle、现金流及终值模式、投资者税情景；原始假设与 warnings/caveats 保留 |
| 质量 | `status`、按依赖分类的 `freshness`、`valid_until`、`freshness_policy_id`、stale/refresh_failed、model_failure、缺口原因；不能只有单一“成功”布尔值 |
| 追溯 | 数据来源 URL/摘要、资料修订身份、model/recipe lineage、适配诊断；共享产物不含凭据或完整私人配置 |

**时间与 freshness：** 精确时间使用带偏移 ISO 8601，存储比较统一 UTC；调度与报告默认 Asia/Shanghai，证券交易日按所属交易所日历解释。只有日期的 `current_price_date` 保留日期精度；不伪造成午夜或收盘的精确时刻。`generated_at`、`target.as_of`、文件修改时间、`retrieved_at` 都不能自动升级为报价时刻。无法证明符合某规则的精度与时效要求时，该规则所需事实不可用。

### 5.1 日级快照消费政策

默认政策拟命名为 `daily_research_v1`，`ttl_trading_days=1`。**来源为用户 2026-12-12 确认的一交易日日级研究政策**，不是引擎估值假设或行情实时保证；可配置覆盖须记录选择者、理由、政策版本及影响，不能静默放宽。

| 项目 | 默认合同 |
| --- | --- |
| 基准交易日 | `snapshot_trading_date=D` 为所选上市证券交易所最近已完成的正常或缩短交易日。股票/ETF 的研究报价日、REIT 的报价所属交易日必须对应 D；停牌或仅有更早报价不得重新贴成 D。跨市场发行人按各上市证券单独形成快照 |
| 生成时间 | `generation_completed_at` 为 Linux 生成任务完成的精确时刻，`published_at` 为全包校验后发布时刻；均保留 UTC 和交易所时区上下文。原生 `generated_at` 若仅有日期，原样保留，不能伪造为生成时刻或报价时刻 |
| 一个交易日有效 | D 收盘后且全包发布成功才可消费；默认 `valid_until` 是 **D 之后第一个交易日的实际收盘时刻**，上界不包含该时刻。即有效区间为发布时刻至下一交易日收盘；延迟发布只缩短区间，不从收到/生成时刻重新计一天。已越过上界的晚到产物仅归档 |
| 消费用途 | 下一交易日盘中仍可使用 D 的日级研究结论，但必须标明 D，不视为当前盘中估值。首批 XBorder 条件与 overlay 均用该快照内的研究报价、IRR/价格区间或 REIT 分型字段，不用盘中价格暗中重算 |
| 周末与节假日 | 非交易日不扣减交易日 TTL。例如正常周五 D 的快照可跨周末使用，至下一正常周一收盘失效；周一休市则顺延到下一实际交易日收盘。日历缺失、临时休市/缩短交易信息不可信时 unknown，不用自然日或工作日猜测 |
| 到期与刷新空窗 | 在 `now >= valid_until` 时立即过期，即使下一次定时生成尚未结束。期间 overlay 只显示过期状态/基准日/历史链接，不展示研究数值；对应触发事实 unknown，不继续使用前值，不补 0。不可为追求无空窗而自动延长 |
| 缺失与重大变更 | 缺产物、映射/源日期/份额口径不明、生成失败、破损或未来时刻均不可用。披露更正、除权/拆分/扩募等已知改变研究依赖的事件，或模型/身份版本撤销，可在 `valid_until` 前使受影响事实失效；期限有效不替代依赖有效性 |

**取数缓存与冻结产物分层：** 生成准入时检验相关来源的 `stale/refresh_failed`、报价日、资料披露日期与版本，保留生产准入回执。取数缓存的 15 分钟/1 天 TTL 用于决定生成时能否复用来源；已合格冻结的日级研究产物按上述交易日政策消费，不因行情缓存随后超过 15 分钟自动失效，也不因此允许将过期来源重新生产为新快照。财报期间可以早于 D，但应为 D 可获得的合格披露版本；不能要求所有财务 period_end 都等于 D。

读取时重新检查日级 `valid_until`、依赖失效记录和版本/身份状态；复制、重算配方、重新导出不能改变 D 或延长原始数据资格。若依赖另有更早的明确有效截止，实际 `valid_until` 取更早截止并输出原因。生产者现有 REIT 报价容忍窗不能替代本消费政策。没有可信的日级准入回执的旧 JSON 只能历史查阅，不能仅因 `stale: false` 获得触发资格。

精确 TTL 覆盖和定时刷新时刻仍可由用户/运维调整，但本稿已有上述可执行默认，不留空。诊断必须展示 D、交易所日历版本、生成/发布时间、有效截止、实际采用政策及失效原因。验收包含下一交易日收盘前/恰好到期、周末长假、缩短交易日、跨时区、延迟发布与取消 TTL 后误用旧研究的反例。默认过期数值不展示；是否允许单独标注的历史数值展示仍待确认，且不能进入触发器。

**发布与回滚：** JSON、Markdown 和 envelope 完整校验后一次发布；同 snapshot_id 重复交付幂等，同 ID 不同内容拒绝。旧快照晚到不得自动替换当前选定版本；按明确发布序列及源版本判定，不能只按收件时间取最新。坏版本隔离并记录原因。可退回上一份仍满足当下时效和版本政策的快照；没有合格旧版本就 unavailable，不以“回滚”为由放行陈旧数据。

## 6. 触发器事实草案与现有管理关系

拟议目录公共前缀为 `xborder.<security_token>.<recipe_token>`，其后按产品分型：股票为 `stock.<scenario>.<field>`，ETF 为 `etf.<scenario>.<field>`，REIT 为 `reit.<basis>.<field>`。security_token 是 D 校验后满足现有路径字符规则的本地证券标识，recipe_token 绑定不可变配方身份；同配方的新日级数据由 snapshot_id 区分，改参数则产生不同 recipe_token。股票/ETF scenario 为 `low/base/high`，REIT basis 为 `lifecycle/five_year/income` 等有独立定义的口径，不能强行变成股票三情景。币种、配方、模型、现金流含义由目录和快照引用共同固定；此命名空间尚不存在于生产目录。

### 6.1 三产品适配矩阵（均为首批）

| 产品/适配器 | 原始结构与经济含义 | 可进入四端 overlay | 可进入触发器的首批事实 | 不允许的映射及准入边界 |
| --- | --- | --- | --- | --- |
| 普通股票 | schema 2 bundle，`valuations.<scenario>`；行业模型/财务代理，按其 FCFE/FCFF/DPS 与终值口径解释 | 三情景报价币种 hurdle 价格、`buy_price_quote`、`current_irr`、`zone`、研究报价/日期及模型限制 | `stock.<scenario>.buy_price/current_irr/zone/quote_price/hurdle_rate`，通过依赖与日级准入后使用 | 有限期股息现值、上市前评估锚、未建模增长不能一律称完整企业买入价；模型缺口不回退到伪造值 |
| A 股 ETF | 当前也使用 schema 2 bundle，但 `etf_metrics` 和指数历史是独立语义；ETF 价格与跟踪指数 PE/PB/ROE/EPS 推导，不是基金公司经营现金流 | 跟踪指数身份、历史覆盖及来源、三情景每份价格、快照 IRR/zone，标明指数估值代理和分配假设 | `etf.<scenario>.buy_price/current_irr/zone/quote_price/hurdle_rate`；每份金额，指数映射与历史覆盖为依赖 | 不复用股票财务/同行字段，不把指数 EPS 当作 ETF 实际派息；指数历史不足或映射缺失为 unknown，不调用股票适配回退 |
| 公募 REIT | `reit-valuation-3` 等明确支持版本；`lifecycle`、`five_year`、`income`、`fund/rights`、`quote/as_of`，基于期限、份额、分派与残值/出售假设的现金流 | 生命周期与五年持有分别列 IRR、hurdle 对应每份价格、主口径年化可供分配率及期间、期限/残值/费用假设、`conditional` 和缺口，不能压成一组股票买卖价 | `reit.lifecycle.irr`、`reit.five_year.irr`、各自 `hurdle_price/hurdle_rate`、主分派率 `reit.income.annual_available_rate`、实派补充 `reit.income.historical_paid_rate`、条件预测 `reit.income.forward_12m_rate`；附日级报价与状态 | 不从股票 `valuations` 取值、不制造 `zone` 或 `buy_price`；生命周期与五年退出不能互换，历史实派/年化可供分配/预测分派不能合并成股息率 |

**REIT 首期字段映射：** `lifecycle.irr` 与 `five_year.irr` 分别映射同名原始路径，单位为年化小数。上表的 hurdle_price/hurdle_rate 是字段含义简称，实际目录/依赖键细分为 `reit.<basis>.hurdles.<rate_token>.price` 及同组 `rate`，并带公共的证券/配方前缀；price 来自 `<basis>.hurdle_prices[指定利率字符串].price`，单位为报价币种/份。目录将规范化十进制利率一一对应到合法 token，例如 `0.05` 对应 `r_0p05`，`0.07` 对应 `r_0p07`，不使用含点的原始利率作路径段。不同利率、basis、recipe 的规则不能共用或覆盖同一事实键，不能在求值时按规则临时改变该键的值。

每个 hurdle 事实关联费用假设与所选路径。这里的原始 hurdle 项是对象而非股票的标量；`formula_price/present_value` 不可冒充可交易的 `price`，`cost_exceeds_value` 或 price 为 null 时不可比较。规则明确绑定利率和 basis；同证券其他利率可独立查询，但不得在已有规则中暗换。

REIT 的 overlay、摘要和“当前分派率”事实以 `income.annual_available.rate` 为主口径。仅 `reported_ttm` 标为披露的年化可供分配率（TTM），年化估计或参照须显式标注。`income.historical_paid.rate` 仅补充实际支付，`observed_interval_not_ttm` 只列观测区间，不得年化或与可供分配率并列比较。`income.forward_12m.rate` 是未来十二个月条件预测，不代表已宣布或已支付现金。三项均为小数，各自保留 `period_start`、`period_end`、`status`、`estimated` 和来源。主口径缺失时不得用实派或预测替代。见[导出样例](xborder_export_v1.md) §3.4。

REIT 顶层 `conditional/partial_output` 不等于每个字段均可用；按路径检查期限、份额、报价、输入覆盖、费用/残值假设与求解状态。IRR 只在 `solver_status`（旧分支为路径 status）证明唯一可解释解且数值有限时准入；IRR 不可得不必然否定独立有效的 hurdle 价格或实派率，各字段按自身依赖判断。用户显式规则须展示并绑定“条件估算”语义。`blocked/unavailable` 的字段为 unknown；不得为实现全产品支持抹平缺口。

### 6.2 事实单位、元数据与管理关系

下表价格/IRR/zone 的原始映射适用于股票；ETF 使用独立适配器验证同形字段并改为每份、指数口径；REIT 按第 6.1 节映射，不套用此表的股票字段。

| 拟议字段 | 原始来源/映射 | 单位与语义 | 缺失/不适用处理 |
| --- | --- | --- | --- |
| `buy_price` | `valuations.<scenario>.buy_price_quote` | 报价币种/股；关联该结果实际 buy hurdle，不硬认 7% | 缺字段、模型不可用或口径不明为 unknown |
| `hurdle_rate` | bundle `hurdles` 与结果的对应关系 | 年化小数，例如 0.07 表示 7%；5%/7%/9% 是 engine 政策，不是用户要求 | 无法对应 buy_price 时该价格亦不可用 |
| `current_irr` | `valuations.<scenario>.current_irr` | 年化小数；快照内所选证券报价对应的模型隐含回报，非项目 IRR | null、无唯一可解释解或不适用为 unknown，不补 0 |
| `zone` | `valuations.<scenario>.zone` | 生产者价格纪律枚举，保留原值和版本 | 未识别枚举/unknown 不参与条件；不自动转成交易动作 |
| `quote_price` | 同一 valuation 的 `current_price`，与 target/币种交叉校验 | 报价币种/股；是研究快照报价 | 与来源日期或币种不匹配时 unknown |
| `as_of` | 该事实依赖的可信源时间；报价日另存精度 | ISO 8601 或单独的日期字段；不是 bundle 的通用直接映射 | 缺少所需精度时 unknown，不借收件时间补足 |
| `freshness` | 依赖日期 + 消费政策 + manifest 状态 | `fresh/stale/missing/unsupported/invalid` 诊断分类 | 仅 fresh 可产生可比较数值事实；其余保留原因 |

每个数值映射成现有 `FactValue` 形状：有效推导值可用 `derived`，不可用统一 `unknown` 并填写 `error`；`observed_at` 记录消费端观察时间，`as_of` 保留源时钟，`source` 关联 snapshot_id 与原始字段路径，`security` 绑定所选上市证券。日期精度与依赖有效期保存在伴随元数据中；不能仅依靠现有求值器可选的 `max_age_seconds`，适配层必须先执行消费政策。

**准入规则：** 未支持的产品 schema、相关 `model_failure`/字段缺口、未确认身份/币种、未通过来源生成准入或日级消费已过期、非有限数、未知模型/配方版本均不产生可比较值。`valuation_basis` 和现金流语义按产品/profile 明确准入。股票、ETF、REIT 三种适配首批一并验收；REIT 使用第 6.1 节独立字段，不以“先股票”推迟。

**组合条件：** unknown 不强制改成 false，否定 unknown 仍是 unknown。对 `all`/`any` 延续现有三值逻辑：失效的 XBorder 分支不会自行命中，但 `any` 中另一个独立且为真的行情分支仍可触发，不能宣称“一项过期就阻断所有规则”。界面预览需展示实际命中的分支。

**日级研究与实时行情分开：** 首批使用已确认的日级研究事实；trade_eyes 原有实时行情条件独立运行。两者在同一规则中的组合仍须显式表达，不能让新行情覆盖研究快照报价，不能用新价格搭配旧 IRR/zone 或 REIT 路径声称已重算。本阶段不在消费端实现估值公式或自动生成盘中研究。

**与 `trigger_manage` 的关系：** 未来先能通过 catalog 查询字段、单位、可用证券/情景、源日期与状态，再允许用户显式创建规则；当前会拒绝这些未知字段。沿用现有管理操作及去重/冷却/次数语义，触发回执保留 rule、snapshot、recipe、mapping 与命中事实。尚在排队的报告展示命中时快照和时间，不用更新后的版本改写触发原因；过期则标记历史触发依据，当前数值按 C 的展示政策处理。

## 7. 推荐阶段与验收边界

四阶段属于同一首批 A+B+C+D、生产 Linux engine 的交付计划，顺序是依赖顺序；并非只交付 B 或 C。下列安装、部署、定时和投递都是后续实施事项，本轮未执行。

| 阶段 | 交付边界 | 进入下一阶段的可观察条件 | 退出/回滚 |
| --- | --- | --- | --- |
| 1：Linux engine + A/D | 在 Linux 隔离候选环境准备安装与固定版本、独立 venv/缓存，生产股票/ETF/REIT 日级快照；交付 envelope、identity、存储和三类真实样本回放；不接日报/触发器，不启用生产定时任务 | 三类真实样本均完成生成/回放与失败样本拒绝；币种、每股/每份、日历/TTL、A/H、REIT 双路径及依赖身份一致；来源可达性有目标机证据 | 停止候选生成，不改变现有生产报告；保留原始产物与诊断 |
| 2：B 触发器事实 | 三产品适配、catalog、依赖/freshness 和用户规则；按日级政策 fail closed，先在隔离回放中验收 | 规则能查询单位/口径；有效输入按预期命中，过期/缺失/乱序/未知不误触发；REIT 条件与两种 IRR 分开；去重及回执可追溯 | 关闭适配或相关规则，事实 unknown，其他既有规则继续 |
| 3：C 四端日报 overlay | HTML/邮件、PDF、飞书、Telegram 展示全部三类产品；人工/规则显式启用，原完整报告链路保留 | 四端使用同一快照、单位、日期与缺口；过期不显示数值；三产品原文/来源可追溯；离线渲染及隔离通道内容核对通过 | 独立关闭 overlay，不改变既有报告排序/策略或持仓 |
| 4：生产部署与运行验收 | 部署已验收的集成及固定 engine 版本，启用按交易所日历的定时快照；显式开启选定规则/展示，进行真实送达验收 | 证明版本/路径/权限与运行状态一致；观察实际定时生成、到期/失败隔离、规则执行及每个已启用渠道送达；不以手工生成或离线回放代替 | 停用快照调度/集成，保留主报告服务；旧快照只在仍有效时使用，禁止无期限兜底 |

E 不占用上述阶段 4；首批完成后，仅在重复请求或数据漂移证据成立时另行评估，不预先合并数据层。

后续实施验收矩阵至少包括：A/H 和多币种、短历史/无估值、股票/ETF/REIT 分型、百分比与小数、日期/精确时刻/未来时刻、休市、缓存刷新失败、模型或配方变化、股本事件、同 ID 内容冲突、半文件、乱序到达、断网、用户范围隔离，以及 unknown 的 `not/all/any`。触发规则执行及每个已启用渠道的实际送达须分别取证；离线回放不能代替生产投递验收。本轮仅审阅文档，不执行这些未来集成试验。

## 8. 开放问题与产品取舍

1. **精确 TTL 覆盖：** 默认一个交易日、D 后下一交易日收盘截止已明确；是否有需覆盖此默认的产品/市场及依赖期限？未确认前使用第 5.1 节默认，不允许自动延长。
2. **刷新时刻与运行参数：** 各交易所收盘后的具体生成时刻、报告前截止时刻、任务并发/超时/请求预算、失败后的重试窗口由运维设定。默认按交易日日级生产，不改成桌面或盘中研究；允许空窗，不延长旧快照来掩盖失败。
3. **安装与存储路径：** 第 4 节建议的 release、venv、cache、snapshots、临时工作区和日志最终绝对路径、服务账户及保留/磁盘配额由运维确认；`XBORDER_CACHE_DIR` 和 SEC contact 注入必须落实。
4. **身份冲突确认人：** 谁负责发行人、股类、上市证券及指数映射冲突的确认和变更记录？确认前相关事实保持 unknown。
5. **历史标注数值：** 是否允许另设显著标注的历史展示区域？未确认前过期仅显示状态/日期/历史链接，不显示数值；即使允许，也不恢复触发资格。

这些是未来产品启用前的决策，不是重新列入本仓库的研究/搜参待办，也不构成本轮的生产执行授权。
