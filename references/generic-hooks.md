# 通用 Agent 事件接入

当宿主能够在工具执行前后调用一个本地进程时，可以使用通用 JSON 入口。它与 Claude Code、Gemini CLI 共用失败状态机，宿主无需模拟其他产品的事件字段。

在技能实际目录执行以下命令，每次进程从标准输入读取一个 JSON 对象，再向标准输出写一个 JSON 对象。状态通过 SQLite 跨进程保留。

~~~text
python scripts/hook_adapter.py --provider generic --host-id my-agent --workspace-root /absolute/workspace --state-dir /absolute/state
~~~

Windows 可使用带引号的绝对路径。宿主启动子进程时优先传入命令参数列表。示例路径应替换为宿主已有配置中的实际位置。

## 输入

~~~json
{
  "event": "pre",
  "session_id": "conversation-17",
  "turn_id": "user-turn-3",
  "call_id": "tool-call-8",
  "tool_name": "read_document",
  "tool_input": {"path": "notes.txt"},
  "cwd": "/absolute/workspace"
}
~~~

所有示例字段均为必需字段。tool_input 为 JSON 对象，cwd 为绝对路径。agent_id 为可选字符串，用于隔离子 Agent 的请求。

工具完成后发送相同身份字段，并把 event 设为 post，附带 outcome。outcome 接受 success、failure、unknown、cancelled。宿主根据可信的执行状态给出分类，正文不参与推断。cancelled 按 unknown 处理，不累计失败，也不清除已有失败。

同一次工具调用的前后事件使用相同 call_id。每次实际执行分配新的 call_id，同一事件的重发继续使用原标识。用户新轮次使用新的 turn_id，同一任务的模型内部重试继续沿用当前轮次。

## 输出及宿主执行顺序

正常放行返回如下对象。

~~~json
{"decision": "allow"}
~~~

连续失败达到阈值后，后续相同请求返回以下形式。

~~~json
{"decision": "deny", "reason": "Tool-first 已拦截重复失败，请修正参数或调整方法。"}
~~~

宿主先提交 pre，再检查 decision。收到 deny 后跳过工具执行，将 reason 告知规划器。收到 allow 后继续执行原有审批、沙箱与工具流程，实际完成后发送 post。post 可能带 context，宿主可把它作为下一步规划提示。

输入不完整或保护组件异常时返回 allow，并附带 guard_status=unavailable 和 systemMessage，保留宿主原有流程。该状态需要记入诊断，调用方应如实报告保护不可用。作用域外的事件直接放行，不建立状态。

默认阈值为两次明确失败，默认不设置调用总数上限。可通过 --failure-limit 与 --max-calls 配置。参数变化、新轮次或不同工具分别重评，未知结果保留原有失败记录。

## 隔离与维护

--host-id 标识宿主实例或部署，使用稳定且独立的标识。多个宿主可以使用同一个 --state-dir，程序会按 host-id 的摘要建立独立子目录。session、turn、agent、工具、工作目录和输入继续参与请求摘要。

附加 --status 可查看当前宿主计数，--reset 清空当前宿主状态。二者仍需提供 --provider、--host-id、--workspace-root 与 --state-dir。宿主之间的 reset 相互隔离。

数据库保存摘要、计数、分类和时间戳，工具输入、输出与 host-id 原文均不写入。直接使用 UniversalHookStore API 时，应为各 provider 分配独立状态目录。

## 验证边界

本入口已用独立 Python 子进程验证失败计数、第三次拒绝、参数修正、新轮次、宿主隔离、重复事件、取消、成功清零、隐私与重置。自建宿主仍需验收 deny 确实阻止工具执行。需要自动发现和执行替代工具时，使用 integration.md 中的 Engine 接口或宿主规划器。


## 本地宿主示例

在技能目录运行 python scripts/generic_host_demo.py。示例会真实读取临时文件，并输出每次调用是否执行。预期前两次缺文件失败，第三次相同读取被宿主跳过，修正路径后读取成功，新的用户轮次允许重新评估。临时状态自动清理，不调用外部模型。
