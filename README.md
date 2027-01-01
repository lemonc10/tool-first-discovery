# tool-first-discovery

一个 Agent Skill：当跨工具任务出现**能力缺口、反复无进展或输出未达标**时，先盘点需求，再发现并组合工具，验证结果并复用已验证的方法。适合网页读取、附件处理及多步骤交付中的工具选择与恢复。

版本：0.8.0

## 目录

- `SKILL.md` — 技能说明（Agent Skills 目录格式）
- `references/` — 各宿主接入方式与验证说明（宿主集成接口、通用 JSON 事件、MCP stdio 代理、Codex 原生 Hook、Claude Code / Gemini CLI 适配器等）
- `scripts/` — 可选 Python 辅助脚本（需要 Python 3.10+）：能力盘点、doctor、状态机 hook 适配器、MCP 代理等
- `tests/` — 测试（313 项）
- `CHANGELOG.md` — 版本变更记录

## 快速诊断

```
python scripts/doctor.py
```

## 接入方式

- 仅支持 Agent Skills 的宿主：加载 `SKILL.md` 的说明，按需手动运行脚本。
- 自建 / 可扩展宿主：见 `references/integration.md`（`Engine.execute` 回调适配）；工具执行前后可调本地进程的宿主：见 `references/generic-hooks.md`（通用 JSON 事件）；MCP 客户端：见 `references/mcp-proxy.md`；Codex：见 `references/codex-hooks.md` 与 `references/codex-app-server.md`。
- 脚本只对实际接收到的事件和结构化状态生效，无法单独保证宿主的模型决策与输出质量。
