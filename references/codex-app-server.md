# Codex app-server 事件桥接

需要覆盖原生命令退出码和 MCP 错误返回时，可以将现有 stdio app-server 客户端的启动命令改为本包的桥接入口。桥接启动自己的 Codex app-server 进程，读取公开协议的 item/completed 事件，与已经登记的执行前钩子共享状态。

桥接只观察服务端结果。协议消息按原始字节转发，审批请求和客户端答复保持原样。它不会自动批准请求、修改沙箱、重写命令或授予权限。

## 使用条件

先按 [原生钩子接入说明](codex-hooks.md) 安装、登记并审查钩子。桥接与钩子需要使用相同的工作区、状态目录和失败阈值。

在安装目录运行就绪检查。该检查只调用初始化与钩子列表接口，不运行模型或工具，不替用户建立信任。

~~~powershell
python -X utf8 -B scripts/codex_app_server.py --workspace-root "D:/AI agent/codex" --check
~~~

ready 为 true 表示登记的执行前后钩子已启用、受信任，范围与失败策略一致。这项检查不证明客户端已经切换到桥接入口，也不验证未来工具结果的语义质量。

## 接入客户端

将 stdio 客户端原先用于启动 codex app-server 的命令替换为下面的命令。启动后，客户端继续通过 stdin/stdout 发送与接收原来的 JSON-RPC 消息。

~~~powershell
python -X utf8 -B "C:/Users/27990/.codex/skills/tool-first-discovery/scripts/codex_app_server.py" --workspace-root "D:/AI agent/codex" --state-dir "C:/Users/27990/.codex/tool-first-discovery/state"
~~~

这是一条协议服务启动命令。在终端单独运行会等待客户端输入，不会显示交互式聊天界面。本包不修改官方桌面应用的内部启动配置，不为正在运行的桌面对话热切换进程。

Python 客户端可以直接创建子进程。

~~~python
import subprocess
import sys

process = subprocess.Popen(
    [sys.executable, "-X", "utf8", "-B",
     "C:/Users/27990/.codex/skills/tool-first-discovery/scripts/codex_app_server.py",
     "--workspace-root", "D:/AI agent/codex"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
    encoding="utf-8",
)
# 使用现有客户端执行 initialize、thread/start 和 turn/start。
# 宿主审批请求继续由该客户端处理。
~~~

分隔符 -- 后的参数原样交给原生 app-server。可指定 --codex 选择已安装的可执行文件。服务只支持 stdio，不额外开放网络监听端口。

~~~powershell
python -X utf8 -B scripts/codex_app_server.py --workspace-root "D:/AI agent/codex" -- --enable hooks
~~~

正常启动会先执行就绪检查，登记或信任缺失时报告具体缺口并退出。已经自行检查这些条件的嵌入式客户端可以使用 --skip-readiness-check。该参数只省略本包的启动检查，Codex 自身的钩子信任和权限控制继续生效。

## 结果关联

- 原生钩子提供 session_id 与 tool_use_id。完成事件提供 threadId 与 item.id。当前实测版本中二者可以对应。
- 只接受已经由原生执行前钩子登记的调用，未配对、范围外、已经拒绝或已经过期的调用均不建立新的失败记录。
- 命令只采用宿主的 exitCode。执行中、权限拒绝或缺少退出码时保留未知，不解析 aggregatedOutput。
- MCP 的 failed 状态计为失败，优先于工具结构化内容中的成功值。completed 状态下继续检查 structuredContent 的明确失败字段。
- 结果事件与执行后钩子可按任意先后次序到达，同一调用仅计一次。原生钩子的 unknown 可以由随后收到的明确完成事件补齐。
- 进程正常关闭时结束自己启动的宿主。客户端输入结束或中断时同样清理子进程，不保留常驻监听服务。

SQLite 继续只保存摘要、计数、分类与时间，不持久化转发的命令、正文或结果。桥接内存中短暂处理协议消息。桥接不改变 Codex 自身的历史记录和日志设置。

## 策略配置

默认失败阈值为 2，总调用上限为 0，表示关闭总上限。需要自定义时，登记钩子和启动桥接应使用相同参数。变更钩子命令后仍需通过宿主正常审查。

~~~powershell
python -X utf8 -B scripts/install_codex_hooks.py --workspace-root "D:/AI agent/codex" --failure-limit 3 --max-calls 20
python -X utf8 -B scripts/codex_app_server.py --workspace-root "D:/AI agent/codex" --failure-limit 3 --max-calls 20 --check
~~~

参数仅对本适配器生效，不扩展用户对工具的授权。

## 验证与边界

在 codex-cli 0.180.0-alpha.5.1 中，通过本地固定 Responses API 响应与真实 app-server 验证原生命令失败、MCP isError=true、MCP 业务失败、异步命令句柄和轮询，以及修改参数后的恢复。同一线程的新用户轮次可以重新尝试。测试不调用外部模型。

事件桥接需要客户端通过上述入口启动。普通原生钩子模式继续保留缺少退出码和缺少执行后事件的边界。现有桌面对话、其他工具类别及未来协议变更不在已验证覆盖范围内。

拦截以已完成并收到明确结果的调用为依据。已经发出的并行调用不能追溯取消。服务端结果消费出现延迟、消息过大、状态库不可用或协议不兼容时，桥接提示并保留宿主流程，可能漏记失败。需要在任何这类情况下都停止的安全控制，应由宿主权限系统承担。

输出质量验收、自动选择备用工具与跨任务规划继续由宿主或 Engine.execute 提供。桥接的成功判定只反映工具执行状态。
