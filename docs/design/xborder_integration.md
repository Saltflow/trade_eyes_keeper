# trade_eyes ↔ XBorder 只读整合设计

状态：契约与阶段草案，未实现、未部署、未创建生产规则。核对日期：2026-12-11。

## 1. 目标与边界

推荐先做 A（只读快照）+ B（用户显式创建的触发器）+ C（可选日报 overlay），D（身份映射）作为共同前提；E（数据层共享）只在重复请求或数据漂移已有实测证据后评估。F 的运行位置由部署、频率及预算取舍决定。

研究/估值/画像/资产负债表与搜参能力的 roadmap 由独立 XBorder 仓库承接。本次清理不证明旧待办已逐项迁移或验收，也不删除 trade_eyes 中仍存在的研究、数据与手动入口。两库不合并；trade_eyes 消费研究结果，不重建估值模型，不自动改策略、持仓或交易，不恢复已退役的优化/晋升流程。

整合不增加另一套提醒服务。用户创建规则后，仍由现有受管触发器执行完整 `daily` / `brief` 报告，并使用配置中已启用的通知渠道；`optimize` 仅预留，不执行，没有 `reminder` 动作。

## 2. 已核对的现状

本节以本机源码为准：trade_eyes HEAD `6a0526c8d91d8355de4d9e790c1cecd7dab6ca16`；`E:\CodeBases\dsh-xborder` HEAD `5f3bc5b2fb4ed1bb0cddf2f1e6b5ee6e0c3edb63`，其 `package.json` 为 `dsh-xborder` 1.4.0。未检查远端运行状态，不能把源码支持或任务提供的部署背景写成此次生产验收。

### 2.1 XBorder：独立研究生产者

- DSH 插件 Host + Client，包内 Python engine；另有 Codex 工作台。CLI 的 `report <company> --out <Markdown路径> --json <JSON路径>` 输出研究报告和结构化结果；`identity` 提供证券/发行人信息，`recalculate` 对固定配方重算。CLI 必须在可导入包内 `engine/xborder` 的运行环境中使用，不依赖 trade_eyes 的 Python 包。
- 股票及 ETF 通常走 `cli._bundle_json`，含 `schema_version: 2`、`engine_version`、`generated_at`、`target`、`valuations`、`hurdles`、`cache_manifest`、`valuation_basis`、`model_failure`、`workbench` 等。包版本、engine 版本、JSON schema 和模型指纹是不同维度，不可相互替代。
- `valuations.<scenario>` 中有 `buy_price_quote`、`hurdle_prices_quote`、`current_irr`、`zone`、`price_currency`、`financial_currency`、`cash_flow_basis` 和 `terminal_mode`。`hurdle_prices` 是财报币种口径，不能直接与行情比价；报价币种字段和 CNY 比较字段也不可混用。
- REIT 在 `cmd_report` 中单独分支，返回有限期现金流 payload；当前估值 schema 包含 `reit-valuation-3`，不是股票 bundle。ETF 走指数资料；有限储量及其他模型也有不同终值含义。“7 年三情景”不是所有产品都适用的统一现金流期限。
- A/H、US、显式 `.SI`、日本内置池、A 股 ETF、公募 REIT 各有覆盖边界。日本不支持任意代码识别；身份可识别不等于资料齐全或模型可估值。当前 README 明确不默认搜索年报/中报/季报、不调用文本模型抽取，不能把旧调查建模 Agent 的能力假定为已存在接口。
- Host 路由 `/xborder/research` 接收研究请求，内部运行 CLI 后整理 JSON、Markdown 和图表；另有 `/xborder/auth`、`/xborder/recalculate`、`/xborder/cached`。Host 返回包装对象，不能当作原始 bundle 读取。认证 cookie 有效期 5 分钟，用作 bootstrap/CSRF；代码还允许经校验的同源浏览器请求，真正用户身份边界在 DSH 宿主。它不是可直接暴露给生产服务的机器认证 API。
- 默认缓存 `~/.cache/xborder-research`；README 的行情 15 分钟、财报 1 天是生产者缓存策略。缓存回退可携带 `stale` / `refresh_failed`；缓存索引“有效”及进程返回 0 均不证明可用于触发器。

### 2.2 trade_eyes：监控、报告与事实消费者

- 受管触发器通过共享执行器、SQLite 状态与持久 occurrence/action 记录运行；事实采集与纯三值条件求值分离。`FactValue` 已有 `value/status/as_of/observed_at/source/error/security/path`。
- `trigger_manage` 支持规则管理及字段目录；创建时校验目录中的字段。当前 `VALUATION_FIELDS` 只有 `pe_ratio` / `pb_ratio`，没有 XBorder 命名空间，不能今天就用本文草案字段创建规则。
- 现有日报行情入口有独立的报价质量与就绪校验；XBorder 结果不能替代该行情快照或绕过报告门禁。触发原因与研究摘要可以随完整报告呈现，但不是另一条发送捷径。
- `data_hub` 管理来源资料与请求，`AuthorityRef` 明确资料和执行/请求/模型状态归属；PIT 财务历史要求真实披露日期并使用当时原始价格。两库没有因此自动共享数据库、缓存或授权。

### 2.3 证据与可用性限制

| 核对对象 | 当前依据 |
| --- | --- |
| XBorder CLI、字段、时钟 | 外部仓库 `engine/xborder/cli.py`、`models.py`；`ReportBundle.generated_at` 是 `date`，`target.as_of` 来自股数口径，不能当作通用行情时刻 |
| 身份、缓存、产品分支 | 外部仓库 `identity.py`、`cache.py`、`reit_valuation.py`、`model_versions.py` 及 README |
| Host 及认证 | 外部仓库 `index.js` 的路由、`AUTH_TTL_MS` 与授权检查 |
| 已有真实 JSON | 本仓库未跟踪产物 `xborder_01088_HK_20261126_research.json`：schema 2、engine 1.2.1；只核对字段与双币种形状，不作为 1.4.0 全产品样本或当前行情证据 |
| 触发器与管理 | [facts](../../src/triggers/facts.py)、[catalog](../../src/triggers/catalog.py)、[evaluator](../../src/triggers/evaluator.py)、[runtime](../../src/triggers/runtime.py)、[trigger_tools](../../src/interactive/assistant/trigger_tools.py) |
| 报告与数据边界 | [report_quotes](../../src/core/report_quotes.py)、[report_context](../../src/triggers/report_context.py)、[PIT](../../src/instruments/point_in_time.py)、[AuthorityRef](../../src/shared_contracts/authority.py) |

上述源码路径是事实依据，不是文件级实施清单。读取旧 JSON 不会刷新它；源 manifest 当时的 `stale: false` 必须在消费时重新评价。现有资料尚不足以证明股票、ETF、REIT 都满足同一可触发契约。

## 3. 上下文图

实线表示各系统现有内部关系，虚线表示本设计建议的跨系统边界；快照、适配与 overlay 均未接入。

```mermaid
flowchart LR
    User[用户]
    subgraph XB[XBorder 独立仓库]
        Host[DSH Host 或 Codex 工作台]
        Engine[Python engine CLI]
        Cache[独立研究缓存]
        Result[Markdown 与产品分型 JSON]
        Host --> Engine
        Engine <--> Cache
        Engine --> Result
    end
    subgraph TE[trade_eyes 监控与报告]
        Manage[trigger_manage 用户规则]
        Facts[事实目录与三值求值]
        Reports[完整 daily / brief worker]
        Channels[已启用通知渠道]
        Data[Authority / PIT / market / dividend]
        Manage --> Facts
        Data --> Facts
        Facts --> Reports
        Reports --> Channels
    end
    User --> Host
    User --> Manage
    Result -. A 只读快照 .-> Snap[契约校验与不可变快照]
    Mapping[D 发行人与上市证券映射] -.-> Snap
    Snap -. B 事实适配 .-> Facts
    Snap -. C 可选 overlay .-> Reports
    Data -. E 经授权的数据出口 .-> Engine
    Result -. E fundamentals 与 peers 候选 .-> Data
```

## 4. 整合选项 A–F

### A. 只读快照契约

**接口/契约：** 接收 CLI 原始 JSON 与关联 Markdown；以产品类型和原始 schema 分派适配，外加独立 integration envelope（见第 5 节）。原始产物不可变，消费端不访问生产者活动缓存，不从 Markdown 或 UI 文案抽取数值。首阶段仅开放已验证的产品/profile，其余可保留研究链接但不提供数值事实。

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

**接口/契约：** 在原有完整日报中可选追加研究段落/链接，展示证券、情景、买入价及币种、hurdle、研究报价日、模型/配方版本、有效状态与原文引用。简报是否展示单独选择。一次报告固定使用同一 snapshot_id，不在排版中途更换版本。

**优点：** 保持主报告可用，读者能对照研究依据和报告行情，撤回只需关闭 overlay。

**代价：** 需要报告格式、链接权限和三情景展示规则；本机绝对路径不能作为跨渠道收件人的可访问链接。

**风险：** 把研究价格当实时行情、把模型判断变成策略指令、旧报告链接失效。两种报价分别标注日期/币种；overlay 缺失时显示不可用原因，不用 0 填充；不修改排序、策略或持仓。主报告仍执行自身就绪门禁。

**适用阶段：** 与 B 同属首批目标，可先只展示、后启用条件。过期数值默认不展示，仅显示状态/历史链接；是否允许显式标注的历史数值由用户决定。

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

三种形态都通过 A 的交换契约接入；以下只是方案，未授权安装、服务启动或服务器验证。

| 形态 | 接口/数据契约 | 优点 | 代价 | 风险 | 适用阶段 |
| --- | --- | --- | --- | --- | --- |
| 生产 Linux 运行 engine | 独立进程按需生成不可变快照；Python/依赖/模型版本固定，缓存与工作目录隔离 | 少一次跨机传输，便于固定生成节奏 | Linux 依赖、网络/来源可达性、容量和日志验收 | 抢占报告资源、来源访问失败；不得在报告主线程同步研究 | 需要稳定频率且目标服务器实测通过后 |
| 独立 sidecar/研究服务 | 独立研究任务身份与认证、结果引用及状态；交付同一 envelope | 故障、依赖与资源隔离，便于单独升级 | 服务治理、认证、预算/并发与网络维护成本 | 远程超时、未知提交状态导致重复任务；不能用 DSH cookie 充当服务凭据 | 持续刷新且独立容量有实际需求时 |
| 桌面 DSH 生成后同步 | 用户研究操作产出快照，通过授权通道发布成套文件 | 沿用现有研究环境，适合低频人工试用 | 同步、去重、权限与快照交接 | 桌面离线、日期过期、手工配方误用；收件端不能访问本机链接 | 第一阶段默认建议；不保证无人值守连续可用 |

## 5. 快照交换契约草案

下列 envelope 是拟议接口，不是现有 CLI 字段；原始 JSON 不改名、不抹去错误。未知 major/schema/product 拒绝数值消费，保留诊断；同 schema 下新增字段只能在语义兼容时忽略。

| 字段组 | 必要语义 |
| --- | --- |
| 版本 | `integration_schema_version`、原始 `schema_version`、`producer_package_version`、`engine_version`、`model_version`/指纹、`adapter_version`；缺模型身份时不推测兼容 |
| 身份/用途 | `issuer_id`、`listing_id`、`trade_eyes_symbol`、`instrument_type`、`mapping_version`、发布者与可见范围；证券解析必须唯一 |
| 产物 | `snapshot_id`、原始 JSON/Markdown 的摘要及引用、源文件摘要、`recipe_id`/参数摘要、情景集合；用户调整与默认研究是不同配方 |
| 时钟 | 生产者提供的 `generated_at` 原值及精度，交换端 `exported_at`，消费端 `received_at`，每项输入的来源 `as_of`、`published_at`、`retrieved_at`；不得互相代替 |
| 口径 | 报价/财报币种、汇率来源与时点/固定政策、每股口径、hurdle、现金流及终值模式、投资者税情景；原始假设与 warnings/caveats 保留 |
| 质量 | `status`、按依赖分类的 `freshness`、`valid_until`、`freshness_policy_id`、stale/refresh_failed、model_failure、缺口原因；不能只有单一“成功”布尔值 |
| 追溯 | 数据来源 URL/摘要、资料修订身份、model/recipe lineage、适配诊断；共享产物不含凭据或完整私人配置 |

**时间与 freshness：** 精确时间使用带偏移 ISO 8601，存储比较统一 UTC；调度与报告默认 Asia/Shanghai，证券交易日按所属交易所日历解释。只有日期的 `current_price_date` 保留日期精度；不伪造成午夜或收盘的精确时刻。`generated_at`、`target.as_of`、文件修改时间、`retrieved_at` 都不能自动升级为报价时刻。无法证明符合某规则的精度与时效要求时，该规则所需事实不可用。

TTL 按行情、财务、估值输入、身份分别约定，并在读取时重新计算。生产者缓存 TTL 不等于消费者允许的使用时长；复制文件、重算配方、重新导出不能重置源数据年龄。未来的 `valid_until` 应来自依赖有效期和消费政策的共同约束；来源日期缺失、未来时刻、刷新失败或相关依赖过期均给出具体原因。只有日期的报价可按经用户选定的“交易日研究快照”政策使用，不能用于声称盘中实时的条件。

本稿不凭空设定消费 TTL、报价错位容忍度或自动刷新频率。它们是由用户/运维负责人选择并记录理由的可配置政策：未配置则不启用相应数值消费；诊断展示实际源日期、门槛、选择者和命中原因。未来验收同时包含门槛边界、取消门槛的反例，以及休市/跨时区情形。

**发布与回滚：** JSON、Markdown 和 envelope 完整校验后一次发布；同 snapshot_id 重复交付幂等，同 ID 不同内容拒绝。旧快照晚到不得自动替换当前选定版本；按明确发布序列及源版本判定，不能只按收件时间取最新。坏版本隔离并记录原因。可退回上一份仍满足当下时效和版本政策的快照；没有合格旧版本就 unavailable，不以“回滚”为由放行陈旧数据。

## 6. 触发器事实草案与现有管理关系

拟议路径为 `xborder.<security_token>.<scenario>.<field>`，其中 token 是 D 校验后满足现有路径字符规则的本地证券标识，scenario 显式选择 `low/base/high`。币种、配方、模型、现金流含义通过目录说明和快照引用共同固定；此命名空间尚不存在于生产目录。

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

**准入规则：** 未支持的产品 schema、`model_failure`、缺失估值、未确认身份/币种、相关输入 stale/refresh_failed、非有限数、未知模型/配方版本均不产生可比较值。`valuation_basis` 和现金流语义需按 profile 明确准入：上市前评估值、有限期股息现值、未建模增长等不能一律宣传为完整企业买入价。REIT 首阶段不硬套股票路径，需完成独立语义映射后才开放。

**组合条件：** unknown 不强制改成 false，否定 unknown 仍是 unknown。对 `all`/`any` 延续现有三值逻辑：失效的 XBorder 分支不会自行命中，但 `any` 中另一个独立且为真的行情分支仍可触发，不能宣称“一项过期就阻断所有规则”。界面预览需展示实际命中的分支。

**两种价格用途分开：** 可以在后续契约明确后，用 trade_eyes 的合格实时行情比较快照买入价，条件必须绑定同一上市证券、币种/每股口径、允许的估值年龄和可解释的公司行为状态。不能用新价格搭配旧 `current_irr` / `zone` 声称已重算；需要新 IRR/zone 时由 XBorder 生成新快照。本阶段不在消费端实现估值公式。

**与 `trigger_manage` 的关系：** 未来先能通过 catalog 查询字段、单位、可用证券/情景、源日期与状态，再允许用户显式创建规则；当前会拒绝这些未知字段。沿用现有管理操作及去重/冷却/次数语义，触发回执保留 rule、snapshot、recipe、mapping 与命中事实。尚在排队的报告展示命中时快照和时间，不用更新后的版本改写触发原因；过期则标记历史触发依据，当前数值按 C 的展示政策处理。

## 7. 推荐阶段与验收边界

| 阶段 | 交付边界 | 进入下一阶段的可观察条件 | 退出/回滚 |
| --- | --- | --- | --- |
| 一：A + 最小 D | 人工选定证券/配方的只读快照、版本校验和显式映射；优先桌面同步试用 | 真实产物能重放；单位、时钟、A/H 分价及 profile 分类一致；坏/缺/过期输入有拒绝原因 | 停止导入，不影响现有报告/规则 |
| 二：C 展示 + B 受控规则 | 用户分别选择日报展示与触发使用，仍走完整报告渠道 | 已授权规则在有效输入下按预期命中；unknown、重复、乱序与版本切换不误触发；报告可追溯到同一快照 | 分别关闭 overlay 和适配；相关条件 unknown，其他规则继续 |
| 三：按需求选择 F | 只有连续可用性/刷新频率需要时才运行 Linux engine 或 sidecar | 目标环境来源可达、失败隔离、限流/预算与恢复行为实测；源码/快照版本可追溯 | 恢复人工快照或不可用状态，不影响生产报告资源 |
| 四：证据驱动 E | 仅共享已证明确有重复或漂移的数据类别 | 来源、披露时点、修订、授权及循环依赖检查通过，重复请求确实减少 | 关闭数据出口，保留独立来源及历史证据 |

后续实施验收矩阵至少包括：A/H 和多币种、短历史/无估值、股票/ETF/REIT 分型、百分比与小数、日期/精确时刻/未来时刻、休市、缓存刷新失败、模型或配方变化、股本事件、同 ID 内容冲突、半文件、乱序到达、断网、用户范围隔离，以及 unknown 的 `not/all/any`。触发规则执行及每个已启用渠道的实际送达须分别取证；离线回放不能代替生产投递验收。本轮仅审阅文档，不执行这些未来集成试验。

## 8. 开放问题与产品取舍

1. **准入范围：** 是否允许 XBorder 数值进入日报、进入触发条件？两者分别开关；先允许哪些证券、产品/profile、三情景与 hurdle？
2. **部署：** 接受桌面离线时研究不可用，还是需要 Linux engine/sidecar 连续供给？谁负责来源网络、依赖与服务维护？
3. **频率/预算：** 手工刷新、交易日收盘刷新或事件后刷新？请求/并发/超时/费用预算和失败后的重试授权如何设定？当前 engine 不默认调用文本模型，不能据此忽略未来扩展和上游请求成本。
4. **时效：** 研究快照用途还是盘中条件？各类输入 TTL、日期精度、报价与估值错位容忍度及公司行为后的失效政策由谁选择？过期历史数值能否在日报明确标注后展示？
5. **配方与模型：** 默认研究还是指定手工配方可驱动规则？模型升级后由谁确认，旧规则暂停还是显式迁移？
6. **映射与共享：** 谁确认发行人/上市证券冲突？研究结果属于个人还是共享池？跨渠道报告引用如何保证权限与长期可访问性？
7. **E 的启动依据：** 重复请求与差异如何量测、留存多久，由谁审阅证据后决定共享范围？本稿不预设数值门槛或数据库合并结论。

这些是未来产品启用前的决策，不是重新列入本仓库的研究/搜参待办，也不构成本轮的生产执行授权。
