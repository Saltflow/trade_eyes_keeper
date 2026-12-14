# 本机快速开始

使用 Python 3.10 或更高版本，在仓库根目录的独立环境执行。

```sh
python -m pip install -r requirements.txt
python -m pip install pytest pytest-mock
python main.py --help
python -m pytest -q tests/validation tests/test_scope_boundary.py tests/test_reference_config.py
```

首次运行时复制 [示例配置](../../config/config.yaml.example) 为 `config/config.yaml`，填入自己的标的，按[配置指南](../configuration.md)设置渠道和凭据。已有环境不要覆盖配置。PDF 排版需 XeLaTeX 和中文字体。仅开启飞书 Pi 时才需要相应的 Node 运行环境，见 [Bot 设置](feishu_telegram_setup.md)。

| 命令 | 用途 |
|---|---|
| `python main.py --status` | 读取本机心跳。这里看不到其他服务器的运行情况 |
| `python main.py --once` | 请求一次完整日报 |
| `python main.py --brief morning_snapshot` | 使用指定简报配置运行一次 |
| `python main.py --service` | 常驻运行调度、触发器及已配置的 Bot |
| `python main.py --interactive` | 启动 Bot 交互。可能处理真实命令和触发器 |
| `python main.py --backfill-point-in-time-data` | 回填历史资料，涉及外部数据源和本机写入 |

运行报告前确认通知目标。只验证代码时使用上面的测试命令，避免在生产配置下启动第二个服务实例。
