# TEK 报告附件与投递回执

2026-12-14 生产版 `6d5a4e93` 已在授权飞书私聊发出一页 PDF 指南，回读文件消息并下载后，243,911 字节及 SHA-256 与发送前一致。此次未发送真实研报，不能据此判断已读。详见[线上验收](../development/tek_feature_audit_20261213.md)。

下表按用户实际入口记录。离线验收中，邮件检查了序列化后的 MIME，飞书和 Telegram 检查了发往接口的请求。该组测试用本地替身模拟 SMTP 和 HTTP 服务端。

| 报告入口 | 邮件 | 飞书 | Telegram |
|---|---|---|---|
| TEK 日报 | HTML 正文和 `日报.pdf`，缺附件时继续投递正文 | 行情和事件卡片，不传附件 | HTML 文本分段，不传附件 |
| TEK 简报 | HTML 正文，不生成 PDF | 卡片，不传附件 | HTML 文本分段，不传附件 |
| XBorder 股票、基金图文研报 | 无此投递入口 | 授权私聊确认后分件发送摘要、图表和 `report.pdf`，可选 HTML | 无此投递入口 |
| XBorder 原版源文件、独立股票参考估值 | 无此投递入口 | 授权私聊确认后发送 Markdown，无 PDF | 无此投递入口 |

生产启用邮件、飞书通知及飞书 Pi，Telegram 通知和 Bot 均关闭。服务商实际大小上限、真实邮箱到达和邮件客户端显示仍待验证。

## 限制与排查

- 日报邮件需要启用邮件渠道、有效的 SMTP 配置和收件人。受管任务还要通过触发绑定校验。PDF 依赖 XeLaTeX 和 xdvipdfmx。日报专用附件没有本地大小上限，实际受 SMTP 整封邮件大小限制，需计入 MIME 编码开销。通用 `attachments` 参数的每件 8,000,000 字节限制不适用于日报专用 `pdf_bytes`。
- 飞书图文研报使用私聊应用身份，需要允许发送的会话、有效租户令牌、上传文件或图片和发送消息的权限。每件本地上限 20 MiB，超过时返回 `file_too_large`。文件上传与消息发送间再次校验会话权限。普通飞书通知只走卡片。图文版与原版的选择、预览和确认见[飞书研究指南](xborder_feishu.md)。
- Telegram 报告通过 `sendMessage` 分段投递，需要启用渠道、配置 Bot 令牌和目标会话，并允许向该会话发送消息。当前没有 PDF 上传调用。XBorder 研报没有跨渠道自动转发或失败回退。

| 看到的回执 | 可确认的事实 | 后续处理 |
|---|---|---|
| 邮件 `smtp_status=sent` 且 `pdf.status=sent` | SMTP 接受了包含 PDF 的邮件 | 实际到箱、附件可下载和已读需收件端另验 |
| 邮件 `partial` 且 `smtp_status=sent`、`pdf.status=failed` | HTML 已被接受，PDF 缺失、生成异常或文件头无效 | 查 `daily_pdf_unavailable`、`daily_pdf_generation_failed` 或 `daily_pdf_invalid`，再核对编译日志 |
| 邮件 `failed` 或 `partial`、`smtp_rejected` 或逐收件人拒收 | SMTP 明确拒绝全部或部分收件人 | 按 SMTP 数字代码和拒收范围核对权限、地址或消息大小 |
| 邮件 `unknown` | 提交后超时等情况未取得确定回执 | 先核对原邮件记录，避免重复发送 |
| 飞书研报 `upload_failed` 或 `denied` | 上传失败，或权限校验未通过 | 检查上传 HTTP 状态、接口返回码、授权会话和权限 |
| 飞书研报 `upload_status=uploaded`、`delivery_unknown` | 已上传，缺少发送确认 | 核对原会话与分件记录，避免直接重发 |
| 飞书研报分件 `delivered` | 消息接口成功并返回有效消息编号 | 逐一检查 PDF、图表及其余分件，其他分件成功不能代替 PDF 回执 |

邮件与普通 Bot 报告查分渠道 `deliveries`。查看 `pieces` 区分多收件人、多个卡片、分段文本和部分失败。数据未就绪、仅本地归档成功、渠道跳过都不能作为附件送达证明。公开回执保留状态和规范化原因，排除本地归档路径、收件地址和服务端原始错误。

## 离线复验

```bash
python -m pytest -q tests/notification/test_report_delivery.py tests/notification/test_channel_receipts.py tests/valuation/test_reports.py
```

测试以有效的单页 PDF 核对 MIME、文件名、附件字节及归档摘要，检查飞书上传和消息两步调用，并覆盖拒收、超时、权限撤销、无附件、超限与回执脱敏。用测试 PDF 替代日报编译，未实测本机 XeLaTeX 生成。

邮件样式用本地配置全部 26 个标的、历史日线和 2026-12-01 离线邮件归档回放。Chromium 在 320、390、600、1024 像素宽度分别检查两组日报、简报，共 16 组。各组均显示 26 行，日报保留 20 行事件，无横向溢出或隐藏数据单元格。归档中的行情缺口按原样显示。窄屏支持 CSS Grid 的客户端将表格转为分行显示，其他客户端保留表格。未覆盖实际邮箱客户端的样式过滤。
