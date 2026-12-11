# 全仓库架构现状图谱

直接用浏览器打开 [current-state.html](current-state.html)。HTML 内嵌全部数据、CSS、JavaScript 和 SVG，可单独复制、断网使用，无 CDN、远程字体或 JS 依赖。代码文件链接相对仓库根目录定位；将页面单独移走后，图仍可用，但源码链接不再对应原仓库。显示的行号用于编辑器查阅，浏览器不会自动跳到该行。

基线：`master @ 38b200a5ff079f8f993cd43074ad19d3d54bab81`，核查日期 2026-12-11。依据当前代码、调用关系和文件清单，不以旧文档描述代替实现。不包含风险评级、改进建议或缺陷列表。

## 视图与操作

| 视图 | 内容 | 节点出现数 |
| --- | --- | ---: |
| 01 端到端全景 | 外源、采集、Session、报告通知、Bot、触发、执行与部署 | 12 |
| 02 数据与存储 | CSV、缓存、PIT 两仓、应用运行 DB、Authority 账本、归档、fixtures | 16 |
| 03 报告生产链 | CLI→worker→Session；事件/展示、普通与触发渠道、邮件 PDF | 12 |
| 04 普通触发器 | 价格、日期、通用事件、dividend.next_payment、dividend.lifecycle | 12 |
| 05 分类公告链 | announcement.classified 的 planner→collection→admission→store→release→report | 12 |
| 06 运行时与部署 | RuntimeService、两种 Trigger Runtime、systemd、部署、heartbeat、build_info | 12 |
| 07 策略与历史分析 | 策略注册、PIT 特征、共享回测、固定策略 Docker、本地 Ke、退役边界 | 12 |
| 08 研究与共享平台 | 财务 CLI、多阶段研究、模型沙箱、Agent/Pi、模型网关、材料与执行库 | 12 |
| 09 源码覆盖 | 按模块展开受跟踪文件清单，区分直接证据与文件级盘点 | — |

点击节点或聚焦后按 Enter，右侧显示职责、真实文件/符号/行号、上下游、存储位置和事实边界。上下游按钮可跨图导航；顶部支持名称、类名和路径搜索。滚轮或 ± 缩放，拖动画布平移，“适应”恢复居中。

实线箭头表示标注的数据/依赖方向，虚线表示控制/调用。图是按职责合并的架构投影，不是完整函数调用图。存储视图包含独立账本/产物节点，未画线不表示没有调用者。

## 覆盖与对应关系

- 72 个唯一节点，跨 8 张图出现 100 次，80 条标注关系。
- 120 个直接证据文件；节点到文件/符号/行号/文件 SHA-256 的完整映射见 [source-evidence.json](source-evidence.json) 的 `nodes`。
- `views` 保存分组与连线；`inventory` 保存 915 个代码及支撑文件，包括全部 298 个受跟踪 `src/` 文件、scripts、tools、docker、tests、hooks、GitHub 模板及选定根入口/依赖文件。
- 120 是直接锚定文件数，915 是文件清单数；均不表示所有代码行、业务分支或运行数据已经动态验收。未跟踪输出、缓存和秘密配置不纳入源码模块统计。

现状中特别区分：旧固定报告调度不再注册；当前 CLI 没有 `--optimize`；普通触发与分类公告使用独立链路；`core.execution` 映射共享执行库；应用 runtime DB 与共享 Authority DB 各自绑定。`src/health_server`、`src/alerting`、`src/fundamental_quant`、`src/search/solvers` 的本地残留目录不等于当前受跟踪实现。

## 渲染验证与文件

验证摘要见 [render-validation.md](render-validation.md)，逐项机器记录见 [render-check.json](render-check.json)。总览截图：[current-state.png](current-state.png)；八视图与移动端截图在 [renders/](renders/)。

验收方已实际执行 `node docs/architecture/check_render.cjs`：132 项检查通过，完成 100 个节点出现位置的点击，页面 errors/exceptions 均为 0。

可复现构建和检查（在仓库根目录执行，不导入应用或启动业务服务）：

```powershell
python -B -X utf8 docs/architecture/build_current_state.py
node docs/architecture/check_render.cjs
```

构建脚本读取当前文件与 Git 清单，将 [atlas.template.html](atlas.template.html) 生成到自包含 HTML。检查脚本使用 Node 内置 CDP 客户端与本机 Edge，无额外 npm 包；浏览器可执行文件可用 `ARCHITECTURE_BROWSER` 覆盖。它在本目录新建 `.render-profile-*`，关闭自己启动的浏览器，写截图与结果。验收方已清理全部 `.render-profile-*`；只读检查确认当前目录不含临时 profile，不影响页面使用。临时目录不是页面依赖或需要分发的交付物。受限环境中使用 `--no-sandbox` 的独立无头测试进程，不修改用户浏览器配置。

## 未确认边界

本次没有读取或核验实际配置覆盖值、数据库业务内容、PIT 数据完整率、外部来源可达性、Docker 镜像和模型执行、生产 systemd/发布清单、Bot 连通性或通知送达。图中路径和开关缺省值来自代码，不是生产观测。没有运行日报、研究、回测、模型请求、邮件/飞书/TG 发送或业务 pytest；动态验收仅针对交付页面。

所有新增文件均在 `docs/architecture/`。未修改应用、配置、测试或生产规则；未 commit、部署或发送。
