# MCP stdio 代理适配器

`scripts/mcp_guard_proxy.py` 是一个仅用 Python 标准库的 stdio MCP 代理：包在任意 stdio MCP 服务器外，拦截重复失败的相同工具调用。它不需要修改 MCP 客户端或上游服务器。

## 用法

把客户端配置中的 MCP 服务器命令改为经代理启动：

~~~json
{
  "mcpServers": {
    "filesystem": {
      "command": "python",
      "args": [
        "C:/Users/you/.codex/skills/tool-first-discovery/scripts/mcp_guard_proxy.py",
        "--failure-limit", "2",
        "--",
        "npx", "-y", "@modelcontextprotocol/server-filesystem", "D:/workspace"
      ]
    }
  }
}
~~~

`--` 之后是上游 MCP 服务器命令和参数，原样传给子进程。

参数：

- `--failure-limit N`：同一工具同一规范化参数连续失败多少次后拦截，默认 2，必须为正整数。
- `--retention-seconds S`：失败记录的保留/过期时间，默认 3600，必须为有限正数。
- `--state-dir DIR`：SQLite 状态目录，默认 `~/.tool-first-discovery/mcp-guard`，文件为 `mcp-guard.sqlite3`。
- `--store-timeout-seconds S` 为每次状态操作的 SQLite 锁等待与重试设置总预算，默认 0.5 秒，必须为有限正数。建表和写入共用这个预算。
- `--memory-only`：只在当前代理进程内保存状态，不写磁盘。
- `--server-id ID`：区分不同上游服务器的状态命名空间，默认取上游命令列表的摘要。

## 行为

- 所有 JSON-RPC 消息按原始字节透传（initialize、tools/list、通知、服务端请求、客户端对服务端请求的响应、非 `tools/call` 请求、上游响应与非 JSON 行）。
- 客户端发出的 `tools/call` 按 `server_id + 工具名 + 规范化 arguments` 归并；连续失败达到阈值后，后续相同调用由代理本地返回 MCP 工具错误结果（`isError: true`，`content` 含原因文本），不再发给上游服务器。
- 失败判定只看机器状态：`result.isError == true`、JSON-RPC `error`、`structuredContent` 中的 `isError` / `exit_code` / `ok`；不读取 `content`/文本。`structuredContent` 即使没有 `content` 列表也会检查（0.5.0 修复）。多个信号冲突时失败优先；字段类型不合法时保留 `unknown`。
- `tools/call` 返回结果对象且没有显式失败标记时视为成功。
- 成功清零同一键的失败计数与连续尝试计数；已拦截的键不会因为并发迟到的成功而被解除，需等到记录过期。修改参数或换工具生成新键。
- 客户端 `notifications/cancelled` 会移除待关联调用，之后到达的响应只透传、不计入失败。
- 并发请求按 JSON-RPC `id` 关联响应（区分数字 `1` 与字符串 `"1"`），支持乱序返回。
- 状态在多次代理进程间通过 SQLite 共享，使用 `BEGIN IMMEDIATE` 串行写入并清理超过保留期的记录；SQLite 不可用或损坏时回退到进程内存，并在 stderr 警告一次。状态操作的锁等待受统一重试预算限制，随后继续转发；普通文件系统调用与调度延迟不属于硬实时保证。

## 限制

- 仅支持 stdio 传输；HTTP/SSE MCP 不在本版本范围。
- 仅覆盖走 MCP 的工具调用；coding agent 自带的 shell/文件编辑工具需要进程 hook 或协议桥接适配器。
- 不做输出质量验收或已验证方法复用；工具“返回成功”不等于“结果达标”，这部分仍由 `Engine.execute` 与宿主验收器负责。
- 代理自身失败采取放行策略（不阻断、不修改宿主权限与沙箱）；不自动批准审批请求。
- 不修改 `tools/list`，也不隐藏工具。

## 测试

~~~powershell
python -X utf8 -B -m unittest discover -s tests -v
~~~

`tests/test_mcp_proxy.py` 与 `tests/fake_mcp_server.py` 覆盖透明转发、阈值拦截、参数顺序无关、structuredContent-only 失败、JSON-RPC error、成功清零、并发乱序、数字/字符串 id、取消不计入、非 JSON 行透传、跨进程持久化、状态库损坏回退与干净退出。


## 0.7.0 并发与作用域说明

SQLite 的状态读取、计算、写回及过期清理在同一个 BEGIN IMMEDIATE 事务中执行，多个代理进程并发记录同一请求不会覆盖彼此的计数。参数中的 --server-id 区分逻辑服务器，默认值仅取命令列表摘要。相同命令搭配不同工作目录或环境变量时应显式提供不同 server-id。

该模式按保留时间共享失败状态，不提供用户轮次自动重置。需要按宿主轮次和调用 id 精确管理时，可选择 generic-hooks.md 中的通用事件入口。

## 0.8.0 故障恢复

完成事件带有唯一编号、分类和观测时间。写入恢复时，在同一个事务中插入待提交事件，按完成观测时间和稳定编号重放近期事件，再保存聚合计数。相同事件重复提交会去重。后续 check 也尝试写回当前键的待提交事件，因此已受阻请求无需再次执行工具即可恢复共享状态。

近期事件在保留窗口内留作恢复依据，更早的已提交事件折叠为检查点，持续活跃的失败计数不会因整理记录而重置。未提交事件超过保留窗口后不再补交，避免很久之前的离线结果重新影响当前请求。事件先后依赖同一机器的观测时钟，同时间戳使用稳定编号排序，不能据此证明分布式因果顺序。

内存回退仍仅属于当前进程。数据库持续不可用时其他进程看不到这些事件，进程退出会失去尚未提交的事件。本模式用于重复失败控制，继续采用状态故障时放行的策略。

旧版数据库的聚合状态会自动导入检查点。共享同一状态目录的代理应一起升级，旧版写入器不维护新事件表。需要逐步升级时，为两个版本配置独立状态目录。

0.8.0 还通过真实 Codex CLI 与 app-server 模型调用验证了代理路径，测试工具由本地可观测服务器提供。具体逐轮结果随交付验证记录保存。该验证不代表所有 MCP 客户端、其他传输或原生内置工具均已接入。

## 输入和退出

代理入口读取客户端二进制管道或重定向文件，按原始换行拆分后转发，分段到达的输入会先组合。上游退出后，输入读取线程会响应停止事件，代理保留上游退出码。Windows 下不使用交互式控制台作为 MCP 输入管道。

JSON 可解析而门控观测失败时，例如摘要不能编码某些孤立 Unicode 转义，代理在 stderr 提示异常类型一次，保留原始请求与结果的传输。提示不包含参数或正文，具体数据是否接受由上游协议实现决定。
