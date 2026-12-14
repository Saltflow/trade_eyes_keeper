# 飞书用 XBorder 做研究

TEK 调用 XBorder 原生 `export` 和 `export-capabilities`。研究只在服务器执行。无需安装旧 TEK 投研流水线，飞书也没有旧脚本或回测入口。

## 可以这样问

| 需求 | 飞书私聊示例 |
|---|---|
| 公司与同业 | 用 XBorder 研究 601318，读原版报告，解释同行选择、历年经营表现和估值局限。 |
| 多标的比较 | 比较 601318 和 601628 的三情景、7% 回报要求和数据质量，注明各自币种。 |
| 基金 | 查 510300 ETF 的三情景、资料日期和模型依据。 |
| 报告 | 把 601318 的 XBorder 原版 Markdown 报告发给我。也可以明确要图文 PDF 或附带 HTML。 |
| 条件提醒 | 预览 601318 基准情景、7% 要求回报率的估值线，到价发简报。 |
| 假设试算 | 现在按公司实现油价 50 USD/bbl 试算 00883 估值。 |
| 事件触发 | Brent 跌至 50 美元/桶时再用默认模型估 00883，先给我看条件。 |

首次查询可能返回任务编号。下一条消息说“查询任务状态”并附上编号，或说“取消任务”并附编号。一次最多查 5 个同类证券。A 股、港股要说清上市地。代码有歧义、缺数据、拒估时，以工具返回为准。开放能力与可估值证券范围是两件事。

`valuation_get` 查询或跟踪任务。`valuation_report read` 分页读同一快照的原文，支持按章节查资料。`prepare` 生成预览，`find` 查本会话历史，`resend_preview` 预览重发。股票原版传 `original=true`，图文版可附 HTML。基金和参考估值交付原版 Markdown。发送前核对附件、受众、快照和时间，单独回复确认语。

`valuation_assumption` 只接受引擎声明支持的公司实现油价假设，市场油价条件与经营假设分开处理。`valuation_trigger_preview` 和 `valuation_trigger_confirm` 管理股票静态价格线和支持的油价条件。基金不能挂估值线。报告发送和规则写入分别确认，预览本身不会创建提醒。

## 服务器与资料时效

生产使用 XBorder 1.7.2 的 Git 归档 `be2fe58`。启用 `interactive.feishu.assistant.valuation`，设置绝对路径 `python` 和 `engine`。前者使用独立虚拟环境，后者指向含 `xborder/__main__.py` 的目录。Linux 图文报告使用 WeasyPrint、中文字体和内嵌图表。引擎接收公开市场数据，不接收飞书、模型或交易账户凭据。

快照复用上限 24 小时，还会检查报价日期、来源和引擎指纹。源数据有各自的有效期，例如 Yahoo 图表为 15 分钟。显式刷新会重新请求源站。服务器遭遇 403 时，刷新可能失败。仅凭同步历史资料不能保证下个交易日可用。

## 手动同步公开响应

在 TEK 根目录运行。用独立的 XBorder 缓存目录，先确认预览数量。省略 `--apply` 不会上传。`--chart` 仅在用户运行该命令时调用原生行情采集器，不启动估值或后台服务。可重复指定代码。港股对应 A 股、汇率与同行等额外来源也需要各自的有效响应。

```powershell
python scripts/sync_xborder_sources.py --cache .tmp/xborder-public --engine ../dsh-plugins/packages/xborder/engine --chart 510300.SS --chart 601318.SS --chart 2318.HK --chart 600938.SS --chart 0883.HK
python scripts/sync_xborder_sources.py --cache .tmp/xborder-public --apply
```

已有原生缓存时也可以直接指定 `--cache`。工具只处理目录顶层有效的白名单公开响应，使用部署 SSH 配置。接收端二次核对缓存键、哈希、有效期和来源，只写较新的记录。不传配置、私人报告、数据库或登录态。同步后先在飞书普通查询，不要要求强制刷新。
