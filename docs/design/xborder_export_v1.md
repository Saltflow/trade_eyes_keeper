# XBorder 1.4 统一导出字段 · xborder.export/1

2026-12-12 · 设计稿 · [Schema](xborder_export_v1.schema.json) · [股票](fixtures/xborder_export/stock.json) / [A 股 ETF](fixtures/xborder_export/etf.json) / [公募 REIT](fixtures/xborder_export/reit.json) · [整合设计](xborder_integration.md)

**一个导出包对应一次计算、一只上市证券、一份配方。** 先读 `product`，再读同名且唯一的对象。日报和 Bot 可从小快照读价格与可用性，查依据时打开同包原始 JSON，查完整结论时定位原文。快照是本文定义的投影，1.4 CLI 本身没有 `xborder.export/1` 命令。本设计不引入新服务、模型、自动交易或生产规则。

| 实例 | 实际可读结果 | 不能据此作出的判断 |
|---|---|---|
| [1088.HK 中国神华](fixtures/xborder_export/raw/stock.md) | 12 月 11 日报价 39.30 HKD，基准 7% 对应 36.02996 HKD，`hold`，需跌 8.32%，当前价 IRR 6.37% | 财报币是 CNY，不能拿 30.62547 CNY 和 39.30 HKD 比。七年显式展示不代表煤炭现金到第七年终止 |
| [510880.SS 红利 ETF](fixtures/xborder_export/raw/etf.md) | 12 月 11 日每份 3.412 元，跟踪 000015，基准 7% 对应 3.27230 元，`hold` | 三档 IRR、隐含折现率均空。悲观、乐观有价格，但 `zone=unknown`。企业驱动状态不可用不妨碍指数估值 |
| [508091 华夏凯德消费 REIT](fixtures/xborder_export/raw/reit.md) | **主口径为年化可供分配率（TTM）5.59%**（2025-10-01 至 2026-09-30，`reported_ttm`）。未来十二个月条件预测为 5.03%。1.5.0 实跑，`conditional` | 历史实派 4.40%（非 TTM、未年化）仅作补充。Yahoo 缓存报价已过期，未经交易有效性核验。历史评估 6.3925 元/份不能填 NAV 或现价 |

## 1. 核对范围与取数规则

源码基线为 `E:\CodeBases\dsh-xborder`，`main`，`5f3bc5b2fb4ed1bb0cddf2f1e6b5ee6e0c3edb63`，`package.json` 和 `pyproject.toml` 均为 1.4.0。以下源码位置均相对该提交，Python 文件在 `engine/xborder/`。面板依据 README、`index.js` 的 `summarize`、`client.js` 的组件调用和显示条件静态核对，未启动 DSH。旧 `xborder_01088_HK_20261126_research.json` 为 1.2.1，未参与生成或验收。

**1.4 的 `xborder.export/1` 字段契约不变。** 股票和 ETF 由仓库 1.4.0 生成，508091 由已安装的 1.5.0 生成。仓库 1.4.0 尚无这项 REIT 报价备源修复，须实现或移植后才能复现相同的切换行为。

| 入口 | 判别和原始形状 | 取证位置 |
|---|---|---|
| stock | `report` → `_bundle_json`，`schema_version=2`，`engine_version=1.4.0`。行业模型、短历史或未建模可能只返回资料 | `cli.py:57–334`、`pipeline.py`、`report.py:2257` 起、`valuation.py:evaluate/classify_price`、`history.py`、`models.py`、`risk.py`、`diagnostics.py` |
| etf | 同版 bundle，核对基金身份与 `etf_metrics`，有效估值为 `etf_index`。失败可为 `unavailable`，不能只凭此枚举、非空 metrics 或代码前缀分型 | `providers/etf.py:450` 起、`pipeline.py:34–411`、`report.py:1955–2236`、`client.js:3347–3445` |
| reit | 身份核验后 `report` 和 `reit` 都调 `reit_workbench.load`，`instrument_type=reit`，`schema_version="reit-valuation-3"`。前者写 Markdown 和 JSON，后者写 JSON、向 stderr 打摘要。冻结输入另有 `reit-data-1` | `cli.py:241–265,470–516`、`reit_workbench.py`、`reit_valuation.py:199` 起、`reit_metrics.py`、`reit_math.py`、`reit_report.py`、`index.js:273–323`、`client.js:4511–4794` |

- 股、基没有可靠的统一根级 `instrument_type`。结合本次解析的证券身份、产品分支与载荷交叉核对。`target.company` 保留前导零处理后的原值，REIT 用 `code` 加 `fund.exchange`。TEK 按整合设计 D 做上市证券映射，不凭名称合并 A/H。核电上市前评估锚即使出现在 `industry.tier2.anchors` 也只作背景，不套 CLI 遗留的 `pre_listing_appraisal` 打印分支。身份未确认、分型冲突、CLI 失败且无有效包时拒收。
- `direct` 为原始 JSON 确有该项，可改名、选列或转录。`derived` 必须有下表给出的公式或确定性定位规则。`report_only` 只能读原章节或引用相应文字。`not_in_1_4` 表示此版报告包没有可消费值，包括仅在交互会话里的状态。取法针对能力，实际值仍可能缺失。
- 矩阵中的 `J.` 从 `artifacts.raw` 解压后的根开始，点分隔字段，方括号整体为一个键。`M` 指 `artifacts.markdown`。`J` 的明细是 **1.4 读取路径**，按版本识别、只读、可缺，不把整个 workbench、图表对象或原始调试数据复制到稳定字段。Host 的 `summary` 别名、默认值和压缩结果不作为第二数据源。
- 缺键代表未提供或不适用，`null` 代表有槽位但无值，`[]` 和 `{}` 只说明本包没有行。保留真实的 0、负收益、`false`、`unknown` 与拒绝原因。空串、非有限数、布尔值冒充数字、币种冲突都不能变成有效数值。原始 REIT 证据有十进制字符串，仅按字段定义精确解析，原件不改。展示可四舍五入，比较用原精度。

## 2. 字段字典

**94 个字段定义**，公共 25，股票和 ETF 共用 19，股票另 8，ETF 另 11，REIT 另 31。按叶字段模板计，标量数组和标量映射各计一项，对象数组或对象映射按一条记录的叶字段计，容器不计。Markdown 与原始文件分别计 `path/sha256`。按产品分别为 **52 / 55 / 56**。若把三情景、三分派口径和两条期限路径逐一展开，则各为 80 / 83 / 79。原始 JSON 明细不计入导出字段。

表中 S/E/R 为 stock/etf/reit，O/T/B/Rpt 为 overlay、trigger、Bot、报告追溯。`N` 为有限 number，`I` 为整数，`S` 为字符串，`D` 为日期，`T` 为带偏移时间，`B` 为布尔。`?` 表示可为 null，`*` 表示可缺键，其余必填且非空值。`stable` 冻结语义，`optional` 按能力存在，`internal` 仅用于核查原件。数组可空，条件必填见各表及 Schema。比率均用小数，年化 7% 写 `0.07`，展示百分数才乘 100。报价单位 Q 为股票报价币/股、ETF 或 REIT 人民币元/份，F 为财报币原单位。

### 2.1 公共 envelope

| 字段 | 类型、单位 | 产品 | 来源与语义 | 用途 | 稳定性 |
|---|---|---|---|---|---|
| `schema`, `product` | S，S | 全部 | 导出常量 `xborder.export/1` 与已核实分型，见 §1 | 全部 | stable |
| `producer_version` | S | 全部 | 运行包版本，S/E 再核 `engine_version`，R 无此根字段，须有生成环境证据 | B/Rpt/T | stable |
| `symbol`, `name` | S，S | 全部 | S/E `J.target.company,name`，R `J.code,fund.name` | 全部 | stable |
| `currency`, `price` | S 三字母，N? Q | 全部 | S/E `target.price_currency,current_price`，R `quote.currency` 及顶层 `price`，旧 `quote.price` 禁用作替代 | 全部 | stable |
| `quote_as_of` | S/E D?，R T? | 全部 | `target.current_price_date` 或 `quote.timestamp`，即使被拒仍可保留观察时刻。缺时钟不能比较 | 全部 | stable |
| `hurdles.buy,sell,sensitivity` | N 年率各一 | 全部 | `J.hurdles` 同名，角色以本次计算为准，R 仅为折现参照 | 全部 | stable |
| `hurdles.grid` | N[] 年率 | 全部 | 同名完整折现率集合，含三个角色，允许额外档 | O/B/Rpt/T | stable |
| `sources[].url,retrieved_at,sha256` | S，T?，S? | 全部 | `cache_manifest[]` 或 R 的 `input_sources[]`，请求时间、响应摘要。请求参数、缓存命中与 TTL 留原件 | B/Rpt/T | stable |
| `sources[].stale,refresh_failed*` | B?，B? | 全部 | 同行同名，后者可能省略。按依赖判定，缺标记不等于已通过准入 | O/T/B/Rpt | stable / optional |
| `caveats[].code,severity,user_text` | S 各一 | 全部 | `J.caveats[]` 提示编号、严重度和原文，按原序 | O/B/Rpt | stable |
| `artifacts.{markdown,raw}.path,sha256` | S 相对路径，S 64 位小写十六进制 | 全部 | 包装层从两份文件派生，规则见 §5 | B/Rpt/T | stable |
| `artifacts.markdown.sections` | 标题 → I 行号 | 全部 | 原文二级标题索引，允许空表 | B/Rpt | stable |

### 2.2 股票和 ETF 的同形字段

下表相对 `stock` 或 `etf`。`V` 表示 `J.valuations[k]`，`C` 表示相应产品的 `scenarios[k]`，`k=low/base/high`。`scenarios` 必填。可估时必须有 `base`，只收实际生成的其他档，缺档按缺失处理。`unavailable` 或 `growth_unmodelled` 时为空对象。只有原始数据足够时才可展示相应能力。

| 字段 | 类型、单位 | 产品 | 来源与语义 | 用途 | 稳定性 |
|---|---|---|---|---|---|
| `generated_at`, `forecast_years` | D，I 年 | S/E | `J` 同名，生成日期和显式预测设置，不推断实际尾期 | O/B/Rpt | stable |
| `valuation_basis` | S | S/E | `J` 同名，S 为 `model/pro_forma_nuclear/growth_unmodelled/unavailable`，E 为 `etf_index/unavailable` | 全部 | stable |
| `risks`, `model_failure` | S[] 各一 | S/E | `J` 同名，风险与模型失效条件。后者可在估值成功时非空 | O/B/Rpt | stable |
| `C.label`, `C.warnings` | S，S[] | S/E | V 同名，情景显示名与局限 | O/B/Rpt | stable |
| `C.hurdle_prices_quote` | 利率字符串 → N? Q | S/E | V 同名，未计算的档位可缺，不插值 | 全部 | stable |
| `C.buy_price_quote,sell_price_quote,sensitivity_price_quote` | N? Q 各一 | S/E | V 同名，对应三个角色。跨币时不能用 `hurdle_prices` | O/B/Rpt，买入可 T | stable |
| `C.current_irr`, `C.implied_discount_rate` | N? 年率各一 | S/E | V 同名，股东现金路径收益率与隐含折现率分开。E 二者固定 null | O/B/Rpt，S 前者可 T | stable |
| `C.zone` | S | S/E | V 同名，`buy/hold/sell/unknown` | 全部 | stable |
| `C.distance`, `C.distance_kind` | N? 比例，S | S/E | V 同名，`drop/margin/overlap/unknown`，E 非 base 固定 null/unknown | O/B/Rpt | stable |
| `C.cash_flow_basis`, `C.terminal_mode` | S，S | S/E | V 同名，`fcfe/fcff/dps`，期后模式见 §3。E 固定 `dps/perpetual` | 全部 | stable |
| `C.perpetual_growth` | N? 年率 | S/E | V 同名，只有相应模型使用时才解释为永续增长 | O/B/Rpt | stable |

### 2.3 分型字段

| 字段 | 类型、单位 | 产品 | 来源与语义 | 用途 | 稳定性 |
|---|---|---|---|---|---|
| `stock.financial_currency`, `stock.fx_current` | S，N? F/报价币 | S | `target` 同名，固定研究换算，非实时外汇 | O/B/Rpt/T | stable |
| `stock.profile`, `stock.value_kind` | S?，S | S | `driver_model.profile` 与 `charts.semantics.value_kind`，`equity/dividend_pv/mixed/unavailable` | 全部 | stable |
| `stock.model_version*`, `reit.model_version*` | S | S/R | `workbench.recipe.model_version`，计算指纹，非包版本。各分支分别计 | B/Rpt/T | optional |
| `stock.tsr*,price_return*,dividend_contribution*` | N? 年率各一 | S | `target_metrics` 同名，实际财年端点区间 | O/B/Rpt | optional |
| `etf.index.index_code,index_name` | S，S? | E | `J.etf_metrics` 同名，指数代码保留前导零，名称空串映射 null | O/B/Rpt/T | stable |
| `etf.index.as_of,years,source` | D，I[] 年份，S | E | 同名，指数数据日、完整年度、来源说明 | 全部 | stable |
| `etf.index.pe,pb,roe,dividend_yield,payout` | N? 各一，前两项倍数，其余比例 | E | 同名，指数估值、收益性和估算派息率 | O/B/Rpt | stable |
| `etf.index.total_return_cagr*` | N? 年率 | E | 同名，ETF 复权全收益 | O/B/Rpt | optional |

`etf.index` 在 `etf_index` 时必填。若失败只剩 `etf_metrics.error`，省略整个块，保留错误和原件。无指数资料时不使用股票的 `target_metrics`。下表相对 `reit`，`Iₘ` 为 `income.historical_paid/annual_available/forward_12m` 中的一行，`P` 为 `lifecycle` 或 `five_year`。

| 字段 | 类型、单位 | 产品 | 来源与语义 | 用途 | 稳定性 |
|---|---|---|---|---|---|
| `as_of`, `status` | D，S | R | J 同名，估值日，`conditional/partial_output/unavailable` | 全部 | stable |
| `exchange`, `contract_term`, `shares`, `shares_as_of` | S，S?，I? 份，D? | R | `fund` 同名，`SSE/SZSE`，合同原文、精确份额和基准日 | 全部 | stable |
| `gaps`, `refusal*` | S[]，S | R | J 同名，拒绝时必须有原因且 `income={}`，其余状态三行必有 | O/B/Rpt/T | stable / optional |
| `Iₘ.per_unit,rate` | N? Q，N? 比例 | R | J 同路径，分派额与该口径收益率 | 全部 | stable |
| `Iₘ.period_start,period_end,status,estimated` | D? 各一，S，B | R | J 同路径，有效区间、实派/年化/条件估算状态 | 全部 | stable |
| `Iₘ.basis*,reason*` | S 各一 | R | J 同路径，说明和不可用原因 | O/B/Rpt | optional |
| `P.status,irr,hurdle_prices` | S，N? 年率，利率 → 对象或 null | R | J 同路径，`conditional/blocked/not_applicable`，阻断或不适用时后两项为 null | 全部 | stable |
| `P.reason*,horizon*,solver_status*` | S，D，S | R | J 同路径。条件路径必须有终点和求解状态，`unique/unreliable/multiple_roots_possible` | 全部 | optional |
| `P.hurdle_prices[r].price,cost_exceeds_value` | N? Q，B | R | J 同路径，已计买入费。成本超过价值时价格必须是 null | 全部 | stable |
| `assumptions.growth,payout,exit_discount_rate,payment_schedule` | N? 年率，N? 比例，N? 年率，S | R | 同名有效假设，支付日程 `quarter_end/report_lag` | O/B/Rpt/T | stable |
| `reference_per_unit,origin` | N? Q，S | R | `residual_sensitivity` 同名，敏感性基数及 `official_observation/user_override/missing` | O/B/Rpt | stable |
| `appraisal_per_unit*` | N? Q | R | `residual_sensitivity.official_appraisal.per_unit`，缺估值证据就省略 | O/B/Rpt | optional |

## 3. 用户可见项 → 导出位置 → TEK 取法

共 103 项映射，按可独立解释的一组显示内容计。77 项可直接读，14 项须派生，6 项只能查原报告，6 项在本版导出包中取不到。可直接读包括按路径读取随包 JSON，具体标的可能缺值。

以下 `J` 明细默认 `optional`，用于 B/Rpt 或经核验的 O，不自动列入 T。物理量随原件 `unit/scale`，财务总量用 F，每股量用 F/股，估值倍数用倍，份额/股数保留原数。章节号指当前正常模板，失败和特种模板按实际标题找。

### 3.1 跨产品与 DSH 入口

| 可见项 | 导出位置和取法 | 分类 |
|---|---|---|
| 标题、证券、报价币种、现价和报价日期 | `name/symbol/currency/price/quote_as_of`，生成日和估值日分型读 | direct |
| 默认 5/7/9%、自选折现率、买卖角色 | `hurdles`，R 再读 `J.hurdle_note,comparison_hurdle`。默认是模型对照，不能推断用户选择 | direct |
| 提示横幅、展开项、调整及影响 | `caveats[]`，`J.caveats[].action,status,trigger,reason,source,source_detail,as_of,policy,affected,original_input,replacement_input` 有则读 | direct |
| 研究来源、获取时间、过期与刷新失败 | `sources[]` 及同序原行。S/E `J.cache_manifest`，R `J.input_sources`，标的/期间来源见分型 | direct |
| 过期提示汇总、最老缓存 | 计 `stale=true` 的行、任一 `refresh_failed=true`，最老秒数取已知 `age_seconds` 最大值。缺覆盖说明范围，不把缺项当 0 或健康 | derived |
| 首页最近研究、24 小时缓存有效标志、加载/失败状态 | Host 索引、调用时间和当前会话决定，单份包没有最近列表、实时有效标签或 stderr 全文 | not_in_1_4 |
| Markdown 阅读、下载、原章节、免责声明 | `M` 原文及 `sections`，不解析段落造数 | report_only |
| 浏览器打印 PDF、缩放、悬停、选中档、市场过滤状态、未提交编辑、撤销、导入文件和重算中提示 | 无持久 UI 状态或现成 PDF/SVG。只读上次成功包，不把编辑草稿当结果 | not_in_1_4 |

### 3.2 股票 · 从价格纪律到最终回答

缩写 `A=J.target`，`X=J.target_metrics`，`Y=J.peer_metrics[]`，`D=J.diagnostics`，`L=J.driver_model`，`G=L.projections[k].bridge`，`W=J.workbench`，`H=J.charts`。`client.js:5070–5340` 依次分流 REIT、未建模、科技和普通页。`DriverPanel`、通用 `ScenarioTable/ParamsPanel`、工作台按分支出现，不能假定同时可见。

| 报告 / 面板项目 | 导出位置和取法 | 分类 |
|---|---|---|
| 这门生意、情景说明、经营假设、主次控件和资料 | `W.business.description,scenarios[k],controls,sources,hurdle`，输入的单位、来源和可调范围随原件 | direct |
| 业务三档现值、分部依据和合计 | `W.business.quote_prices[k]` 用 Q，`parts[].label,basis,values[k]` 与 `prices[k]` 用 F/股，`W.prices_cny[k][r]` 为人民币对照 | direct |
| §0、§5、§10 基准与三情景当前价、买价、卖价、敏感性价、每档现值 | `price` 和 `C`，`V.current_price,price_currency` 必须与标的一致。`V.hurdle_prices[r]` 用 F/股，`V.hurdle_prices_cny[r]` 用人民币，`J.current_price_cny,currency_basis` 提供固定汇率对照 | direct |
| “满足门槛”、持有/等待、高估，所需跌幅或安全边际 | `C.zone,distance,distance_kind` 原值。买价超过卖价为 `unknown/overlap`，区间不可用；股息限定情形见下 | direct |
| §5、§10 各情景相对行情文字里的数值 | 同币且现价 p、买价 b 均正，p>b 时跌幅 `1−b/p`，否则边际 `1−p/b`。只解释数值，不写回缺失的 zone | derived |
| 面板 IRR 卡、§5.1 现价隐含折现率 | 优先 `C.implied_discount_rate`，仅在其为空时显示 `C.current_irr`。FCFF 是企业现金代理，`current_irr` 空，FCFE/DPS 才可能有股东路径 IRR。引用字段原名 | direct |
| 终值口径、分红限定、不可比提示 | `C.cash_flow_basis,terminal_mode,perpetual_growth`，`H.semantics.label,comparable` 和 `H.valuation.scenarios[k].value_kind,value_label`。永续、权益再投资、显式后归零、油气耗竭、煤矿有限储量、核电生命周期、科技周期衰减分别对应 `perpetual/equity_reinvestment/finite_explicit_zero/exhaustible/coal_finite/nuclear_lifecycle/tech_cycle` | direct |
| 固定派息或仅分配现值的面板标签 | `index.js:summarize` 按 `W.recipe.model_id`（缺则 profile）为 `insurance_sotp` 且 perpetual+dps+g=0 识别固定分红，隐藏区间和距离。煤矿 coal_finite+dps 只计计划分配，另查 `value_kind`。不提升为完整股权买价 | derived |
| §1 公司、上市年龄、短历史标记、资料窗口与停止原因 | `A.ipo_date,ipo_date_source,is_recent_listing,listing_age_note,history_years_available,history_insufficient,history_tier,history_note,history_as_of,comparable_years,history_count_basis`。未知上市日保持未知 | direct |
| §1 最新年、收入、净利、EPS、BVPS、ROE、现金、市值、TTM | `A.years` 最新财年、`X.market_cap`、`A.ttm_revenue,ttm_net_income,current_price_fin`，金融用现金。`J.debt_status,debt_used_by_model` 区分未知与未用 | direct |
| §1 非金融净现金及双币复核 | 最新年 `cash−debt` 须两项都有。`F/股 ÷ fx_current = Q`，汇率须正。仅核对，不用换算替代缺失的直接报价 | derived |
| 股本来源、日期、冲突、选值、用途 | `A.current_shares,valuation_shares,share_source,as_of,share_basis.{annual,current,relative_difference,threshold,authoritative_conflicts,selected_observation,selected_value,status,reason,uses}`。`A.as_of` 是股数口径 | direct |
| A/H 对照、另一市场价和溢价 | `J.dual_listing.{name,price,price_currency,price_fin,a_share_premium}`，块空即无对照 | direct |
| TTM 来源与时点提示 | `A.source_notes.ttm_` 前缀的 `period_end,notice_date,update_date,basis,components,point_in_time_warning`，另读 `fx`。披露、更新、报告期分开 | direct |
| §2 选样、同行不足、市场与公司列表 | `J.selection_notes,peers[].company,name`，X/Y 的 `key,name,market,as_of,currency,price_currency,basis`。按 key 关联，保留实际数量 | direct |
| §2.1 经营对照 | X/Y 的 `years,period_years,revenue_cagr,net_income_cagr,eps_cagr,bvps_cagr,avg_roe,avg_net_margin,avg_fcf_conversion,avg_payout`。派息取中位，金融 FCF 转化按报告 N/M | direct |
| §2.2 估值、股息率、TSR、市场筛选与散点 | X/Y 的 `market_cap_cny,current_pe,current_pb,current_div_yield,tsr`。非金融 EPS CAGR 对 PE，金融 BVPS CAGR 对 PB，点大小使用平均 ROE，保留目标及所选市场同行 | direct |
| §2.2 对照卡、中位数、溢折价与高低 | 同行按市场过滤，排除目标和空值，收入 CAGR、平均 ROE、PE、PB 分列取中位数，偶数取中间两项平均。相对差 `目标/中位数−1`，分母零则空。报告另比较股息率。JS 的 `Number(null)` 不沿用 | derived |
| §2.1 子行业、§2.3 可比性和相对估值解释 | 表中逐家公司子行业无统一 JSON 列；选样和不可比的完整措辞回看 M | report_only |
| §2.4 每股轨迹和末期指数 | `J.trajectories.metric,companies[].points[].year,value,index`，取最后非空 index | direct |
| 收入轨迹与横截面排名 | A 和 `J.peers[]` 各自按年 `100×正收入/首个正收入`，非正留空。目标在前加同行，收入、EPS 或 BVPS CAGR、ROE 降序，PE/PB 升序，跳空，稳定排序从 1 逐行编号 | derived |
| §2.5 行业归属、冲突、覆盖 | `J.industry.profile,profile_label,profile_basis,profile_conflict,coverage,notes` | direct |
| Tier1 毛利率代理、同行、历史中位、截尾均值 | `industry.tier1.points,peer_median,latest,median,trimmed_mean,definition,definitions,source,coverage,status,note,unit` | direct |
| Tier2 关键指标表、趋势、项目、交易和政策 | `industry.tier2.metrics,projects,units,transaction,coal_disclosures,cashflow_policy,status,notes`，按指标自己的期间、单位、来源与缺口读取 | direct |
| §2.6 模型、可用性、回看年数、覆盖项、P20/中位/P80/最近 | `L.profile,profile_label,status,reason,lookback_years,overrides,history,inputs,warnings`，阈值及驱动单位随原模型 | direct |
| 三情景驱动、校准、反解、折现路径图和对照 | `L.scenarios[k].drivers,calibration`、`L.reverse_dcf,dcf_paths`、`G` 数值桥及 `J.cross_check` 有则读。`L.projections[k].years` 为模型年表 | direct |
| 逐年利润、再投资、资金缺口、增发及摊薄 | `G.anchor,steady_retention,annual_path[]` 的 `revenue_growth,net_margin,net_income,reinvestment,cash_before_funding,cash_used,equity_raised,new_shares,closing_shares,fcfe,dividends,opening_equity,closing_equity`；`G.funding_summary` 含发行价和期末年 | direct |
| 煤、矿、油气储量、投入、分部现金及接续 | `G.coal_reserves` 的 `basis,currency,unit_label,reserves_as_of,reserves_tonnes,base_production_tonnes,rows,coal_tail,noncoal_tail_mode,noncoal_tail_value,sources`，另查 `G.coal_reserve_inputs,mineral_reserve_inputs,oil_reserves`、`V.reserve_life_years,reserve_start_mmboe,reserve_end_mmboe`。吨与百万桶油当量分开 | direct |
| 核电开工/投产、成本来源、期前推算、项目 IRR、借还本息和融资 | `G.construction_inputs,project_returns,quote_bridge,cashflow_policy,cash_flow_schedule[]`。读期间、折现年数、经营/投资、维护/建设、借款/偿付、现金/债务、融资及股本。项目 `status,irr,basis,source,reason` 单列 | direct |
| §3.1 财年和披露日、盈利、资产、现金流、派息和股本 | `A.years[].year,period_end,filing_date,currency,revenue,net_income,eps,bvps,roe,gross_margin,cfo,capex,fcf,dps,shares,equity,cash,debt,net_debt,debt_status,sources,flags` | direct |
| §3.2 年末估值 | `A.market[].year,period_end,price,price_currency,price_fin,fx,pe,pb,dividend_yield,adj_close`，按财年关联，不按数组序号拼接 | direct |
| §3.3、3.5、9.2 增长与回报拆解 | X/Y 另有 `dps_cagr,fcf_cagr,price_return,start_pe,end_pe,start_pb,end_pb,pe_change,pb_change,dividend_contribution,tsr`。§3.5 列 EPS/PE，§9.2 金融用 BVPS/PB，其余 EPS/PE，逐公司保留原口径 | direct |
| TSR 与现金贡献复核 | 年末复权价有效端点 `TSR=(末/初)^(365.25/相隔天数)−1`，未复权价同法为价格回报。股息近似 `（1+TSR）/（1+价格回报）−1`，分母须正。分项不能简单相加 | derived |
| §3.4 资本配置与覆盖 | `J.capital_allocation.total_cfo,total_capex,total_fcf,total_dividends,total_buybacks,coverage,caveats,net_payout_ratio,shares_change`，未取得回购时不能按零重算 | direct |
| §3.6、9.4 增长质量、趋势断裂、低置信与原因 | `D.status,reason,missing_anchors,history_comparable,growth_basis,reported_cagr,recent_2y_cagr,latest_yoy,latest_yoy_label,annual_revenue_growth,annual_eps_growth,trimmed_growth,recent_growth,organic_available,organic_cagr,organic_bridge,base_growth,low_growth,high_growth,trend_break,trend_break_reasons,confidence,rationale,caveats` | direct |
| 利润率、ROE、现金转化、门槛调整和 EPS 桥 | `D.normalized_margin,latest_margin,margin_delta_pp,normalized_roe,normalized_fcf_conversion`、`gates[].key,raw,applied,source,reason`、`eps_bridge` 的年度、`revenue_growth,margin_growth,share_effect,eps_growth,residual`。`_pp` 已是百分点 | direct |
| 并购、增发、重述和一次性事件 | `J.events.flags,has_unquantified_acquisition,has_unreviewed_acquisition,has_quantified_acquisition,has_restatement,has_share_issue` 和 `events.events[].close_date,type,target,stake,same_control,restated_years,currency,acquired_revenue,acquired_net_income,confidence,status,source_url`。空表只说明未登记 | direct |
| §4 三情景、固定参数、依据、§4.1 年表 | `J.assumptions.{sector,low,base,high,fixed,rationale}` 与 `V.assumptions`，模型驱动另看 L。`V.years[].year,revenue,net_income,eps,dps,bvps,fcf,shares,equity,roe`，预测 ROE 用期初权益。`V.cash_flow_tail,net_debt` 单列 | direct |
| §5.1 期末终值、今日贡献 | 有同口径 `W.traces.base.terminal_pv[r]` 时，按最后显式期实际 `discount_years=n`，期末每股值 `PV×(1+r)^n`，占比 `PV/V.hurdle_prices[r]`（总现值须正，同为 F/股）。不得以尾部最后一年代替显式期末 | derived |
| 缺同口径 trace 时的终值表、模型边界、§10 最终回答原句 | 仅定位 M §0、5.1、10 或特种模板，不能由可见价格猜终值和建议 | report_only |
| §5.2 单因素敏感性、显式期限敏感性 | `J.sensitivity[].driver,change,price,price_quote,delta`（F/股、Q、相对基准比例），`V.horizon_sensitivity.hurdle,basis,cases[].years,price_fin,price_quote,current_irr`。只有基准行不代表做过扰动 | direct |
| §6 市价隐含增长、ROE、折现率、假设对比 | `V.implied_growth,implied_roe,implied_discount_rate,perpetual_growth` 对照 L 和 X，按行业含义解释。煤矿储量路径不强求增长反解 | direct |
| 科技专页、区间、未建模页 | `J.tech_implied_growth.{implied_g1,assumed_g1,conclusion,judgment,reason}`、`J.price_range.{status,low,base,high,hurdle,paths,contains_current,reason}`、`L.growth_guard.{triggers,required_data,calculation_reason}`。`L.scenarios[k].drivers` 的 g1/g2/gN/marginN/cfo_ratio/capex_ratio/perpetual_growth，`calibration[0]` 的 value/origin/source/candidates。反解联动 g2，区间固定 g2，按 7% 折现、扰动 g1 ±20%，不可当自选 hurdle 或置信区间 | direct |
| 科技周期财务代理、异常年与逐年衰减 | `L.inputs[k].operating_model`、`g1.annual_growth[]` 的 year/growth/deviation_multiple/outlier，`G.extrapolation_guard,annual_path,terminal_year,evidence` 中的增长、净利率、CFO、capex、融资和分配。`tech_cycle.py` 写入此终值模式，Host 通用标签未列入，按原始 V 读取 | direct |
| §7 风险及失效条件、§8.1 来源 | `stock.risks,model_failure`、`J.data_notes`、`A.source_notes,flags,years[].sources`、`sources`，区分风险清单与实际 `L.status,reason` | direct |
| §8.2–8.4 逐条估算、缺失处理、误差边界及归因评论 | M 原文，JSON 中零散 warnings 和 notes 不等价于完整排版清单 | report_only |
| §9.1 滚动中枢 | `J.central.label,points[].price,multiple,rolling_multiple,central_price` 及 `current.year,price,multiple,rollingMultiple,centralPrice,centralPriceFin`。当期倍数按年度每股基础，不混用 TTM PE | direct |
| 估值图、折现率切换、可比性和缺口 | `H.windows,semantics,currency,valuation.{available,current_price,price_date,rates,default_rate,default_available,scenarios[k].values[r],reason}`，每点 `quote,financial,status,reason` | direct |
| §9.3 经营历史与预测、单档/全档、仅历史 | `H.operating.available,selected,metrics[].key,label,unit,scale,percent,history_comparable,history_note,history,forecast`（块级说明读 `operating.note`）。净利、收入、EPS、DPS、FCF、ROE 仅用实际给出的序列 | direct |
| 分部构成图、合计核对和数据说明 | `H.composition.{available,scenario,rate,currency,parts,total,reported_total,card_total,difference,tolerance,reconciled,note,reason}`，另读 `H.sources,notes` | direct |
| 报告附录、模型列表、输入缺口、版本、已算参数、原始与默认假设 | `W.model,catalog,missing,recipe.{model_id,model_version,snapshot.id,parameters,hurdles,project_inputs},defaults,origins,history,coal_template`。只读已保存的计算，目录不表示全部模型可用 | direct |
| 折现曲线、逐年现金、代入明细、终值现值和净现金 | `W.prices,prices_cny,chart_notes,traces[k].{equation,basis,terminal_mode,fx,years,terminal_pv,net_cash_per_share}`。每年读 `period_start,period_end,discount_years,inputs,calculation,revenue,net_income,shares,cash_per_share,pv` | direct |
| 港股通渠道、证券类型、政策日、历史扣税、预测税后现值与 IRR | `W.recipe.investor_tax` 和 `W.investor_tax.{available,reason,historical,scenarios[k]}`。历史税前、扣税、税后及折算和来源，预测 `after_domestic_prices_quote,after_domestic_irr`。只保留原模型已生成项，不把 FCFE/FCFF 当分红 | direct |
| 经营资本 ROIC 拆解及独立 FCFF 对照 | `W.recipe.roic_inputs`，`W.roic_comparison.historical.{status,roic,nopat_margin,invested_capital_turnover,reason}`、`valuation[r].{status,equity_value_per_share_quote,reason}`。不得替代主估值 | direct |
| 单独计算的项目回报或仅历史税参照 | 单独 `recalculate` 的 `defaults.project_returns/defaults.tax_reference` 响应和 UI 状态不随普通 report 留存。已写入 G 或 W 的部分按上两类路径取 | not_in_1_4 |

**页面与 README 的差异。** 当前 `ChartSection`（`client.js:1091–1110,5302`）挂载 ValueChart、OperatingChart、CompositionChart 和可展开的 PeerScatter。旧 PriceChart、MetricForecastChart、BvpsDpsChart、TsrWaterfall、PeerTrajectoryChart 有定义，不能据 README 声称都在当前主页面独立展示。中枢和 TSR 从 §9 或 JSON 读，金融股 BVPS/DPS 从 A、V 年表读。`ScenarioTable/ParamsPanel` 在驱动成功、不可估或有效 ETF 分支会隐藏；工作台和报告仍可单独有值。

### 3.3 A 股 ETF · 指数数据和每份现金

`E=J.etf_metrics`。`EtfPanel` 只在 `etf_index` 且有 metrics 时出现。以下按 [510880 完整报告](fixtures/xborder_export/raw/etf.md) 对照。

| 可见项 | 导出位置和取法 | 分类 |
|---|---|---|
| §0 当前、基准买卖、敏感性价和判断 | `price`、`etf.scenarios.base` 和 `hurdles`，价格均为每份。`pipeline.py:248` 起只分类 base，另外两档保留 unknown | direct |
| §1 基金名称、代码、类型、跟踪指数、数据日期 | `E.fund_name,fund_code,fund_type`、`etf.index.index_name,index_code,as_of,source`，独立于证券报价日 | direct |
| 当前 PE/PB、ROE、指数 EPS、股息率、估算派息率 | `etf.index` 和 `E.eps_index`，指数 EPS 用指数点位。ROE 基于 PB/PE，派息率基于股息率×PE，源值分别舍入，不以展示值反推覆盖 | direct |
| ETF 利润代理和可分配利润 | `V.assumptions.eps0,payout,cf0`，每份 EPS0=现价/指数 PE，CF0=EPS0×派息率。均为估算 | direct |
| §2 PE/PB、ROE、利润增速、终值 g | `E.scenarios[k].pe,pb,roe,eps_growth,terminal_growth`。优先读 E 的可空 ROE，不能用下游假设的占位 0 代替。用 `V.assumptions.horizon_years` 核对显式年数 | direct |
| §2 三情景每档价格、行情对照 | `C.hurdle_prices_quote`、三角色价格、`C.warnings`。折现率不超过稳态增长时可能无该档。面板情景小表只列 PE 和 EPS 增长，余项查报告 | direct |
| §2 低/高档“需跌/低于”数值 | 同 §3.2 的 p、b 公式。报告现场计算，只作展示，不回填 `distance` 或 `zone` | derived |
| §3 年度表、历史图 | `E.annual[].year,close,pe,pb,roe,eps,price_return,total_return,pe_change,eps_change`。close、PE 取年内有效日均值，PB 用有值日均值。`H.operating.metrics` 仅取实际序列，样例为 PE、PB、ROE，无 forecast 点 | direct |
| §3.1 PE、PB、历史 EPS 增长低/中/高和 ROE、留存增长 | `E.bands.{pe,pb,eps_growth,roe,sustainable_growth}.{low,mid,high}`。分组按各指标独立排序，两端各两项均值，中组中位数，不能将各列当同一组年度 | direct |
| §3.1 PE 各档对应年份 | 对非空正 PE 年表按 PE 升序，头两项、中间项、末两项分别取 year，中间年份再按年排序。`bands.pe.years` 是全窗口 | derived |
| §3.2 价格/PE/EPS 年化与累计效应 | `E.decomposition.periods,price_cagr,pe_cagr,eps_cagr,valuation_effect,earnings_effect`，七年样例有六个间隔。价格因子约为 PE 因子×EPS 因子 | direct |
| ETF 全收益、拆分与指数收益区别 | `E.annual[].total_return,total_return_cagr,return_basis,splits,split_note` 用 ETF 年末复权序列，首年无同比。指数历史没有变成基金 NAV | direct |
| §4–5 风险、假设、缺口、数据来源 | `etf.risks,model_failure`、`E.warnings,error,source`、`J.data_notes,target.source_notes`。未估值只查实际的价格纪律和来源章节 | direct |
| 风险解释、历史效应不能外推的原话 | M §1–5，失败版按标题 | report_only |
| 当前 IRR、隐含增长、隐含 ROE、退出倍数和目标价 | `V.current_irr,implied_discount_rate,implied_growth,implied_roe` 在此路径为 null。无目标价或退出 PE/PB 计算 | not_in_1_4 |
| 企业财务、同行、估值中枢、企业工作台和基金实际派息表 | 企业 `target.years/market`、`peers/peer_metrics`、`V.years` 为空数组，`target_metrics/workbench` 为空对象，`central/capital_allocation/trajectories` 为 null。`target.tsr` 不给 ETF 全收益 | not_in_1_4 |

**适用性。** `providers/etf.py` 取当前年之前、每年有效记录至少 60 条的最近七个合格年度，增长样本要求至少四个。PB 或 ROE 年份不足时相关带可空，增长可退到历史 EPS 增长并附警示；两种依据都齐时采用可持续增长和历史增长的较小者。`pipeline.py` 缺可用价格、PE、正派息率或基准估值时停止。以上是 1.4 的原有规则，TEK 不重算或追加门槛。样例中 `target.history_tier="<3"`、`driver_model.status="unavailable"` 描述企业资料与企业驱动，不能推翻七年指数证据。直接 HTTP 读取的指数历史不一定列入 manifest，本例两条 manifest 不证明指数请求的获取时刻。

### 3.4 公募 REIT · 有限期路径

**508091 的分派率主口径为年化可供分配率（TTM）5.59%。** [原报告“三口径分派率”](fixtures/xborder_export/raw/reit.md#三口径分派率)第 61 行列明每份 0.2651 元，期间 2025-10-01 至 2026-09-30，`status=reported_ttm`、`estimated=false`。TEK 的 overlay 和摘要固定读取 `reit.income.annual_available`，同时显示期间和状态。主口径由消费规则指定，不新增 `primary` 字段，不按原表行序选值。

- **实际支付补充**取自 `historical_paid`。2026-01-01 至 2026-09-30 实派每份 0.2087 元，实派率 4.40%（非 TTM、未年化）。不得将区间实派年化或与可供分配率并列比较。
- **未来十二个月条件预测**取自 `forward_12m`，本例为 5.03%（`conditional_calendar_estimate`）。主口径不可用时保留缺口，不用实派或预测补位。

508091 于 2026-12-12 估值。`J.quote.cache_reads` 记录东方财富无缓存，改用 Yahoo 缓存观察价 4.746 元/份（`quote_as_of=2026-12-11T14:56:41+08:00`）。该来源 `stale=true`、`refresh_failed=false`，交易有效性未经核验。快照保留备源提示 `A08` 与过期提示 `A01`。本例的分派率和两条估值路径均使用这笔报价，仅供历史回放，不满足 §4.2 日级准入。

| 508091 条件估算 | 终点 | 求解状态 | 年化 IRR | 5% 门槛价 | 7% 门槛价 | 9% 门槛价 |
|---|---|---|---:|---:|---:|---:|
| 生命周期清算 | 2051-03-30 | `unique` | 1.37% | 3.2892 | 2.7702 | 2.3765 |
| 五年出售份额 | 2031-12-12 | `unique` | −4.91% | 3.1300 | 2.8985 | 2.6902 |

上表为报告第 110 行起的费后门槛价（元/份），本次买卖费假设均为零。展示值已舍入，快照保留原精度。

`F₀=J.workbench.recipe.snapshot.data.reit_data`，`U=J.assumptions`，`Z=J.growth_estimate`，`R₀=J.residual_sensitivity`。下表中的 `J.P` 分别代入 `J.lifecycle` 或 `J.five_year`，均以估值日为现金流起点，金额为元/份，底层资产价值和季度总额为元。

| 可见项 | 导出位置和取法 | 分类 |
|---|---|---|
| 标的与可用性、估值日、行情时间、合同和份额 | `reit` 身份及状态字段、`J.quote.status,source`、`J.fund.founded,listed,shares_basis,source`。`reit_valuation.quote_price` 以北京时间拒绝未来或超过四个自然日的报价；TEK 另做交易日校验 | direct |
| 项目、资产类型、权利摘要、合同文本来源 | `J.rights.{projects,asset_type,terms,disclosed,source,source_kind,project_rights_verified}`，供应商摘要不作为已逐项核实的合同 | direct |
| 已披露权利日、拒绝页的已取得记录数 | `U._disclosure.term_rule.asset_dates` 与 `known_rights[].rights_end` 有效日期并集去重排序。期间与分派分别计 `F₀.periods/distributions` 行数，来源按可见证据 URL 去重 | derived |
| 概览门槛价、三档利率 | `reit.lifecycle.hurdle_prices[r].price`，r 取 `hurdles.buy`。图上三个角色按率去重升序，报告按完整 grid。Host 别名 `buyPrice` 不导出为股票买价 | direct |
| 满足或未满足、无估值 | 同一可用包 `price ≤ 生命周期所选门槛价`，二者须有效且状态允许。否则未知，不合成 zone | derived |
| 主分派率、每份金额、期间和依据 | `reit.income.annual_available` 的 `reported_ttm` 为同范围连续四个完整单季逐季除份额再相加。标明 `annualized_estimate` 或 `annualized_reference` 的估算性质，不得标作披露 TTM。各项 `rate=per_unit/price` 均须有有效正价 | direct |
| 实际支付补充与条件预测 | `historical_paid` 区分 `paid_ttm` 和 `observed_interval_not_ttm`，后者只列观测区间。`forward_12m` 的 `conditional_calendar_estimate` 查 `J.income.forward_12m.cash_flows,payment_schedule,horizon_cap`。各行独立判断可用性 | direct |
| 最近公告、登记、场内外除息与支付、金额及到账状态 | `F₀.distributions[]` 的 `announced,record_date,ex_date_exchange,ex_date_off_exchange,paid_date_exchange,paid_date_off_exchange,per_unit,status,status_basis,confirmed_paid,source`，若有顶层 `J.distributions` 面板优先用它 | direct |
| 最近一次分派及近四季 DPU 图、期间、披露与推导 | 取 `announced≤as_of` 的最新公告。取 `F₀.periods` 内 complete_quarter、single_quarter 且结束和披露均不晚于估值日的最近四季，逐季 `available/shares`，份额须正，附 `derivation,asset_scope,gaps`。与调整后趋势 DPU 分开 | derived |
| 经常性现金桥、扩募断点 | `J.cash_basis` 的 `period_start/end,unadjusted_annual_per_unit,adjusted_annual_per_unit,difference_per_unit,effective_annual_per_unit,adjustments,confidence,reason`，`J.income.recurring_annual_reference`、`J.breakpoints`、`F₀.coverage` | direct |
| 零增长与季度趋势、样本量、区间、置信度和离群 | `Z.growth_value,sample_size,period_start,period_end,dispersion,median_annualized,geometric_annualized,annualized_difference,outlier,method,limitations,reason`。年化差显示百分点乘 100 | direct |
| 调整覆盖、未拆分项目、降级与排除 | `Z.observations[].adjusted_dpu,adjustment_items,adjustment_coverage.{classified_rows,total_rows,ratio}`，`Z.unclassified_adjustments,ratios,excluded_ratios,base_confidence,confidence,confidence_downgraded,confidence_reason`。未拆分金额保留符号 | direct |
| 是否可作基准、是否实际采纳、趋势对照 | `Z.thresholds,usable_for_baseline,baseline_block_reason,baseline_selection`、`Z.scenarios.{zero_growth,quarterly_trend}` 两条路径；有效值读 `U.growth,_disclosure.growth.origin`。手工采纳时另看可选 `J.growth_source,growth_sample_size` | direct |
| 期限三档及图表 | 合同期和最早资产压力分别用 `J.term_scenarios.contract_reference,asset_expiry_stress` 的 `status,reason,horizon,lifecycle,five_year,delta_from_base`，中间档为顶层基准路径。`U._disclosure.term_rule` 解释合同终点、权利、权重、核实范围和压力日期 | direct |
| 官方历史评估、每份基数、来源与成本警告 | `R₀.official_appraisal.{asset_value,per_unit,shares,observed,disclosed,source_url,page,note}`，`R₀.reference_per_unit,origin,terminal_date,note,cost_warning`。用户覆盖只改变参照，不改历史事实 | direct |
| 0/50/100% 残值曲线、IRR、门槛价与回收 | `R₀.scenarios["0"/"50"/"100"]` 的 `fraction,availability,reason,terminal_asset_per_unit,lifecycle,five_year,five_year_note`。查 `J.residual.kind,rule,bridge,retained_future_cash,net_liquidation_per_unit,costs_known,warning`。这些档为假设，五年内到期按实际早清算日，超过五年时敏感性不传到五年出售价值 | direct |
| 双 IRR、费用、分派与退出占比 | `reit.lifecycle/five_year` 两组，`J.P.basis,estimated,buy_cost_per_unit,pv_bridge_at_hurdle,reason`。前者有限权利至清算，后者出售份额，`J.five_year.gross_sale_value,exit_discount_rate,exit_source` 用剩余现金独立折现 | direct |
| 逐档价格、求解失败和现金摘要 | `J.P.hurdle_prices[r].{price,formula_price,present_value,cost_exceeds_value}`、`solver_status,npv_table,cash_flows`，`cash_summary.{payments,first_date,last_date,distributions_per_unit,exit_per_unit}`。只有 `price` 可比；有费用的价格为 `(现值−固定买费)/(1+买费率)`，成本超值即空 | direct |
| 两条路径年度现金堆叠图 | `J.P.cash_inflows[]` 按 date 年份汇总 amount，`net_liquidation/fund_units_sale` 归退出，其余归分派。不要用含买入支出的 `cash_flows`。无入流明细则不画；Host `compactReit` 会移除明细 | derived |
| 假设编辑器、日程、清算、项目权重及资料 | `U.growth,payout,exit_discount_rate,payment_schedule,payment_lag_days,record_lag_days,buy_fee,sell_fee,buy_fixed_fee,sell_fixed_fee,liquidation,projects[],_disclosure`、`J.fee_basis`；项目 `name,weight,rights_end,source`。原输入见 `J.workbench.recipe.assumptions` | direct |
| 其他敏感性 | `J.sensitivity.{growth,exit_discount_rate,payout}[值]` 取 `changed_assumption,lifecycle.irr,five_year.irr,forward_12m`，无结果保持空，不移植股票三情景 | direct |
| 拒绝原因、缺口、证据和来源页 | `reit.refusal,gaps`、`J.error_code,message,data_errors,input_sources,calculation_evidence.periods[].source`，含原表、页数、链接与抓取时刻（如有） | direct |
| 条件估算说明、免责声明和报告措辞 | M 的“假设与缺口”“免责声明”等，拒绝时按实际章节 | report_only |
| 单位 NAV、净清算保证、股票 EPS/PE/PB、公司同行和买卖区 | `reit-valuation-3` 无这些标准输出。历史资产评估和研究假设下清算现金都不能当作基金单位净值 | not_in_1_4 |

### 3.5 缺口与内部项

| 范围 | 取法与边界 |
|---|---|
| `not_in_1_4` · 全产品 | 无通用交易日准入回执、来源全覆盖保证、统一精确报价时刻、交易确认或盘中更新。无仓位、下单建议字段、自动触发规则、浏览器图像/PDF 文件、未保存手工输入和完整交互历史 |
| `not_in_1_4` · 股票 | 无通用退出倍数结果、热力图、强制每家公司都有的项目 IRR/ROIC/税后回报、实际到账证明或统计置信区间。未建模增长只留诊断。无通用完整公告流，事件表覆盖不能推断为全市场无事件 |
| `not_in_1_4` · 基金 | ETF 空值和不适用项见 §3.3，REIT 无 NAV 或企业估值分支，且未提供与股票同形的 `generated_at/engine_version`。无权利、份额、报价、现金或独立退出依据时不能补齐路径 |
| `internal` · 只留原件 | `J.cache_manifest[].params,bytes,from_cache`、`W.recipe.snapshot.data` 中重复的财务快照及模型输入、`W.result_id,H.result_id`、原始调整桥表格与求解残差 `J.P.npv_residual` 用于审计，不作用户指标。上表明确点出的冻结期间/分派证据可定向读取。禁止把整个 recipe 或请求参数送进通知渠道 |

## 4. TEK 消费边界

### 4.1 展示和查询

- **日报、PDF、飞书、TG 共用同一包。** 显示证券、报价日、产品和口径、原币价格、选用门槛、可用的情景或期限、限制提示及原报告入口。股票加现金流/终值，ETF 加指数名和数据日，REIT 加条件估算、分派期间、期限和费用依据。不可比时隐藏对应数字，仍可给状态和历史链接。
- **Bot 查询按问题取最小数据。** 问价格先查快照，问某年驱动再查 J，问原话返回 M 标题定位。历史查阅显著标注日期及不可用原因，不升级为当前行情。附件按渠道权限解析，不把本机路径直接当公网链接。
- **不重估。** 不用实时价反算原 IRR 或改写区间，不替代 TEK 行情门禁。未建模、拒绝估值、未知模型或混合口径保留可核实的资料，禁用受影响的比较。无结果不回退到另一产品。

### 4.2 最小触发事实

以下只是拟议白名单，均须显式建规则。共同前缀 `xborder.<security_token>.<recipe_token>` 按[整合设计 §6](xborder_integration.md) 绑定证券和配方。路径下的 `k` 为实际情景，`p` 为明确选择的 lifecycle 或 five_year。不得在已有键中切换利率、路径、配方或证券。

| 事实后缀 / 元数据 | 取法 | 条件与单位 |
|---|---|---|
| `stock.k.buy_price`、`etf.k.buy_price` 及同组 `hurdle_rate` | direct · `C.buy_price_quote` 与 `hurdles.buy` | Q 和年率，与该档 `hurdle_prices_quote[r]` 一致，估值可用且口径可比。分红限定值不作完整股权买价 |
| `stock.k.current_irr` | direct · `C.current_irr` | 年化小数，必须为可解释的股东路径，非 FCFF、项目或税后替代。ETF 此事实 `not_in_1_4`，不开放比较 |
| `stock.k.zone`、`etf.base.zone` | direct · `C.zone` | 只比较已知的 buy/hold/sell，overlap、固定派息、仅分配现值和不可比情形不给可交易区间 |
| `stock.k.quote_price`、`etf.k.quote_price` | direct · `price` | Q，同一情景研究价，须核 V 的现价、币种、证券和日期 |
| `reit.p.irr` | direct · `P.irr` | 年率，条件路径、终点明确且 `solver_status=unique`。生命周期与五年出售分开，五年不适用时不借生命周期填值 |
| `reit.p.hurdles.<rate_token>.price` 及同组 `rate` | direct · `P.hurdle_prices[r].price` 和 grid 对应年率 | 元/份，绑定期限、费用和条件估算，要求可用路径、非空且成本未超值。IRR 无解时独立核查此价格 |
| `reit.income.annual_available_rate` | direct · `income.annual_available.rate` | **主分派率事实**。绑定期间、状态和来源。已披露 TTM 须为 `reported_ttm`，估算仅供显式接受该口径的规则使用 |
| `reit.income.historical_paid_rate` | direct · `income.historical_paid.rate` | 仅补充实际支付，标明观测期间与来源，不用于“当前分派率”结论。非 TTM 区间不年化 |
| `reit.income.forward_12m_rate` | direct · `income.forward_12m.rate` | 未来十二个月条件预测，绑定期间、估计状态和来源，仅供显式接受预测的规则使用 |
| `as_of`、`freshness`（伴随每项） | direct 源日期或时间，derived 依赖状态 | 时钟保留精度。按所需来源和发布回执判 `fresh/stale/missing/unsupported/invalid`，不把日期伪装为午夜 |

利率字符串按十进制数值精确配对，保留原键供追溯。去掉无意义的末尾零，以合法 token 表示，例如 `"0.07" → r_0p07`。重复数值键、含义不明或未注册的档位不得触发。额外 grid 只供查询，未建立事实前不得动态拼规则。

**日级准入是 TEK 派生状态。** 按[整合设计 §5.1](xborder_integration.md) 的 `daily_research_v1`，D 为交易所最近已完成交易日，要求研究报价属于 D、所依赖的身份/来源/份额/披露/计算均合格，且 `published_at ≤ now < D 后首个交易日实际收盘`。停牌旧价、关键来源 stale 或 refresh_failed、缺可信日历/准入证据、未来资料、已撤销或已发生影响口径的重大变化均不得沿用前值。缓存 TTL 与发布后有效期分开。精确发布时间、日历版本及生产准入回执由 TEK 另存，本地 fixtures 均无此回执。

不满足时 `FactValue.status=unknown` 并附原因、来源路径、快照标识和观察时间，不能用 false 或 0 代替。合格事实仅进入已有受管触发器和完整 `daily/brief` 报告，`optimize` 仍预留。图表、风险文案、低置信提示、自由文本假设、同行排名和每个敏感性点不注册为条件。

## 5. 文件、版本与校验

1. 同包相对路径以导出 JSON 所在目录为根，必须留在包内，拒绝绝对路径、父目录、外链和解析后越界的链接。`artifacts.raw.path` 支持 `.json` 或 `.json.gz`。先解压再按 CLI 原始字节验 SHA-256，不能重新序列化后比对。`markdown` 用原文 UTF-8、LF 换行计算 SHA-256。两种摘要均非源请求的 `sources[].sha256`。
2. `sections` 由每行开头的 `## ` 后完整标题映射到从 1 开始的行号，止于下一二级标题前或 EOF。先验证哈希再核标题；小节按父标题范围内的原三级标题定位。重复或缺失的标题不猜行，退到完整原文。TEK 不重排全文，不执行报告内嵌脚本。仅有 `reit --json-out` 的结果缺少报告，不能冒充完整包。原始 JSON 用字段路径定位，利率键不能按小数点拆分。
3. `xborder.export/1` 只冻结导出语义。1.x 只增加可选字段，改单位、含义、必填或已有枚举含义须升主版本。所附 Schema 是严格的本版写入校验，拒绝拼错字段与跨型混填。读取较新 1.x 时按其已识别的新版 Schema 验证后投影到旧字段；不通过删除冲突分支绕过校验。未识别主版本或原始结构不猜适配。
4. 缺必填、JSON 结构错误、身份或原件哈希不符时整包不可用。可空项缺值、可选明细未给、单一求解失败时按字段降级。使用前另核验生成包版本、原始 schema、产品、币种、时钟、数值有限性、价格与 grid 对应关系、报告与 JSON 同源。Schema 不会验证文件字节、交易日或模型经济含义。

## 6. 样例来源与复核

**股票与 ETF · 仓库 1.4.0。** 2026-12-12，Asia/Shanghai，Windows，Python 3.13.1。下列命令在 TEK 的 `.codex-jobs/20261212-1030-xborder-export-schema/` 内运行，`PYTHONPATH` 含外部仓库的 `engine`，`PYTHONDONTWRITEBYTECODE=1`，`XBORDER_CACHE_DIR` 指向 job 内 `cache`，`TEMP/TMP` 指向 job。本地 XBorder 的 `*.cache.json` 和官方股本 PDF 缓存先复制到隔离目录，再由原版 CLI 使用公开资料源按需刷新，未访问 TEK 生产。没有手工改价、改日期或改配方。

```powershell
python -m xborder report 01088 --out stock.md --json stock.json
python -m xborder report 510880 --out etf.md --json etf.json
```

**公募 REIT · 已安装插件 1.5.0。** [reit.json](fixtures/xborder_export/reit.json) 来自 2026-12-12 同一次运行的 `.codex-jobs/20261212-2115-reit-available/508091.json` 与 `508091.md`。REIT 原件没有根级 `engine_version`，按生成环境记录 `producer_version=1.5.0`。分派率主口径和缓存限制见 §3.4。

三份导出快照均按 §2 选列裁剪，不截断情景、来源或提示行。`raw/` 下同名 Markdown 仅统一为 LF，原始 JSON 只作无损 gzip 压缩，均未删节。重跑会受交易日及上游变化影响，复核当次值应使用包内原件。

| 样例 | 实际覆盖 | 未取得 / 限制 |
|---|---|---|
| stock | `model`，煤炭有限储量、FCFE、三档、七个历史财年、两家同行、19 条 manifest、13 个二级标题 | 无本次 A/H 对照，敏感性列表仅基准行。税后、ROIC、科技、核电等特殊能力仅核源码，未按此样例实证 |
| etf | `etf_index`，2019–2025、三档、2 条 manifest、6 个二级标题 | 无 IRR、非基准区间或独立指数请求的完整缓存回执。离线调用缺基金资料，采用上面的联网报告 |
| reit | `reit-valuation-3`，`conditional`，15 条来源、12 条提示、7 条缺口、8 个二级标题。主分派率、实派补充、条件预测、双 IRR、六个门槛价均有值。原件含期限、残值及假设敏感性 | 15 条来源均已过期，Yahoo 观察价未核验交易有效性。仅 3 个有效环比，趋势置信度 `very_low`，`usable_for_baseline=false`，基准沿用默认零增长假设。项目权重为代理，未计清算成本，剩余债务待核 |

在仓库根目录、可导入 `jsonschema` 的环境，用以下只读检查复核。校验的是导出快照及其配套原件，不能视作生产接入或 DSH 操作验收。

```python
import gzip
import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

root = Path("docs/design")
schema = json.loads((root / "xborder_export_v1.schema.json").read_bytes())
Draft202012Validator.check_schema(schema)
validator = Draft202012Validator(schema, format_checker=FormatChecker())
base = (root / "fixtures/xborder_export").resolve()
for product in ("stock", "etf", "reit"):
    item = json.loads((base / f"{product}.json").read_bytes())
    validator.validate(item)
    assert item["product"] == product
    for kind, ref in item["artifacts"].items():
        path = (base / ref["path"]).resolve()
        assert path.is_relative_to(base)
        data = path.read_bytes()
        if kind == "markdown":
            data = data.replace(b"\r\n", b"\n")
            lines = data.decode("utf-8").splitlines()
            for title, number in ref["sections"].items():
                assert lines[number - 1] == "## " + title
        else:
            if path.suffix == ".gz":
                data = gzip.decompress(data)
            json.loads(data)
        assert hashlib.sha256(data).hexdigest() == ref["sha256"]
    print(product, "OK")
```
