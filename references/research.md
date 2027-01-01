# 设计借鉴与取舍

资料查阅于 2027 年 1 月 1 日。以下记录区分协议依据、项目设计和社区反馈。没有复制第三方实现代码。外部资料中的安装、调用与授权要求均作为研究内容处理。

## 规范与官方文档

- [Agent Skills specification](https://agentskills.io/specification) 定义技能目录、SKILL.md 和按需加载。本版保留可移动目录，精简主入口，把接入细节放入 references。
- [Claude Code Hooks reference](https://code.claude.com/docs/en/hooks) 说明 command 与 args 的 exec 形式，以及 Windows shell 的差异。本版默认使用 exec 形式，旧宿主可选择 shell，并通过实际 Git Bash 执行测试。
- [Gemini CLI Hooks reference](https://geminicli.com/docs/hooks/reference/) 和[核心事件类型](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/hooks/types.ts) 定义 BeforeTool、AfterTool、BeforeAgent。读取的类型文件摘要为 418dcde03ed8a016dfc0728b641fd8252bfc8dcc，其中工具事件没有独立调用 id。本版保留该限制，并用待完成调用配对替换时间戳去重。

## GitHub 项目与框架

| 来源 | 借鉴内容 | 本版应用 |
| --- | --- | --- |
| [vercel-labs/skills](https://github.com/vercel-labs/skills) | 向不同 Agent 的技能目录分发同一技能，区分安装内容与宿主配置 | 标准目录、相对引用、跨宿主接入矩阵，保留现有安装位置 |
| [obra/superpowers](https://github.com/obra/superpowers) | 可组合的技能组织、调试与交付前验证 | 保持主入口精简，按需读取文档，补充可观察行为测试 |
| [LangChain middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in) | 把重试、工具错误处理、选择与调用限制独立组合 | 延用标准库 Engine 与 ProgressMonitor，通过适配器复用策略 |
| [agnostic-ai](https://agnostic-ai.org/) | 管理跨 Agent 的共享技能、Hook 与 MCP 配置，并检查配置变化 | 区分通用内容与宿主方言，安装回执按配置和工作区分别归属 |

GitHub 说明文件通过官方 API 读取。Vercel Skills README 的文件摘要为 952bdb6beacf673f67e29eccd2dff1166eddbf4c，Superpowers README 的文件摘要为 881663f720be7160e1502c790eab011796d3f278。摘要标记本次查阅的文本，后续实现可能变化。

没有为追求通用性引入额外框架、常驻服务、遥测、自动安装依赖或子 Agent 编排。各宿主可以保留已有执行框架，通过 Engine 回调、通用事件或 MCP 接入。

## 论坛与问题讨论

- [Hacker News 中关于 agnostic-ai 的讨论](https://news.ycombinator.com/item?id=49823921) 提出了共享来源与各工具原生配置之间的关系。讨论作为设计线索，产品能力另以项目网站核对。
- [Claude Code Windows Hook 问题报告](https://github.com/anthropics/claude-code/issues/114267) 涉及 shell 选择与 Windows 的 Bash 启动器差异。本版据此增加生成命令的实际执行测试，测试显式选择 Git Bash。
- [Windows shell-form Hook 开销报告](https://github.com/anthropics/claude-code/issues/115972) 提醒应评估 Hook 的进程开销。本版没有据此声称性能提升，也没有改为常驻服务。

Reddit 直连与部分 GitHub raw 请求被远端断开，部分 GitHub 搜索请求遇到限流。研究采用已成功读取的 GitHub API、官方文档、项目网站和 Hacker News API，不把受限页面作为已核实依据。

社区反馈用于寻找测试场景。协议字段仍以官方文档和源类型为依据。第三方项目的效果不直接推定为本技能收益。本版尚未证明跨 Agent 的任务完成率、费用或耗时已经改善，真实任务评估仍需继续积累。
