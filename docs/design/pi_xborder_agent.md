# Pi Agent 按需调用 XBorder

2026-12-13 · 首版设计 · Q1–Q28 已采纳 · **P1–P5、P7、P8 已在本地和仓库实现，未生产部署、未实投**

当前实施基线为 TEK P8 `fb82ea10` 和 XBorder 1.7.2（`be2fe58`，标签 `v1.7.2`）。本机 DSH 已安装 1.7.2。下文保留首版设计与验收条件，原设计基线为 TEK `22a39bcc` 和 XBorder 1.5.1。

**首版须通过 P1–P5 全部验收。** 用户可以查询估值、挂静态价格线、取得专业报告、按指定假设试算，也可以在原油行情满足条件时才启动估值。P1–P5 表示依赖顺序。未打通正式配方导出或真实油价来源时，首版仍未完成。

## 实施状态

| 阶段与 TEK 提交 | 已实现的五个工具及其用途 |
|---|---|
| P1 `9e60ffac` | `valuation_get` 按需查询股票估值、查任务或取消 |
| P2 `8ea80294` | `valuation_trigger_preview` 和 `valuation_trigger_confirm` 预览、确认静态价格线，按冻结阈值比较行情 |
| P3 `c433d661` | `valuation_report` 生成专业报告草稿、查找归档、确认发送或重发 |
| P4b `bc71f3aa` | `valuation_assumption` 保存固定实现油价配方或立即试算，核对 1.6.0 的逐期生效证据 |
| P5 `97495a31` | 复用 P2 两个工具管理 Brent/WTI 条件，首次有效命中后才为 00883 提交一次估值 |
| P7 `30e55a67` | 接入 [xborder.reference/1](xborder_reference_v1.schema.json)，支持 BRK.B 参考估值查询、原版报告和逐档静态价格线 |
| P8 `fb82ea10` | 12 只基金通过 `valuation_get` 估值查询、缓存复读和 `valuation_report` 报告验收。8 只使用 [xborder.export/3](xborder_export_v3.schema.json)，4 只境内 ETF 沿用 [xborder.export/1](xborder_export_v1.schema.json) |

**BRK.B（BRK-B）** 在 P7 快照中已从 `unvalued` 变为 B 级参考估值（reference B），非完整内在价值。悲观、基准、乐观分别为 252.114038、286.419737、326.231372 USD/股，对应折现率 9%、7%、5%。只有基准档对应 7%，不能按统一的 7% `hurdle` 读取三档。

**基金估值。** 508091 REIT 的 B 级参考估值为悲观 2.308552、基准 2.663208、乐观 3.119601 CNY/份。黄金 ETF 518660 仅有净值参考，返回 `not_valued`。历史不足或无估值时明确拒绝，不补价。

**触发范围。** 监控池有 26 个标的，估值触发器仅支持股票静态价格线和 00883 油价条件。ETF、REIT 均未接入触发器。基金查询和报告标明 `trigger_supported=false`，不显示可挂线选项。挂线预览返回 `unsupported`（`fund_trigger_unsupported`），不生成提案或确认令牌。

**生产状态。** TEK 未生产部署，`valuation` 默认关闭，生产未启用。XBorder 未部署到 Linux `/opt`。飞书、邮件和 Telegram 均未实投。P5 已回放，尚未观察到油价自然命中。各阶段证据与未完成项见[实施记录](../development/pi_xborder_implementation_20261213.md)。

## 1. 已定决策与适用边界

### 1.1 哪些事件可以启动计算

| 入口 | 允许的动作 | 明确禁止 |
|---|---|---|
| 主动询问、生成报告、明确刷新，或请求挂股票估值线 | 按用户点名的股票、ETF 或 REIT 查合格快照，必要时逐只调用 export | 基金挂线、扫描全池、自动递归估值同行、添加监控标的 |
| 已确认静态价格线 | TEK 采行情并比较，命中后取冻结证据生成完整报告 | 轮询、命中、过期、模型升级时重算估值 |
| 已确认的油价条件 | TEK 仅采约定原油序列，首次有效命中后启动一次指定估值 | 挂规则时试算、每天估值、重复命中重新计算 |
| 定时任务、日报、简报、启动、缓存失效 | 正常执行原有工作，可读取已绑定的命中证据 | 创建每日估值批次、预热、静默刷新或全池估值附页 |

首版仅支持股票，P8 将按需查询和报告扩展至 ETF、REIT。不做交易、策略调整、持仓写入、动态估值线，亦不恢复独立提醒。[日级整合草案](xborder_integration.md)中的日级消费和全池展示属于另一范围。v1 数据含义见[导出字段字典](xborder_export_v1.md)及 [v1 Schema](xborder_export_v1.schema.json)。24 小时复用、数据准入、90 天规则有效期是三项独立判断。

### 1.2 三方职责

| 责任方 | 持有的权力与证据 |
|---|---|
| Pi | 理解原话，澄清标的、假设和时间意图，按顺序选择五个工具，解释有出处的结果。无 shell、数据库、路由、确认权或估值公式 |
| TEK Python | 注册 schema、核验身份和用户原话、限额、调度独立进程、校验并保存产物，持久化规则与回执，采集行情，渲染和投递。只有宿主能提交变更 |
| XBorder | 解析证券和行业，取数、估值、解释拒估、生成原始 JSON 和 Markdown，验证并记录配方实际生效值。独立发布和升级 |

### 1.3 容易冲突的决策如何执行

| 冲突点 | 首版执行口径 |
|---|---|
| Q3 需要确认，普通价格规则却能直接创建 | 估值会话的持久操作只允许专用预览和确认。宿主拦截普通工具绕行，详见 §2、§7 |
| Q7–Q8 独立命中、合并报告、重复冷却 | 每条线独立记账，投递阶段再合并。现有 `edge` 无冷却，估值规则增加专属判定，保留普通规则行为 |
| Q3、Q11、Q14、Q21 的投递范围不同 | 手动报告按草稿确认，仅原飞书会话。受管规则创建时确认未来完整 brief 或 daily 及全部启用渠道，命中后无二次确认 |
| Q6、Q10、Q23 的时间边界不同 | 新建或更新验证快照准入。确认后冻结价格，过期缓存不撤销规则。拆股等破坏可比性时暂停 |
| Q17–Q21 的两个“50” | 外部行情条件和模型输入分别确认。可只用 Brent 触发默认模型，也可明确另设公司实现油价。二者绝不隐式相等 |
| Q24 限额与多标的请求 | 一次执行最多 5 只，超额先预览总量、批次和预计成本，经独立授权分批执行。任一时刻最多 2 个估值任务，不借多轮工具调用绕限 |

## 2. 五个 Pi 工具与授权协议

下列五个 JSON 块分别是对应函数的 `parameters`，使用 JSON Schema Draft 2020-12。Python 以标题作为工具名，提供用途说明并再次严格校验。顶层均为 object，禁止额外键和自动类型转换。数组去重还须按解析后的证券身份、十进制年率和快照复核。可选默认值由宿主补齐并回显，不能假定校验库自动写入。禁止输入 owner、chat、sender、渠道地址、命令、文件路径、自由公式或任意配置。

### 2.1 valuation_get · 取估值、查询或取消任务

```json
{
  "title": "valuation_get",
  "type": "object",
  "additionalProperties": false,
  "required": ["op"],
  "properties": {
    "op": {"enum": ["get", "status", "cancel"]},
    "symbols": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 5, "uniqueItems": true},
    "product": {"enum": ["stock", "etf", "reit"], "default": "stock"},
    "scenarios": {"type": "array", "items": {"enum": ["low", "base", "high"]}, "minItems": 1, "uniqueItems": true},
    "hurdles": {"type": "array", "items": {"type": "number"}, "minItems": 1, "uniqueItems": true},
    "refresh": {"type": "boolean", "default": false},
    "job_id": {"type": "string", "minLength": 1}
  },
  "oneOf": [
    {"properties": {"op": {"const": "get"}, "job_id": false}, "required": ["symbols"]},
    {"properties": {"op": {"enum": ["status", "cancel"]}, "symbols": false, "product": false, "scenarios": false, "hurdles": false, "refresh": false}, "required": ["job_id"]}
  ]
}
```

`get` 默认请求股票全部可用情景和原件利率档。年率 7% 传 0.07。选择器只过滤已有输出，不能改变估值或临时加入门槛。显式刷新才传 `--refresh`。返回逐标的身份、快照、价格矩阵及缺口，或异步任务。只读查询和用户撤销自己的未完成手动任务无需二次确认。取消不撤回已送达消息，不删除规则，不取消他人共享计算。受管命中任务不可由此取消。

基金查询每次指定一种产品，例如 `{"op":"get","product":"reit","symbols":["508091"]}` 或 `{"op":"get","product":"etf","symbols":["159655","510300","515180"]}`。结果读取 `data.items[].fund`。`scenarios` 和 `hurdles` 分别筛选已发布的情景和门槛，未发布的门槛率返回 `fund_rate_unsupported`。

错误包括 `identity_ambiguous`、`product_unsupported`、`hurdle_missing`、`stale_source`、`job_not_found` 和 `not_cancellable`。

### 2.2 valuation_report · 生成、找回及确认发送

```json
{
  "title": "valuation_report",
  "type": "object",
  "additionalProperties": false,
  "required": ["op"],
  "properties": {
    "op": {"enum": ["prepare", "find", "resend_preview", "confirm_send"]},
    "snapshot_id": {"type": "string", "minLength": 1},
    "symbol": {"type": "string", "minLength": 1},
    "report_id": {"type": "string", "minLength": 1},
    "include_html": {"type": "boolean", "default": false},
    "confirmation_token": {"type": "string", "minLength": 1}
  },
  "oneOf": [
    {"properties": {"op": {"const": "prepare"}, "symbol": false, "report_id": false, "confirmation_token": false}, "required": ["snapshot_id"]},
    {"properties": {"op": {"const": "find"}, "snapshot_id": false, "report_id": false, "include_html": false, "confirmation_token": false}, "required": ["symbol"]},
    {"properties": {"op": {"const": "resend_preview"}, "snapshot_id": false, "symbol": false, "confirmation_token": false}, "required": ["report_id"]},
    {"properties": {"op": {"const": "confirm_send"}, "snapshot_id": false, "symbol": false, "report_id": false, "include_html": false}, "required": ["confirmation_token"]}
  ]
}
```

先由 get 或 assumption 取得快照。prepare 仅生成草稿。普通股票报告预览显示内容摘要、缩略图、数据时点、附件清单、原会话和一次性令牌，正式发送含摘要、关键图和 PDF，明确要求时附 HTML。find 只列当前授权范围的历史记录。resend_preview 绑定原文件和原日期，不重算。confirm_send 必须经过 §2.6 原文校验。

基金报告用查询返回的 `snapshot_id` 读取完整快照，预览列出三档、门槛口径和限制。附件仅为同一快照中经 SHA-256 核验的 XBorder 原版 `report.md`，不重算。

错误包括 `snapshot_invalid`、`render_failed`、`artifact_missing`、`confirmation_expired`、`delivery_unknown`。PDF 失败保留计算结果，不伪报完整报告已生成。

### 2.3 valuation_trigger_preview · 预览一组静态线或一个原油条件

```json
{
  "title": "valuation_trigger_preview",
  "type": "object",
  "additionalProperties": false,
  "required": ["action"],
  "properties": {
    "action": {"enum": ["create", "replace", "renew", "pause", "resume", "remove"]},
    "group_id": {"type": "string", "minLength": 1},
    "kind": {"enum": ["stock_price", "oil_price"]},
    "lines": {
      "type": "array", "minItems": 1, "maxItems": 5, "uniqueItems": true,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["snapshot_id", "scenarios"],
        "oneOf": [{"required": ["hurdle"]}, {"required": ["rate"]}],
        "properties": {
          "snapshot_id": {"type": "string", "minLength": 1},
          "scenarios": {"type": "array", "items": {"enum": ["low", "base", "high"]}, "minItems": 1, "uniqueItems": true},
          "hurdle": {"type": "number"},
          "rate": {"type": "number", "description": "仅限参考估值，每行一个情景及对应的原始折现率。"}
        }
      }
    },
    "oil": {
      "type": "object", "additionalProperties": false,
      "required": ["symbol", "benchmark", "series_id", "op", "value", "unit", "on_hit"],
      "properties": {
        "symbol": {"type": "string", "minLength": 1},
        "benchmark": {"enum": ["Brent", "WTI"]},
        "series_id": {"type": "string", "minLength": 1},
        "op": {"const": "lte"},
        "value": {"type": "number"},
        "unit": {"const": "USD/bbl"},
        "on_hit": {"enum": ["default_model", "fixed_profile"]},
        "profile_id": {"type": "string", "minLength": 1}
      },
      "oneOf": [
        {"properties": {"on_hit": {"const": "default_model"}, "profile_id": false}},
        {"properties": {"on_hit": {"const": "fixed_profile"}}, "required": ["profile_id"]}
      ]
    },
    "policy": {"enum": ["once", "edge"]},
    "cooldown_seconds": {"type": "integer", "minimum": 1, "maximum": 31622400},
    "valid_days": {"type": "integer", "minimum": 1, "default": 90},
    "report": {"enum": ["brief", "daily"], "default": "brief"}
  },
  "oneOf": [
    {
      "properties": {"action": {"enum": ["create", "replace", "renew"]}},
      "required": ["kind"],
      "allOf": [
        {"oneOf": [
          {"properties": {"action": {"const": "create"}, "group_id": false}},
          {"properties": {"action": {"enum": ["replace", "renew"]}}, "required": ["group_id"]}
        ]},
        {"oneOf": [
          {"properties": {"kind": {"const": "stock_price"}, "oil": false}, "required": ["lines"]},
          {"properties": {"kind": {"const": "oil_price"}, "lines": false, "policy": {"const": "once"}, "cooldown_seconds": false}, "required": ["oil"]}
        ]}
      ]
    },
    {"properties": {"action": {"enum": ["pause", "resume", "remove"]}, "kind": false, "lines": false, "oil": false, "policy": false, "cooldown_seconds": false, "valid_days": false, "report": false}, "required": ["group_id"]}
  ],
  "if": {"required": ["cooldown_seconds"]},
  "then": {"properties": {"policy": {"const": "edge"}}, "required": ["policy"]}
}
```

`lines` 中普通股票按 `hurdle` 展开情景形成子规则。P7 参考估值每行只传一个情景及其原始折现率 `rate`，阈值取自 `scenarios.<情景>.price`。两种路径均由 TEK 从快照取价，不能手填股价阈值。

油价条件来自用户，series_id 必须匹配授权数据目录。默认 once。edge 默认冷却 86400 秒，范围沿用 TEK 现行规则校验。修改和续期显示完整新旧差异，暂停、恢复、删除显示影响范围。已过期或不可比规则禁止直接恢复。

返回预览、令牌、失效时刻及拟建子规则，不返回虚构规则编号。任一必选项失败整组不提交，可由用户主动缩小后重览。错误包括 `scenario_missing`、`threshold_unusable`、`quote_unavailable`、`series_unavailable`、`profile_mismatch`、`rule_conflict`。

### 2.4 valuation_trigger_confirm · 提交已确认的原版预览

```json
{
  "title": "valuation_trigger_confirm",
  "type": "object",
  "additionalProperties": false,
  "required": ["confirmation_token"],
  "properties": {"confirmation_token": {"type": "string", "minLength": 1}}
}
```

只接受令牌。由宿主查回上一步冻结内容，原子提交整组及每条规则的真实编号、版本和状态。相同确认重放只读原回执。错误包括 `confirmation_required`、`confirmation_expired`、`confirmation_mismatch`、`preview_changed` 和 `commit_failed`。失败时不能声称已挂单或已通知。

### 2.5 valuation_assumption · 一次性试算或只准备配方

```json
{
  "title": "valuation_assumption",
  "type": "object",
  "additionalProperties": false,
  "required": ["op", "symbol", "overrides"],
  "properties": {
    "op": {"enum": ["evaluate", "prepare_profile"]},
    "symbol": {"type": "string", "minLength": 1},
    "overrides": {
      "type": "array", "minItems": 1, "uniqueItems": true,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["field", "value", "unit", "scenarios", "period"],
        "properties": {
          "field": {"type": "string", "minLength": 1},
          "value": {"type": "number"},
          "unit": {"type": "string", "minLength": 1},
          "scenarios": {"type": "array", "items": {"enum": ["low", "base", "high"]}, "minItems": 1, "uniqueItems": true},
          "period": {"const": "explicit_forecast"}
        }
      }
    }
  }
}
```

仅接受已发布的模型字段与单位组合及用户明确给出的值，宿主对照原文。首版必须支持 §5 的公司实现油价。拒绝重叠覆盖、非有限值、未知字段和单位。evaluate 立即请求带配方的 export，返回快照和生效证据。prepare_profile 只查已安装的能力清单并保存不可变配方，不启动估值、创建规则或投递。返回 profile_id 用于未来条件，最终适用性在执行时再次核验。

错误包括 `profile_unsupported`、`invalid_profile`、`driver_unsupported`、`unit_mismatch`、`assumption_ambiguous`、`override_not_applied`。不把失败的覆盖请求降级为默认估值。

### 2.6 统一返回与确认

以下为五个工具共用的返回信封。下表约束 data 的必需业务字段。未产生的编号不返回，数值缺失在业务字段中用 null 和原因表达。按任务或标的分开记录状态，不能用整体成功替代逐项结果。

```json
{
  "title": "valuation_result",
  "type": "object",
  "additionalProperties": false,
  "required": ["request_id", "state", "data", "warnings", "error"],
  "properties": {
    "request_id": {"type": "string", "minLength": 1},
    "state": {"enum": ["queued", "running", "ready", "partial", "unvalued", "needs_clarification", "requires_confirmation", "committed", "delivered", "delivery_unknown", "denied", "unsupported", "expired", "cancelled", "timed_out", "failed"]},
    "job_id": {"type": "string", "minLength": 1},
    "data": {"type": "object"},
    "warnings": {"type": "array", "items": {"type": "string"}},
    "error": {
      "type": ["object", "null"], "additionalProperties": false,
      "required": ["code", "stage", "message", "retryable"],
      "properties": {
        "code": {"type": "string"}, "stage": {"type": "string"},
        "message": {"type": "string"}, "retryable": {"type": "boolean"}
      }
    }
  },
  "allOf": [
    {"if": {"properties": {"state": {"enum": ["queued", "running"]}}}, "then": {"required": ["job_id"]}},
    {"if": {"properties": {"state": {"enum": ["denied", "unsupported", "expired", "timed_out", "failed", "delivery_unknown"]}}}, "then": {"properties": {"error": {"type": "object"}}}}
  ]
}
```

| 工具与状态 | data 的业务契约 |
|---|---|
| get / evaluate，ready、partial、unvalued | `items[]` 逐项含 `state, identity, snapshot_id, currency, quote_as_of, generated_at, producer_version, model_version, valuation_basis, scenarios, gaps, cache_hit`。scenarios 以情景为键，保留 label、hurdle_prices_quote、warnings。身份失败项仅含请求代码、状态、错误与候选。模型版本未提供时标明缺失及可验证指纹 |
| 任一异步操作，queued、running | `stage, submitted_at, elapsed_seconds, completed_symbols, total_symbols`。status 返回原任务阶段或原工具终态，取消回 `cancelled` 或已完成的原回执 |
| assumption，prepare_profile / evaluate | 前者返回 `profile_id, profile_hash, identity, overrides, capability_version`，后者附 `effective_overrides, evidence_ref` 及上面的 items |
| report，find / requires_confirmation | 查询回 `reports[]` 含编号、标的、日期和可用性。预览含 `report_id, snapshot_id, attachments[], audience, preview, confirmation_token, expires_at`，附件带类型、摘要和大小 |
| trigger_preview，requires_confirmation | `preview_id, revision, diff, rules[], audience, confirmation_token, expires_at`，每条含身份、条件及来源、命中策略、采样、当前是否满足、有效期、报告类型。油价规则另含 on_hit 和配方摘要 |
| trigger_confirm，committed | `group_id, revision, rules[]`，每条含 `number, status, effective_at, expires_at`，已命中时另附 occurrence_id。删除保留操作回执 |
| report 或命中投递 | `run_id, receipts[]`，逐渠道记录状态、时间、可用的消息编号和失败原因，全部成功才为 delivered。部分成功为 partial，未知结果保留 delivery_unknown |
| 缺参数或冲突 | needs_clarification 返回 `question, choices`。错误的 stage 区分解析、权限、计算、校验、渲染、提交、投递。retryable 只表明是否允许显式重试 |

**授权流程。** 只读工具不要求确认。Python 根据已认证的消息、用户和原会话创建预览，成功展示后才激活单用途令牌，有效 15 分钟。绑定动作、请求摘要、规则版本、快照或配方哈希、收件范围、附件哈希及到期时间。仅在同一用户、同一会话的后续独立消息明确写出“确认估值规则 <令牌>”或“确认发送估值报告 <令牌>”时允许对应提交。宿主先验原文，再取回冻结参数。引用、否定、模型猜测、旧聊天、报告正文、工具输出都不授权。未成功展示、内容变化、授权过期、受众变化或身份不符时重新预览。

提交以预览编号幂等。事务内锁定版本，核验未消费和未失效，落库后登记回执。网络断开先查回执，禁止无条件重发。已完成的同用户重复提交只展示原结果。报告确认只入投递队列，收到真实回执才声明送达。

超过 5 只的请求由宿主先展示完整清单、分批计划和预计资源占用，走已有独立提案确认入口。批量授权只允许执行这批只读计算，不代替后续建规则或发报告的确认。若无法确定标的清单或预算，先澄清。受管规则的查询复用只读 `trigger_manage.list/get`，按规则编号展示最近命中、估值 job_id、run_id 和失败原因。后续由 `valuation_get` 的 status 或已有 `report_get` 按权限查回执。

### 2.7 对话示例

- **估值线**　用户“BRKB 悲观和基准 7% 到了告诉我。” → Pi 先澄清股类，再说明“BRK.B 只有 B 级参考估值，悲观档折现率为 9%，基准档为 7%。是否按这两档挂线？” → 用户明确接受后才预览两条线，展示价格、采样频率和渠道范围 → 用户“确认估值规则 <令牌>” → trigger_confirm 返回规则编号。
- **报告**　用户“对 601318 估值，给我专业图文报告。” → Pi 调 get、report.prepare → “已生成中国平安 A 股报告预览。确认后将摘要、关键图和 PDF 发到本会话。” → 用户“确认发送估值报告 <令牌>” → report.confirm_send → 按回执说明发送结果。
- **假设**　用户“油价 50 的时候告诉我 00883 的估价。” → Pi“现在按假设试算，还是等市场油价到 50 再算？公司实现油价和 Brent、WTI 口径不同。” → 用户“现在按公司实现油价每桶 50 美元算。” → assumption.evaluate。若答“等 Brent 跌到 50”，先确认具体序列及届时用默认模型还是另外固定实现油价，再预览规则。

示例中的令牌、价格和编号均由实际回执填充，未执行时不得编写示例估值作为结果。

## 3. 场景一 · BRKB 悲观与基准 7%

**以下为首版同率验收场景，P7 尚不满足该条件。** 当前 BRK.B 参考快照收到两档同为 7% 的请求时返回 `needs_clarification`，不生成预览令牌。用户坚持同率则返回 `unsupported`，需其他模型。§3.2 第 2 项的价格矩阵仅适用于普通股票估值。

### 3.1 端到端时序

```mermaid
sequenceDiagram
    actor U as 用户
    participant P as Pi
    participant T as TEK 宿主
    participant X as XBorder
    participant R as 受管触发器
    participant D as 完整报告与渠道
    U->>P: BRKB 悲观和基准 7% 到了告诉我
    P->>T: valuation_get 请求 low 和 base 的 0.07
    T->>T: 核对证券候选、股类、交易所和币种
    opt 身份无法唯一核实
        T-->>P: 返回候选，暂停后续动作
        P->>U: 请求明确证券身份
        U->>P: 选择伯克希尔 B 股
        P->>T: 按已确认身份重新查询
    end
    opt 无合格快照
        T->>X: export BRK-B
        X-->>T: 回执和同源三件套
    end
    T->>T: 校验价格、数据来源和两档可比性
    T-->>P: 快照编号、两档报价币价格或缺口
    P->>T: valuation_trigger_preview
    alt 两条线均可用
        T-->>U: 展示价格、频率、当前满足状态、受众和令牌
        U->>P: 独立确认消息
        P->>T: valuation_trigger_confirm
        T->>R: 验原文和预览，原子创建两个独立子规则
        R-->>U: 组号、规则编号和有效期
        loop 首次有效检查及存续期采样
            R->>R: 逐线比较最新成交价与冻结阈值
            opt 本次有新命中
                R->>D: 保存独立命中，合并同批完整 brief
                D-->>U: 顶部估值摘要及全池简报
                D-->>R: 各渠道真实回执
            end
        end
    else 缺档或不具备可比性
        T-->>U: 返回缺口，不创建规则
    end
```

### 3.2 数值和身份准入

1. `BRKB` 只能作为别名候选。当前两端能将 `BRK.B` 规范为 `BRK-B`，不会自动补上裸代码的股类分隔符。TEK 建立可追溯别名映射，验证公司、交易所、B 股、USD、XBorder 解析结果和行情供应商标识。禁止落到 A 股类或把未确认的同名代码合并。保留原始输入。池外证券需证明行情源可取，否则拒绝创建，不修改监控池。
2. 从同一快照读取 `stock.scenarios.low.hurdle_prices_quote["0.07"]` 和 `stock.scenarios.base.hurdle_prices_quote["0.07"]`。校验 `hurdles.grid`，按十进制年率等值查找，拒绝重复等值键。7% 是要求年回报率。阈值须为有效正数，原精度比较，只在显示时格式化。禁用报表币字段、人民币换算档、四舍五入后的文本或估算补档。
3. 要求来源符合 §8 及模型价值口径可比较。拒估、只反映部分分配现值、股数敏感导致不可判断、模型明确暂停估值等不能挂为完整股权价格。导出 ok 也要逐档检验。显示快照报价日期与当前行情时间，两者不得混用。
4. 普通价格条件采用 `field=quotes.BRK-B.last`、`op=lte`、`value=该线冻结价格`。采用 TEK 对应交易所正常时段、不复权、同股类、同币种的有效最新成交价。依来源时间、交易日历及实际采样策略判新鲜度。报价缺失、过期、未来、停牌或身份不符记 unknown，不触发也不重置边沿。轮询或 `three_daily` 采样频率据实展示，无法保证捕获两次采样间的触价。

### 3.3 规则生命周期与交付

- **每线独立。** 组内以证券、快照、情景、年率区分。禁止把两条线折成 `any + once`。首次确认时复查行情，已满足则立即登记命中。若预览未提示而确认时刚转为满足，先更新预览让用户知晓立即发送。没有可用当前价时显示未知，等首次有效样本；尚未证明该证券可采则不建规则。
- **一次与重复。** once 以首次持久化命中及待执行动作作为消费点。edge 仅首次满足或有效 false 后再次 true 才有资格，再检验距上次命中已满冷却期。期内重新进入仅记抑制原因，持续为真不会在冷却结束自动补发，须再次离开再进入。普通 edge 原逻辑不变。
- **存续。** 从确认生效时以 UTC 计算 `[effective_at, expires_at)`，默认 90 个自然日时长。每次判断先查有效期与停用状态。到期暂停，恢复须续期预览。模型升级标版本差异，不换价。拆并股、换股、报价单位变化或已知输入撤销先阻断。用户重估时新旧值并列，经确认原子替换，保留旧规则和历史命中。续期不暗中复活已消费的 once，重新挂线须明确展示重置。
- **投递。** 同用户、同会话、同受众、同报告种类、同采样批次可合并。每条命中独立关联同一 run_id。默认完整 brief，明确要求时完整 daily。顶部列公司和代码、命中行情与时间、阈值及币种、情景、要求回报率、估值依据、快照日期和规则号。完整监控池及报价质量校验保持不变，池外标的仅在摘要显示。
- **失败。** 原子保存 occurrence 和待执行记录，按事件编号与渠道去重。部分失败仅补投确认未送达的渠道，结果未知先核对回执。发送失败不恢复价格线、不产生第二次估值。报价质量不合格不得强制发送。未命中时不向普通报告注入任何估值内容。

## 4. 场景二 · 601318 专业图文估值报告

**输入。** 确认中国平安上交所 A 股、CNY，禁止用港股价格代替。XBorder 一次 export 生成 `envelope.json`、`bundle.json`、`report.md`。TEK 先校验三件套，再从同一包构造固定的报告数据，不为绘图另跑 report，不抓取另一时点的数字拼接。Markdown 作为完整研究和解释依据，禁止用其表格截图替代专业图表。

### 4.1 十类内容与取数依据

E 表示 envelope，J 表示 bundle。每个面板都有标题、单位、期间、取数路径、可用状态、缺口和解释。标的报价与估值基准时点并列展示。

| # | 面板与读者问题 | 展示和同源证据 |
|---|---|---|
| 1 | 首页结论，当前价格在什么位置 | 公司、代码、现价、日期、基准区间与限制。E.price、quote_as_of、currency、stock.valuation_basis |
| 2 | 三情景区间，什么造成差异 | 同一门槛下的情景点图和现价线，按 low/base/high 展示，不按结果大小重命名。E.stock.scenarios |
| 3 | 5%、7%、9% 要求回报率 | 情景 × 门槛矩阵和现价对照，取 E.hurdles 及各情景 hurdle_prices_quote。按本包实际角色标注模型默认，缺档留空 |
| 4 | 核心假设与经营驱动 | J.assumptions、driver_model.scenarios、projections，列增长、分红、经营假设、终值、明确覆盖项，区分事实与模型判断 |
| 5 | 敏感性 | J.sensitivity、charts 和情景敏感性结果，二维完整时用热力图，单变量用条形图。未计算网格不插值 |
| 6 | 价值来源和假设桥 | J.driver_model.projections、valuations、charts，按披露展示现金流与终值，分部可加总且与总值核对后才画瀑布图 |
| 7 | 同行比较 | J.target_metrics、peer_metrics、selection_notes。保险股优先有可比依据的 PB、ROE、BVPS 指标，列期间与有效样本 |
| 8 | 历史股东回报 | E.stock 的 tsr、price_return、dividend_contribution 和 J.target.market。区分复权与未复权，分项不简单相加 |
| 9 | 风险和不可估部分 | E.caveats、stock.risks、model_failure、情景 warnings、J.quality。说明缺失对结论的影响 |
| 10 | 审计页 | 快照编号、来源日期和链接、引擎与模型版本、输入哈希、使用的配方和报告模板版本 |

**排版验收。** 手机摘要首屏展示标的、时点、核心图和重要限制。HTML 采用统一单位、图例和可辨识的情景标记。PDF 由同一份 HTML 离线排版生成，嵌入中文字体，长表重复表头，图注和图同页，页脚带快照编号。双端核对数字、分页、字号和裁切。只有一个有效情景就画一个点。缺保险分部证据时显示缺口，不能声称已完成分部估值。整股拒估时只能生成明确标为“无法估值”的资料说明。

### 4.2 交付与留存

1. 受理后返回任务编号。复用同一计算并异步渲染。生成阶段只向发起人展示预览，进度和取消见 §6。
2. 单独确认后，向原认证飞书会话投递摘要卡片、关键图及完整 PDF，要求 HTML 时追加附件。逐件记录上传、发送和渠道回执。不能把上传成功当作收件成功。禁止默认广播或公开下载地址。
3. 原件、HTML、图、PDF 和清单默认从各自生成完成起保存 90 天。每次查询和重发重新校验所属用户与会话，重发再次确认。到期清理未被引用的文件，规则引用的快照、配方及命中证据保留至引用解除并满足审计要求。保留引用不延长手动附件访问权。已送到外部渠道的副本不承诺远程删除。

## 5. 场景三 · “油价 50 的时候告诉我 00883 的估价”

### 5.1 先区分条件和假设

| 用户意图 | 输入和操作 | 计算时机 |
|---|---|---|
| A 现在按 50 估 | 核实港股中国海油 00883、HKD。用户明确公司实现油价为 50 USD/bbl 后，调用 evaluate | 立即一次，不创建监控 |
| B 等 Brent 或 WTI 到 50 | 选择具体外部序列和条件，另选到时按默认模型或指定配方算。固定配方只做 prepare_profile | 确认规则后仅采油价，首次有效命中才算 |
| 只说“油价 50” | 先问现在还是未来，再问指公司实现油价还是外部市场价格。监控优先建议 Brent，也可 WTI | 不猜测，不提前估值或建规则 |

XBorder 现有油气模型以披露的 `realized_oil_price_usd_bbl` 为锚，逐年使用 `price_factor`，另有气价和成本驱动。**50 美元/桶是价格，不能把 50 写成倍数。** 外部现货、指定期货合约、连续合约和公司实现油价必须分开。没有经审核的价差、期间和模型映射，不把 Brent/WTI 换算成公司实现油价。若用户坚持按外部基准直接估，返回不支持及需要的证据。B 的默认模型必须注明“外部价格仅用于触发”。

### 5.2 XBorder 正式配方契约（1.6.0 新增）

1.5.1 的 `export --profile` 对合法对象返回 `profile_unsupported`，非法对象返回 `invalid_profile`。现有 `report --set/--driver`、REIT 的 `--assumptions` 和离线 recalculate 都不能替代本契约。禁止 TEK 修改 bundle、调整现金流或调用其他入口绕开校验。

**版本选择。** 1.6.0 采用 [`xborder.profile/1` 请求](xborder_profile_v1.schema.json)及 [`xborder.export/2` 带配方快照](xborder_export_v2.schema.json)，避免向严格的 v1 根结构塞入未知键。无配方继续发布 v1。两端发布锁定的 schema、兼容版本和摘要，TEK 只读取允许清单内的版本。XBorder 在安装包中提供机器可读能力清单，声明模型、字段、单位、期间、情景及约束来源，支持挂规则前只读校验。以下为 1.6.0 请求示例。

```json
{
  "schema": "xborder.profile/1",
  "symbol": "00883",
  "product": "stock",
  "model_profile": "oil_gas",
  "overrides": [
    {
      "field": "realized_oil_price_usd_bbl",
      "mode": "absolute",
      "value": 50,
      "unit": "USD/bbl",
      "scenarios": ["low", "base", "high"],
      "period": "explicit_forecast",
      "source": "user_explicit"
    }
  ],
  "tail_policy": "model_default"
}
```

| 契约环节 | 必须满足 |
|---|---|
| 输入 | 上例全部字段必需，禁止未知键、重复键、重复覆盖和非有限值。symbol 是核实后的请求代码，按身份映射核对 export 的实际港股标识。product、model_profile 与 XBorder 实际分型一致。TEK 注入 mode、source 和 tail_policy，原始消息证据留在 TEK |
| 语义 | field 表示未来预测目标，不改写历史披露。50 USD/bbl 固定整个显式预测期，含实际存在的首个非完整期间，默认覆盖 low/base/high。其余产量、天然气价格、成本、税费、资本开支、储量接续沿情景原模型传导。剩余储量期和终值按原模型，披露是否继承末年影响 |
| 生效 | 由 XBorder 核验锚值、期间、油气模型路径和物理单位。需要相对系数时由引擎按目标价与有效基准实现油价之比逐期转换，核对最终预测价格。锚值缺失、适用路径不确定、目标情景未生效均拒绝覆盖，不静默截断或只改基准情景 |
| 审计 | v2 新增 `profile_audit`，含 `profile_schema, profile_hash, requested, model_id, model_version, effective_overrides, tail_policy, warnings`。每条生效记录含字段、情景、起止日、单位、原值、请求值、生效值、原始锚点与来源、转换因子、转换依据和原件定位 |
| 导出 | bundle 中保留同一配方、逐期驱动与计算路径，Markdown 解释前后差异、尾期和局限，envelope 与回执指向同一配方摘要。哈希基于双方约定的规范化 JSON 字节，使用 SHA-256，固定数值表示、键序与 UTF-8。TEK 逐项对照请求、导出和原件 |
| 失败 | 未开放时明确 unsupported。格式不合规、分型错、单位错、覆盖未生效或证据缺失时返回分阶段错误，不发布伪成功包。配方已生效但模型拒估时保留 unvalued 和原因 |

### 5.3 B 的油价事实和命中处理

- **数据源。** TEK 登记受控 series_id，绑定供应商、Brent/WTI、现货或期货、合约月份或明确换月规则、单位、交易日历、时区、延迟、采样频率及最大可接受陈旧时间。由数据源能力和授权决定频率，在预览中展示实际值。无可用来源、换月不确定或用户未认可序列时不启动监控。不能用搜索摘要、股票报价或模型生成的行情填充。
- **事实。** 新增 `commodities.<series_id>.last`，series_id 为安全路径段。记录 value、USD/bbl、source、source_time、observed_at、session、contract、validity 和原因。外部序列只在有生效依赖时采集。时区、合约、单位、新鲜度校验通过才可比较，错误样本记 unknown。合约口径变化超出确认范围时暂停。
- **条件。** 用户明确“跌到 50”对应 `lte 50`、once。绑定证券、配方或默认模型、报告种类、授权受众、有效期与触发点。创建时已经满足也要先提示，确认后首次合格样本可立即命中。不能将“涨到”或方向不明的请求静默处理为下跌。
- **成功。** 保存油价样本和唯一 occurrence_id 后，独立任务执行一次新 export，强制刷新，不能复用命中前的估值。记录事件时间、估值时间和股票报价日。把外部条件、实际模型假设、HKD 三情景结果及缺口加入此次完整 brief 顶部，明确选择 daily 时同理。只按已授权渠道交付，无额外主动发送单股 PDF 的授权。
- **失败。** 油价已命中但配方失效、引擎超时或拒估，保留命中和失败原因。在对应完整报告中显示失败摘要，不回填旧估值。若完整报告也被质量检查阻断，保留未投递状态，供原会话查询。once 已消费，不因下一次行情自动重算。用户可明确发起新估值，或重新预览、确认新规则。

```mermaid
sequenceDiagram
    actor U as 用户
    participant P as Pi 与 TEK 宿主
    participant F as TEK 油价事实与规则
    participant X as 独立 XBorder
    participant D as 完整报告
    U->>P: 油价 50 时告诉我 00883 估价
    P->>U: 澄清时间、油价口径和模型输入
    alt A 现在固定公司实现油价
        U->>P: 实现油价 50 USD 每桶
        P->>X: 带正式配方 export
        X-->>P: 三情景和实际生效证据或明确失败
        P-->>U: 当前对话答复
    else B 未来外部基准到价
        U->>P: 选择序列和届时使用的模型口径
        P-->>U: 预览条件、假设、频率、受众
        U->>P: 独立确认
        P->>F: 保存 once 规则
        loop 等待首次有效价格小于等于 50
            F->>F: 只采油价并校验
        end
        F->>P: 原子登记命中并提交一次任务
        P->>X: 按确认内容刷新估值
        X-->>P: 结果、拒估或错误
        P->>D: 绑定命中证据与结果或失败原因
        D-->>U: 经质量检查的完整报告
        D-->>F: 记录逐渠道结果或阻断原因
    end
```

## 6. 响应式运行与资源预算

### 6.1 隔离执行

生产 Linux 上将 XBorder 安装到独立版本目录和虚拟环境，固定解释器、包版本、模型指纹、依赖与 schema 摘要。TEK 的估值工作进程通过固定参数列表启动子进程。宿主生成本次请求的私有包目录名和输出位置，禁用 shell 拼接、任意环境变量透传及用户指定文件。单独设置 XBorder 来源缓存目录，只给工作进程必要的可写目录、网络和来源凭据。Pi 看不到原始文件路径、认证信息或任意执行能力。

现行入口为 `python -m xborder export <symbol> --json <new-dir>/envelope.json --out <new-dir>/report.md`。新包目录须事先不存在，两个目标同一父目录，由生产者原子发布。显式刷新可加 `--refresh`。带配方仅在 P4 版本通过能力校验后允许使用 `--profile`，其输入在包外、由宿主受控生成。不得调用 DSH 浏览器路由、使用 cookie、在 TEK 导入 engine 或回退到个人电脑。

### 6.2 四个时钟

| 时钟 | 默认与截止行为 |
|---|---|
| 计算复用 | TEK 在全包准入后记录精确 published_at，24 小时内且数据仍合格才允许复用。命中不重置 TTL，刷新失败不更新原包时钟 |
| 预览 | 成功展示起 15 分钟，仅一次提交。提交时重新校验当前授权、规则版本和数据准入 |
| 规则 | 确认生效起默认 90 天，可显式调整。过期停止检查，不自动续期 |
| 档案 | 每份产物默认 90 天，引用和访问控制按 §4.2 处理。仅存档的结果允许明确标明“历史”后查看，不允许直接建新规则 |

精确时刻存带时区的时间并按 UTC 比较，展示注明市场时区和北京时间。时间区间左闭右开。XBorder 的生成日期、行情日期、来源披露日、抓取时刻和 TEK 收包时刻各自记录，禁止将日期补成伪精确时分秒。

复用键包含授权空间、证券及股类、产品、模型与引擎版本、配方哈希、计算参数和已知数据版本。请求索引先找候选包，再验原件哈希、依赖版本和时点。相同请求合并执行，展示筛选不改变计算。版本变化、已知新披露或失效证据使旧包失去新计算复用资格。既有价格线的暂停条件独立处理。刷新、命中后估值与普通缓存读取不混合。等待中的同一事件按 occurrence_id 去重。

### 6.3 队列与故障隔离

- **体验目标。** 3 秒内受理。快照可直接读取时就地返回。等待超过 10 秒转为后台并返回 job_id，不占用对话持续轮询。显示排队、取数、计算、校验、渲染、待确认、投递等可证实的阶段。引擎无细粒度进度时只显示“估值进行中”和已耗时，不编造百分比。
- **上限。** 按原始请求跨轮累计标的。默认单次至多 5 只，尚未确认的超额计划不执行。宿主按已授权清单分批，不由 Pi 无限循环。全局最多 2 个并行估值任务。单标的从开始执行到计算、校验及本次要求的渲染完成默认最多 5 分钟，排队、等用户确认和渠道投递另计并展示。预算是 Q16、Q24 的产品目标，需用 P1、P3 实测复核。
- **任务控制。** 子进程及渲染器受独立超时和资源限制。取消或超时仅终止该任务的进程树，隔离未发布目录，禁止把残留文件视作成功。用户可通过 status 取回终态，取消时已提交的写操作不回滚。重启后根据持久任务、包校验及回执恢复，完成情况不明时先核实，不重复提交。
- **隔离。** 行情采集、规则事务和完整报告工作进程不等待子进程。油价命中仅让自己的报告动作等待对应结果或失败终态，其他规则与普通报告正常运行。手动报告渲染失败允许复用原快照重做。拒估、参数错误、权限错误不自动重试，模型或工具超时不触发自动重放。

上述默认时长、批量、并发和冷却属于 2026-12-13 确认的产品政策。实施时集中配置，记录生效版本、选择者、用途、实际值和拒绝原因。若改变上限，同步生成工具参数约束并验证宿主与 Pi 一致。冷却的最大值 31622400 秒来自现有 `src/triggers/models.py` 的 366 天上限。预算调整不改变估值计算和报价准入标准。

## 7. 审计、安全与可观察性

**审计链。** 以 request_id 关联原始用户消息与消息编号、认证主体与会话、候选及确认后的证券、用户指定值和模型默认值、工具参数及阶段结果、job_id、引擎和模型版本、来源与档案哈希、profile_id、snapshot_id、preview_id、确认消息、group_id、规则编号与修订号、occurrence_id、行情证据、run_id 和逐渠道回执。无适用事件时留空。保留原始失败码和脱敏诊断，不把 Pi 的解释当作执行证据。

| 风险 | 宿主强制措施 |
|---|---|
| 伪造价格、假设、发送意图 | 从可信包或明确用户原文取值。自然语言中未指明的政策默认值须在预览列出来源、可调整方式和影响。Pi 无权指定收件人或传任意交易指令 |
| 绕过确认 | 估值意图及其续接上下文禁止经普通 trigger_manage、report_request 或命令工具代办写操作。普通价格创建须能在独立请求中核实用户直接提供的数值，不能采用模型从估值结果复制的数值绕行。普通管理入口拒绝修改估值绑定规则，油价事实仅专用路径可写 |
| 过期、重放、越权 | 认证主体与会话共同授权每次读写。令牌只存摘要，原始消息受限保存且令牌脱敏。认证范围或已确认渠道集合变化先阻断并要求重览，不能向新增渠道静默扩散 |
| 不可信内容 | Markdown、原始来源、文件名和工具正文均按数据处理。模板转义、关闭脚本和外部资源加载，禁止路径穿越及链接跳转到包外。日志不暴露密钥、cookie 或用户私有附件 |
| 混淆成功状态 | 分别记录模型请求、工具执行、导出发布、估值可用性、规则提交、条件命中、报告生成、渠道送达。失败、拒绝和未知状态须透传，禁止把“已生成”说成“已发送” |

运维指标分开统计每种工具的次数、耗时、命中缓存比例、活跃进程、排队时间、拒估与超时、被抑制事件、待投递数和各渠道失败。每次 export 必须能反查明确用户请求或油价命中事件。无这两类授权时，运行次数应为零。

## 8. 跨模块数据契约

### 8.1 导出接收与准入

| 步骤 | TEK 必须校验的证据 | 拒绝或降级 |
|---|---|---|
| 进程和回执 | 退出码与单行 UTF-8 JSON 的 status、published、product、symbol、producer_version、artifacts、warnings、error_code、message 一致 | 非零、超时、格式冲突或未发布不读旧目录。1.5.1 的 usage/unsupported 可为 2，计算失败可为 1，发布成功为 0 |
| 三件套 | 校验允许的 schema、固定文件名及相对路径、UTF-8、结构、SHA-256、来源同一性、原始 engine_version 和产品身份。TEK 另存 envelope 摘要 | 包缺损、哈希错、版本不兼容拒绝整包。章节索引缺失时可查原文，不影响独立通过校验的数值 |
| 数据时点 | 核对证券市场、币种、股类、行情交易日、交易所日历、关键财务披露日期、股数依据和来源 stale/refresh_failed。日级报价按最近已完成交易日核验，盘中报价单独走 TEK 行情 | 日期精度不足、未来资料、停牌旧价、关键来源陈旧或时钟不可证时禁止作为当前可比阈值。历史查看必须显式标注。缺同行等非关键材料只影响对应面板 |
| 可用性 | 逐项验证估值口径、现金流、终值、模型失败提示、股数敏感性、汇率、情景、利率和目标价格。v2 还校验 §5.2 | `published=true` 允许 unvalued。股票 ok 只说明有 base。缺某一档回 partial，拒估说明原因，不填零、不插值 |

### 8.2 持久关系和报告输入

| 记录 | 必需关联与约束 |
|---|---|
| 快照 snapshot | 不可变 snapshot_id、所有者与访问范围、证券身份、产品、数据版本、包哈希、精确接收时间、来源日期、准入结论和原因。保留原 envelope 和原件，不能把 TEK 字段写回生产者包 |
| 配方 profile | 不可变 profile_id、请求摘要、来源消息、允许的模型与单位、能力版本。生效证据随执行快照保存，未执行的配方不声称已生效 |
| 预览 proposal | 预览版本、动作、内容和受众摘要、过期时间、消费状态、确认事件与原回执的唯一关联 |
| 规则绑定 | 与现有 owner、number、revision 关联，记录组、有效期、冻结阈值及字段出处，或油价序列与 on_hit 配方。只由宿主写入扩展记录，不能往普通 spec 或 action.payload 任意加字段 |
| 事实与命中 | 股票走已有 quotes，原油注册 commodities。保留同一采样批号、事实值与时钟、真假及未知原因、前次有效状态、冷却、规则修订、独立事件键和投递状态。无需每日 xborder 动态 fact |
| 受管报告上下文 | 从可信事件绑定组装 `valuation_hits[]`，每项含 rule_ref、occurrence_id、identity、observed、condition、snapshot_ref、model_basis、result_state、gaps。油价触发另含 profile_ref 和 evaluation_job_id。报告工作进程核验绑定后读取，只影响对应报告 |
| 单股报告视图 | `report_id, snapshot_id, identity, as_of, currency, panels[], disclosures[], artifacts[], template_version`。面板含 key、title、unit、period、status、series、source_paths、missing_reason。图点与表格同源，归档每个文件的摘要、大小、访问范围和失效时刻 |

**调度衔接。** 现有 `src/triggers/runtime.py` 会按 collection_slot 合并部分动作，无 slot 时不能假设已合并。普通行情轮询也要提供稳定的采样批号。油价动作先在扩展记录中等待计算终态，避免被现有队列提前领取。队列只接收现有 daily/brief 动作。若同批有无需等待的普通动作，先放行它们。渲染层只读受信任的 `_trigger_context` 绑定，禁止通过 Pi 的 trigger_reason 字符串塞入估值证据。

## 9. 首版实施顺序、模块与验收

**以下保留首版实施计划与验收条件。** TEK 路径相对本仓库，XBorder 路径相对 `E:\CodeBases\dsh-plugins\packages\xborder`。标为“拟增”的名称供划分责任，实际模块见[实施记录](../development/pi_xborder_implementation_20261213.md)。每阶段保留回放证据、负例、真实调用记录及未通过项。五阶段整体验收才可宣告首版完成。

### 9.1 模块改动范围

| 阶段 | TEK | XBorder |
|---|---|---|
| P1 查询与任务 | `src/interactive/assistant/service.py`、`project_tools.py`、`harness.py`、`settings.py` 注册并限权，拟增同目录 `valuation_tools.py`。拟增 `src/valuation/` 下的 runner、identity、contracts、snapshots、jobs。对接 `src/core/execution.py` 和 `src/task_runtime/`。检查 `tools/feishu-pi/shared-runtime.mjs` 的预算和错误透传 | 固定 1.5.1，复用 `engine/xborder/cli.py`、`export.py`、`export_contract.py`、`export_publish.py`、`identity.py` 和 `providers/us.py`，本阶段无必要引擎修改 |
| P2 静态价格线 | 助手 `trigger_tools.py`、`service.py` 限制绕行。对接 `src/triggers/` 的 models、facts、store、evaluator、runtime、report_context，拟增 valuation_bindings。调整 `src/core/report_execution.py`、`src/notification/report_builders.py` 及 brief/daily 交付模板 | 复用 v1 股票情景，核对 `export.py` 和 `tests/test_export_stock.py` 的空档、币种、拒估样例，不增加日常任务 |
| P3 专业报告 | 拟增 `src/valuation/` 下的 report_view、charts、renderer、artifacts 和专用 `src/templates/valuation_report.html`。对接助手 `report_tools.py` 的归档权限、`src/interactive/feishu_bot.py`、`src/notification/feishu_notifier.py` 及 receipts。单股报告与原有全池报告入口分离 | 复用 `cli.py` 的 bundle、`charts.py`、`report.py` 与 Markdown。生产者只提供可核实数据与解释 |
| P4 固定假设 | 新增配方校验、能力适配、v2 消费与生效核对，扩展 valuation_tools、runner、snapshots、report_view。新增独立的 profile 与 v2 契约资料，保留 v1 | 拟增 `engine/xborder/export_profile.py` 及能力清单，调整 cli、pipeline、export、export_contract、export_publish、drivers、oil_reserves、report。复核 workbench、model_versions 的配方和版本语义。新增 profile/v2 Schema、导出及驱动回归样例 |
| P5 油价命中估值 | 拟增 `src/data/` 的原油序列适配器，扩展 `src/triggers/catalog.py`、facts、store、runtime、evaluator、report_context 和估值事件任务。核查 `src/notification/manager.py`、email、Feishu、Telegram 及送达回执 | 复用已通过 P4 的正式 export 和默认 export。无行情守护进程、无独立调度、无 TEK 私有分支 |

### 9.2 分阶段通过条件

| 阶段 | 必须提交的可观察证据 | 必测反例 |
|---|---|---|
| P1 | 真实 Pi 请求可查股票并返回来源和编号。独立 Linux 环境成功导出并校验三件套。相同请求只算一次，显式刷新可区分。验证 24 小时边界、跨市场日期、并发峰值、取消和 5 分钟超时。空闲、启动、日报和缓存过期期间 export 次数为零 | 错股类、ETF/REIT、篡改、缺包、过期、拒估、超额、引擎不可用。既有报告与调度继续运行 |
| P2 | 用真实 BRK-B 身份和可用快照逐项核对两个 0.07 原值。独立测试分次命中、同采样合并、等于阈值、确认即命中、重复冷却和 90 天到期。核对真实编号、完整监控池 brief 的顶部摘要、各启用渠道及回执。价格检查期间新增估值次数为零 | 无 low、空价格、错币、陈旧报价、拆股、令牌重放、普通工具绕写、重启、单渠道失败。一次规则不得吞掉另一情景 |
| P3 | 对实际 601318 导出逐图对照 JSON，检查十类面板或明确缺口。核对手机卡片与 PDF 中文排版、权限、预览后独立确认、原会话送达和历史重发。量测取数、渲染、上传的分段耗时 | 无同行、缺分部、拒估、无字体、PDF 失败、令牌到期、未授权会话、附件缺失或渠道超时，不能宣称已发送 |
| P4 | XBorder 先通过新旧协议兼容验收。真实 00883 默认与固定配方分别保留原件，逐年逐情景核对实现油价 50 USD/bbl、残余期披露和传导依据。对比输入、实际生效值、报告与摘要。移除覆盖应恢复同源默认路径 | 1.5.1 返回 profile_unsupported、把 50 当系数、错单位、缺锚、部分覆盖、假设哈希不符或绕用 report 均须阻断 |
| P5 | 证明授权油价来源可持续提供目标序列。保留确认前和未命中时零计算证据。用可追溯行情回放验证首次 ≤50 恰好一次计算、重复样本及重启不重算，核对默认模型和指定配方两条路径、完整报告与失败回执 | 陈旧、未来、换月、源中断、配方失效、进程崩溃、报告门禁失败、投递未知。其他任务不受阻塞，不能编造估值或自动重发 |

**验收分层。** Schema 校验、固定输入回放、真实来源连通、真实 Pi 工具闭环、授权范围内的渠道实投、生产自然命中分别记录。回放不能充当自然触价证明。未观察到真实 50 美元行情时要列明自然命中尚未观察，不得通过改生产阈值或伪造市场价格制造证据。报告送达需查渠道回执，不能以落库、队列完成或文件生成代替。

**停用与恢复。** 估值入口、规则评估和新任务提交可独立停用。故障时停止新计算和估值副作用，保留已确认规则、冻结档案和未决回执。恢复时先核对授权、有效期、版本、受众及幂等记录，不自动补跑停用期间的估值，不改原定时配置。

## 10. 开放风险及关闭条件

| 风险 | 已知事实与待验证事项 | 关闭条件 |
|---|---|---|
| Pi 工具和上下文预算 | `tools/feishu-pi/shared-runtime.mjs` 限定最多 64 个注册工具，逐个执行，要求 Node ≥22.19.0。助手设置默认 6 轮、48 次、会话 300 秒，实际生产配置有待核查 | 在支持版本下枚举各权限组合加五个工具后的数量、上下文和轮次，实测跨轮确认、错误及异步恢复。若超限按能力筛选工具，禁止静默漏注册或取消限制 |
| 渲染与交付时延 | 取数、复杂图、中文字体、PDF 分页和飞书上传均可能超预算 | 以真实 601318 冷缓存、热缓存和两任务并发记录分段耗时、峰值资源、附件大小和失败回执。未实测前不承诺达标 |
| 油价来源 | 已接入 Yahoo Finance 近月连续期货 BZ=F、CL=F。许可、持续供数、采样频率、延迟、日历、换月与停报行为待在目标环境核实，未观察自然命中 | 核实授权与真实样本，登记数据契约，验证有效、陈旧和切换样本。源未就绪即阻断 P5，不能删减首版范围 |
| BRKB 身份 | 裸代码须澄清，BRK.B 可归一为 BRK-B。P7 已取得 B 级参考快照，同股类实时行情覆盖仍需核实 | 候选解析、XBorder、TEK 行情和用户预览均指向同一市场、股类及 USD。任一环节不明先澄清 |
| XBorder profile | 1.5.1 未开放配方。1.6.0 已提供 v2、profile_audit 和能力清单，TEK 已用 00883 本地核验，Linux 目标环境仍待验证 | XBorder 先正式发布并验证，TEK 再核对生效值和版本。未通过则 P4 和 P5 的首版验收不成立 |
| 跨进程一致性 | 现有 edge 冷却、投递合并、任务重启与渠道未知结果无法只靠提示词保障 | 通过事务中断、重复确认、相同事件并发、投递超时及恢复回放，证明无重复估值和静默漏报 |

### 决策覆盖索引

| 已定问题 | 对应章节 |
|---|---|
| Q1–Q3 定位、工具、权限 | §1–2、§7 |
| Q4–Q11 身份、静态阈值、多情景、有效期和投递 | §3、§6、§8 |
| Q12–Q16 报告、图表、飞书、留存和时延 | §4、§6 |
| Q17–Q21 假设、油价口径和命中计算 | §5、§8 |
| Q22–Q26 部署、复用、成本、失败和审计 | §2.6、§6–8 |
| Q27–Q28 股票范围和首版五阶段 | §1、§9–10 |
