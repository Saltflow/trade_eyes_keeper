# 飞书 / Telegram Bot 配置

HTTP/HTTPS health server 已整体下线。使用飞书/TG Bot 更灵活、更安全，接收命令只需服务器主动连接平台，无需公网回调或管理端口。

`notification` 控制日报、简报、告警和部署通知外发；`interactive` 控制管理命令接收。两个开关分别配置。凭证写在 `config/.env`。

## 飞书

### 仅接收推送

在群设置中添加自定义机器人，将其 Webhook 填入 `FEISHU_WEBHOOK_URL`，启用：

```yaml
notification:
  feishu:
    enabled: true
    msg_type: interactive
```

配置方法见[飞书自定义机器人官方文档](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)。这种机器人只发消息，管理命令需要下面的自建应用。

### 接收管理命令

在飞书开发者后台创建企业自建应用并启用机器人，配置消息接收事件 `im.message.receive_v1`。
私聊需要应用身份权限 `im:message.p2p_msg:readonly`，群聊 @ 需要
`im:message.group_at_msg:readonly`，回复需要 `im:message:send_as_bot`。
在事件订阅方式中选择“使用长连接接收事件”，发布应用并把机器人加入需要的聊天。

```dotenv
FEISHU_APP_ID=cli_your_app_id
FEISHU_APP_SECRET=your_app_secret
```

```yaml
interactive:
  feishu:
    enabled: true
    allowed_chat_ids: ["oc_your_chat_id"]
    rate_limit_per_minute: 10
```

可以显式使用 `allowed_chat_ids: ["*"]` 沿用当前群成员范围；此时能够向应用发消息的聊天都可调用管理命令。空列表仍表示没有授权聊天，不会放行。

本项目使用[官方 Python SDK](https://github.com/larksuite/oapi-sdk-python/blob/v2_main/README.md)的长连接接口，随 `requirements.txt` 安装。此模式不需要旧 HTTP 回调的 verification token、加密密钥或请求 URL；事件由使用应用凭证建立的连接接收。具体平台设置见[官方事件订阅说明](https://open.feishu.cn/document/server-docs/event-subscription-guide/event-subscription-configure-/request-url-configuration-case)。

## Telegram

通过 `@BotFather` 创建 Bot，取得 token。给 Bot 发消息后，通过官方 `getUpdates` API 获取目标 `chat.id`；群聊通常使用负数 ID，YAML 中仍写为字符串。

```dotenv
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHAT_ID=your_notification_chat_id
# 可选代理
TELEGRAM_PROXY=
```

```yaml
notification:
  telegram:
    enabled: true
    parse_mode: HTML
interactive:
  telegram:
    enabled: true
    allowed_chat_ids: ["your_management_chat_id"]
    rate_limit_per_minute: 10
    polling_interval: 2
```

管理白名单不会继承 `TELEGRAM_CHAT_ID`；该变量仅决定推送目标。Telegram 管理必须填写非空 ID 列表，不支持通配符。若以前配置了 webhook，应在切换前通过官方 `deleteWebhook` 清除；官方 API 的 webhook 与 `getUpdates` 互斥。[Telegram 官方接收 API](https://core.telegram.org/bots/api#getupdates)

## 启动与操作

运行 `python main.py --service` 启动常驻服务。`python main.py --status` 读取本机心跳。线上启用情况见[功能审计](../development/tek_feature_audit_20261213.md)。关闭通知不会停用命令接收，需分别核对 `notification` 和 `interactive`。

| 操作 | 入口 |
|---|---|
| 帮助与自选池 | `/help`、`/list`、`/add`、`/remove` |
| 手动报告 | `/daily`、`/brief`、`/brief afternoon`。可能向已启用渠道真实投递 |
| 参考账户 | `/ref_date` 查看基期，`/ref_position` 记录手动调整。先核对市场、代码、数量及价格 |
| 自动发报 | 通过飞书助手查看或管理受管触发器。旧固定频次入口已停用 |

## 飞书 Pi 助手

启用 `interactive.feishu.assistant.enabled` 前，配置模型凭据、聊天白名单和允许的能力。使用 Pi 后端，准备 Node 22.19 或更高版本，在 `tools/feishu-pi` 运行 `npm ci --ignore-scripts --no-audit --no-fund`。缺少依赖时检查服务日志和心跳。

先问“现在有哪些已启用的触发器”或“最近一份日报各渠道的回执是什么”。写入操作按工具返回的预览与确认流程办理。旧投研任务和策略回测不再可用。估值与挂线需要单独配置 [XBorder 接口](xborder_feishu.md)。
