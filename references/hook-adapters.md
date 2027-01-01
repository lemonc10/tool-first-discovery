# 宿主命令 Hook 适配器

scripts/hook_adapter.py 把宿主输入归一化后写入 SQLite，再把重复失败判决编码为对应宿主的输出。通用自建宿主事件另见 [generic-hooks.md](generic-hooks.md)。

## 支持矩阵

| Provider | 事件 | 轮次 | 调用关联 | 拒绝输出 |
| --- | --- | --- | --- | --- |
| claude-code | PreToolUse、PostToolUse、PostToolUseFailure | prompt_id，缺失时退回 session_id | tool_use_id | hookSpecificOutput.permissionDecision=deny |
| gemini-cli | BeforeTool、AfterTool、BeforeAgent | BeforeAgent 的轮次标记，缺失时按 session | 同一 session、工具、工作目录与参数的待完成调用 | decision=deny，附带 reason |
| codex | PreToolUse、PostToolUse | 必需的 turn_id | tool_use_id | 委托现有 CodexHookStore |

Claude Code 的 PostToolUse 表示执行完成，显式结构化失败仍优先。PostToolUseFailure 中的中断不累计失败。Gemini CLI 同时检查可信响应的 error 字段。缺少可信结果的事件不从正文推断退出码。

## 安装与预览

在技能实际目录使用以下命令。示例工作区替换为当前授权范围。

~~~text
python scripts/install_hook_adapter.py --provider claude-code --workspace-root /absolute/project --dry-run
python scripts/install_hook_adapter.py --provider claude-code --workspace-root /absolute/project
python scripts/install_hook_adapter.py --provider gemini-cli --workspace-root /absolute/project
~~~

默认写入项目 .claude/settings.json 或 .gemini/settings.json。--scope user 改为用户配置，--config 可以指定配置文件，--state-dir 指定状态目录。默认状态目录为用户目录下的 .tool-first-discovery/hooks/<provider>。

安装器只登记本适配器，不自动信任 Hook，也不改变审批或沙箱。写入后按宿主的实际审查流程启用，并验收第三次相同失败调用确实未执行。

Claude Code 默认采用 command 与 args 分离的 exec 形式，避免路径被 shell 重新解析。使用不支持该形式的旧宿主时，可以指定 --command-mode shell。Windows shell 模式显式选择 Bash，并使用正斜杠路径和 POSIX 引用。应确保宿主能够找到 Git Bash。

Gemini CLI 使用命令字符串。Windows 下安装器生成 UTF-16LE 编码的 PowerShell 调用，路径作为 PowerShell 字面量传递，并显式设置标准输入输出的 UTF-8 编码。不会修改执行策略。其他系统采用 shell 参数引用。

--failure-limit 默认为 2，--max-calls 默认为 0，表示不设置每轮总调用预算。策略参数可以在安装时指定。适配器本身支持 --status 和 --reset，二者沿用相同 provider、state-dir 和 workspace-root 参数。

## 合并、备份与卸载

安装回执为状态目录中的 installation.json。schema_version=2 按 provider、配置路径和工作区保存独立记录，多项目与用户级配置中的多个工作区可以并存。

handler 的 command、args、shell 和 type 一起参与归属判断。使用相同 Python 的其他 Hook 会保留。安装器迁移与当前配置匹配的 0.6.0 旧回执，不根据脚本名称猜测其他 Hook 的归属。

修改配置前在状态目录的 backups 中保存原字节，并原子替换配置和回执。回执写入失败时恢复原配置。使用相同参数加 --uninstall 移除对应工作区的自有 handler，保留其他设置。

旧版本如果已经覆盖了其他项目的历史回执，丢失的归属无法完整重建。可检查旧备份和 dry-run 结果再清理遗留项。本版不依据相似命令删除用户配置。

## Gemini 配对边界

每个 BeforeTool 建立独立的待完成调用，时间戳相同也分别计数。AfterTool 按相同会话、工具、工作目录和参数完成最早的待完成调用，沿用其原始轮次。因此迟到结果不会直接记入刚开始的新轮次。没有待完成调用的 AfterTool 会被忽略。

源事件没有调用 id，多个完全相同的并发调用无法精确区分完成顺序。存在多个相同待完成调用时，也无法可靠区分重复投递与第二个真实完成事件。需要精确关联、重发去重或严格的并发轮次隔离时，使用带 call_id 的通用事件入口、MCP 代理或宿主原生回调。仅注册工具事件时，失败记忆按 session 保留，安装器会同时登记 BeforeAgent。

本版为旧 calls 表添加 input_key 摘要列。升级前已经在途的无 id 调用缺少该摘要，其迟到结果会被忽略。后续调用正常登记。

## 验证范围

已有固定 payload 与独立进程测试，新增覆盖 exec 参数、真实 Git Bash、系统 shell、中文输入输出、第三次拒绝、多项目与用户级安装、迁移、回执写失败恢复及同时间戳配对。

尚未启动真实 Claude Code 或 Gemini CLI 会话进行端到端验收。生成配置能执行和宿主实际加载配置分别验证。输出质量、自动替代工具选择和模型任务规划继续由宿主或 Engine.execute 负责。
