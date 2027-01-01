# Codex 原生工具钩子接入

本适配器通过 Codex 的 PreToolUse 和 PostToolUse 命令钩子接入运行时。沿用 ProgressMonitor 的连续失败判断，使用 SQLite 在独立钩子进程之间保存状态。

## 行为范围

- 默认在同一用户轮次中，相同工具和相同参数明确失败两次后，执行前钩子拒绝后续相同调用。计数要求宿主实际派发包含明确状态的执行后事件。
- 修改参数、选择其他工具或开始新的用户轮次后，可以重新评估。
- 工具返回成功状态时清除该请求尚未受阻的失败计数。未知输出保留未知，不通过文本中的 error 或 failed 等词猜测失败。
- 跨进程保留计数，并通过事务处理并发事件。重复事件不重复计数。
- 默认没有总调用次数上限。可用 --max-calls 为单个执行轮次设置上限，0 表示关闭该限制。
- SQLite 保存摘要、计数、状态与时间，不保存命令、参数、页面正文或工具输出。处理新事件时清理超过 7 天的旧记录。
- 钩子异常时提示并保留宿主原有流程。宿主的沙箱与权限决定继续生效，适配器不输出 allow，也不授予额外权限。

当前识别结果对象中明确的 exit_code、isError、ok 字段，也检查 MCP 结果的 structuredContent 中同名字段。MCP 结果本身的 isError 为 true 时优先计为失败。structuredContent 的失败状态可以表示工具正常返回但业务执行失败。

字符串正文始终保留未知，即使正文看起来像 JSON 或包含退出码提示。content 文本块、output 字段和任意嵌套数据也不会被当成状态。执行成功信号仅用于重试计数，任务结果的质量仍由调用方或 Engine.execute 的独立验收器检查。

适配器不会自动重写命令或调用备用工具。收到拦截后的参数修正、工具选择和任务规划由宿主模型处理。Session 与 Engine.execute 的完整任务预算和验收能力仍可按 [Python 接入说明](integration.md) 集成。

需要补齐当前宿主的命令退出码和 MCP 错误返回事件时，使用 [app-server 事件桥接](codex-app-server.md)。该入口适用于能够配置 stdio 启动命令的客户端，增强能力在通过桥接启动的新会话中生效。

## 注册与卸载

先安装完整技能。在技能目录执行下面的命令，并将工作区路径替换为实际范围。

~~~powershell
python -X utf8 -B scripts/install_codex_hooks.py --workspace-root "D:\AI agent\codex"
~~~

脚本合并用户目录的 hooks.json，保留其他钩子。已有文件写入备份，只移除本适配器登记的命令。命令自身检查工作区范围，其他目录保留正常流程。该设置存放在用户 hooks.json，适用范围由 --workspace-root 限定。

首次注册或钩子配置改变后，通过 Codex 的 /hooks 查看并信任。安装器保留宿主的审查步骤。更改脚本行为后也应重新查看变更。

需要移除时，在同一安装目录执行下面的命令。

~~~powershell
python -X utf8 -B scripts/install_codex_hooks.py --workspace-root "D:\AI agent\codex" --uninstall
~~~

状态查询可以直接运行。

~~~powershell
python -X utf8 -B scripts/codex_hook.py --workspace-root "D:\AI agent\codex" --state-dir "$env:USERPROFILE\.codex\tool-first-discovery\state" --status
~~~

## 已知边界

覆盖范围取决于当前 Codex 版本实际派发的工具钩子。本地在 codex-cli 0.180.0-alpha.5.1 的新 app-server 会话中进行实测，得到以下结果。

| 调用类型 | 实际事件与行为 |
| --- | --- |
| 原生命令执行 | 收到执行前后事件，但执行后 tool_response 仅含 stdout 正文，没有退出码，保留未知，默认无法按失败次数拦截 |
| MCP 返回 structuredContent.ok=false 且 isError=false | 收到执行后事件，两次失败后第三次被宿主拒绝，第三次没有进入 MCP 工具，修改参数后可执行 |
| MCP 返回 isError=true | 当前版本未派发执行后事件，无法累计这些失败 |

上述验证使用回环 HTTP 固定响应和本地 stdio MCP 工具，不调用外部模型。新 app-server 会话已确认钩子启用且受信任，现有桌面对话是否热加载这次配置尚未验证。

原生文件读取、搜索、浏览器和计算机操作等类别尚未完成逐项实测，本适配器不声明覆盖所有工具。通过 --max-calls 显式启用的总调用上限不依赖结果分类，但会限制成功调用，仅在任务确有需要时设置。

异步工具先返回运行句柄时属于未知结果，后续轮询是否能关联到原调用取决于宿主事件结构。当前原生钩子模式保守保留未知。桥接模式可以将随后收到的明确完成事件关联到原调用。缺少 session_id、turn_id 或调用标识时不实施拦截，避免将未知轮次误当成整个会话。工具返回的显式状态可能只说明调用成功，不说明业务结果完整。

钩子不提供网络隔离、文件权限隔离或全局安全审计。需要严格验收的任务继续使用 Engine.execute，并由宿主负责对应的权限与网络控制。
