# 跨 Agent 使用与支持范围

## 技能目录

保留名为 tool-first-discovery 的完整目录，SKILL.md 放在目录根部，scripts 和 references 保持相对位置。通过宿主已有的技能安装或加载机制登记该目录，并从宿主给出的技能位置定位脚本。

Agent Skills 规范定义了技能包格式与按需加载方式。具体宿主负责发现目录和选择技能。Codex、Claude Code、Gemini CLI 及其他 Agent 的原生 Hook 配置分别处理，加载本技能后可以先使用说明中的任务判断方法。

支持共享技能目录的环境可选用 .agents/skills/tool-first-discovery，实际位置以宿主文档为准。已有 .codex/skills 安装可以继续保留。避免把开发机上的用户目录、解释器路径或状态文件打包分发。

## 接入选择

| 方式 | 宿主需要提供的能力 | 当前验证覆盖 | 生效范围 |
| --- | --- | --- | --- |
| Skill 说明 | 读取 SKILL.md 与引用文件 | 格式、引用及独立 Agent 附件任务 | 由宿主选择并遵循说明 |
| Python Engine | 工具目录、执行回调、验收器 | 本地文件与固定回调集成测试 | 通过 Engine.execute 的调用 |
| 通用 JSON 事件 | 执行前后进程调用、明确的轮次和调用 id | 多个独立子进程及状态隔离 | 宿主实际发送且执行判决的调用 |
| MCP stdio 代理 | 可配置 MCP 服务器启动命令 | 本地协议、恢复与并发测试，真实 Codex CLI 和 app-server 模型调用 | 经过代理的 stdio MCP 请求 |
| Claude Code Hook | command hook，exec 形式或 Bash shell 形式 | 生成配置的实际进程执行与 Git Bash 执行 | 已登记、审查并实际触发的事件 |
| Gemini CLI Hook | BeforeTool、AfterTool、BeforeAgent | 生成命令在系统 shell 执行，含 Unicode 往返 | 已登记并实际触发的事件 |
| Codex Hook 与桥接 | 原生 Hook，可选 app-server stdio 入口 | 本版回归测试，历史 0.4.0 曾做真实宿主测试 | 已登记 Hook 与通过桥接启动的会话 |

表中的命令级测试不代表已完成真实 Claude Code 或 Gemini CLI 的端到端验收。其他 Agent 可以采用通用事件、Engine 或 MCP 接入，本包没有逐个实现所有产品的原生 Hook。

## 只读诊断

在技能实际目录运行 python scripts/doctor.py。诊断以 JSON 输出，兼容旧的 --json 参数，读取本包文件、Python 版本和 PATH，不读取宿主配置、不联网、不运行模型，也不安装或信任 Hook。

available 表示当前 Python 下所需组件存在。commands 中的 found_on_path 单独反映可执行文件是否可找到。active_in_current_host 保留未知，end_to_end_verified 默认为 false。宿主就绪与验收结果需要另行检查。

脚本目标运行环境为 Python 3.10 及以上，交付时以实际记录的解释器运行测试。语法兼容检查与完整运行测试分别记录。仅使用技能说明时无需 Python。

## 作用域与权限

通用事件按宿主、会话、用户轮次与工具输入隔离。原生 Hook 的作用域和事件标识由相应 provider 处理。Gemini 没有独立调用 id 时采用待完成调用配对，具体边界见 hook-adapters.md。

MCP 代理的状态按 server-id、工具与参数保存，默认保留一小时。多个逻辑服务器使用相同命令、不同工作目录或不同环境配置时，应显式设置不同 --server-id。该模式的状态可以跨用户轮次和代理进程共享。

本技能沿用宿主的权限、审批和沙箱规则。启用或迁移运行时接入时核对工作区范围，保留原配置与备份，在隔离目录验证后再应用到目标环境。
