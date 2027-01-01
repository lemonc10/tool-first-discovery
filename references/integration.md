执行器可以作为 Python 库嵌入现有 Agent。把本技能 scripts 目录加入宿主模块路径后，可以导入 tool_first。当前包提供本地工具目录和回调适配接口，宿主负责模型决策、现有工具传输和任务级规划。

下面的例子为一个用户任务创建共享 Session。模型在不同轮次请求能力时，复用它，避免重复初始化失败状态。新用户任务创建新的 Session。独立步骤可以继续运行，所有步骤共享本任务的总预算。

~~~python
from tool_first import Policy, Session
from tool_first.capabilities import detect
from tool_first.cli import create_engine
from tool_first.validators import validator_for

engine = create_engine(state_dir="./agent-state")
session = Session(Policy(max_calls=20, max_discoveries=10, deadline_seconds=300))

assessment = detect(
    "这个",
    attachments=["./资料.zip"],
    context="用户需要检查压缩包里的技能实现",
    required=["archive_inspect"],
)

arguments = {"path": "./资料.zip"}
validator, validator_id = validator_for("archive_inspect", arguments)
outcome = engine.execute(
    "archive_inspect", arguments,
    validator=validator,
    validator_id=validator_id,
    session=session,
)
~~~

实际接入通常放在首次任务规划、模型选择工具之后、工具结果返回这几个位置。开始规划时用文本、链接、附件与模型补充的 required 形成需求。发现和实际调用通过 Engine.execute 完成，它内部维护结果钩子、验证及拦截。确保需要受该机制管理的调用都走过执行器，并在同一用户任务中共享 Session。相同请求可复用已发现且未受阻的候选，调用与时间预算仍共享，实际重新发现工具时才消耗发现预算。

使用现有宿主工具时，通过 ToolSpec.handler 包装真实调用。handler 接收字典，返回 ToolResult。发现回调按能力返回真实的工具描述，执行器会在需要替代项时再次查询该回调。

~~~python
from tool_first import Engine, ToolCatalog, ToolError, ToolResult, ToolSpec, Validation

def discover_from_host(capability):
    tools = []
    for definition in host.list_tools_for(capability):
        def invoke(arguments, tool_id=definition.id):
            reply = host.invoke(tool_id, arguments)
            if reply.error:
                raise ToolError(reply.error_tag, reply.message)
            return ToolResult(reply.data)
        tools.append(ToolSpec(
            id=definition.id,
            capabilities=tuple(definition.capabilities),
            description=definition.description,
            version=definition.version,
            priority=getattr(definition, "priority", 100),
            handler=invoke,
            argument_schema=getattr(definition, "argument_schema", {}),
        ))
    return tools

engine = Engine(ToolCatalog(discover_callback=discover_from_host))
~~~

这里的 host 是宿主需要提供的适配对象，接口用于说明接入边界。包内没有对特定宿主私有接口的调用，也没有修改 Codex 内部执行循环。加载技能后可以使用任务判断指引及命令行工具，完整的执行器接入需要上述适配。在 Codex 通过原生钩子限制重复失败调用时，可使用 [Codex 钩子适配器](codex-hooks.md)。

可运行的 [host_integration_demo.py](../scripts/host_integration_demo.py) 提供本地示例宿主。示例的 list_tools_for 返回工具定义字典，invoke 返回业务数据或抛出 ToolError，create_host_engine 将这两个接口接到执行器。示例在临时目录创建并实际读取文件，无需访问网络。

~~~powershell
python -X utf8 -B scripts/host_integration_demo.py
~~~

输出为 JSON，三次请求依次返回 SUCCESS、SUCCESS、BUDGET_EXHAUSTED。第一次请求使主工具受阻，随后调用备用工具。第二次请求复用同一个 Session，保持主工具的受阻状态。第三次请求达到任务级调用上限，没有再次调用宿主。

宿主接入链路如下。

~~~text
宿主接收任务并建立 Session
  -> 模型或任务调度器提出能力请求
  -> Engine.execute
  -> ToolCatalog 的宿主发现回调
  -> ToolSpec.handler 调用宿主现有工具接口
  -> 独立验收器检查结果
  -> Outcome 与事件返回宿主
~~~

强制拦截覆盖经 Engine.execute 的调用，宿主应把需要管理的调用接到这个入口。event_sink 可以接入日志或界面，调用预算、受阻状态和验收检查由执行器处理。宿主保留原有权限校验与工具传输，真实宿主的错误和参数定义需要映射成本包的 ToolError 与简化 schema。

当前 handler 和 Engine.execute 使用同步接口。异步宿主需要提供相应适配，保证协程完成后交回 ToolResult。同一任务复用 Session，新任务创建新 Session。上述示例仅验证本包的宿主接口，没有对某个 Agent 应用完成全局接管。

本地工具可以通过 --catalog 加载 JSON 文件或目录。执行器只枚举定义，在选中工具时加载处理函数。同一目录新增 JSON 定义后，下一轮发现可以看到它。已读定义修改后，使用新的 ToolCatalog 重新读取，工具版本也应更新。

下面的定义与 provider.py 放在同一目录。entrypoint 也支持可导入模块名，例如 package.module:run。

~~~json
{
  "tools": [
    {
      "id": "local.special-reader",
      "capabilities": ["special_read"],
      "version": "1",
      "priority": 10,
      "description": "Read the format required by this task",
      "entrypoint": "./provider.py:run",
      "argument_schema": {
        "required": {"path": "string"},
        "optional": {"limit": "integer"}
      }
    }
  ]
}
~~~

~~~python
from tool_first import ToolResult

def run(arguments):
    with open(arguments["path"], encoding="utf-8") as stream:
        return ToolResult({"text": stream.read()})
~~~

新增能力通过 Python API 提供独立验收函数，并为其分配随规则更新的 validator_id。命令行内置验收仅覆盖已提供的能力。验收器返回 Validation，包含是否满足需求、原因，以及可选的进展标识。验收器异常会返回 VERIFICATION_FAILED，避免把验证故障当作工具成功。

工具版本和验收器版本参与复用记录匹配。context_key 可进一步区分同一站点、文件类型下的不同环境。复用保存的是提供者选择，每次执行仍会调用工具并重新验收。

argument_schema 在工具登记时检查声明格式，在调用前检查参数。required 与 optional 都应是字段名到类型名的映射，支持 string、integer、number、boolean、array、object。可选字段可以省略，显式 null 会返回 NEEDS_INPUT。参数校验先于验收器缺失判断，校验失败时 attempts 为 0，既不加载处理函数，也不消耗调用预算。只有参数通过的工具才参与选择。未声明 schema 的工具需要通过 ToolError 的 invalid_argument 标签报告输入错误。内部未预期异常仍归为 tool_error。

ToolCatalog.register 对错误 schema 抛出 ValueError。通过工具清单或发现回调调用时，执行器将发现过程中的配置错误转换为 DISCOVERY_FAILED。发现回调返回的 schema 参与工具定义一致性检查，改变同一工具的 schema 会被报告。需要更新契约时，创建新的 ToolCatalog，并更新工具版本。ToolSpec.definition 返回的 schema 副本可以供宿主展示。

Session 用于串行调用。并发分支的共享预算与互斥由宿主负责。时间预算在调用前、调用后和验收后检查，自定义进程内函数需要自己提供超时，执行器无法强行中断卡死的 Python 函数。网页与浏览器内置工具分别设置网络和子进程超时。

Codex stdio app-server 客户端也可以使用 [事件桥接](codex-app-server.md)，通过公开完成事件补齐原生命令退出码和 MCP 错误返回。该入口与已登记的执行前钩子共享状态，保留宿主权限控制。桥接按 `--codex`、环境变量 `TOOL_FIRST_CODEX`、PATH 的顺序解析 Codex 可执行文件。

任意 MCP 客户端可以使用 [MCP stdio 代理](mcp-proxy.md) 包装现有 MCP 服务器，在不修改客户端或上游服务的情况下拦截重复失败的相同工具调用，状态保存到 SQLite；代理不替代宿主权限与输出验收。

Claude Code 与 Gemini CLI 可通过 [通用命令 Hook 适配器](hook-adapters.md) 接入同一失败状态机（`--provider claude-code` / `--provider gemini-cli`，`--provider codex` 委托给原 Codex 存储）；`install_hook_adapter.py` 负责预览、合并、备份与卸载，不自动批准或修改宿主权限。

将来可以增加模型驱动的参数修正、任务重规划、工具组合及工具代码生成。当前实现接受宿主提供的新参数和新工具，负责真实执行、进度状态及验收。自动创建新工具、互联网技能市场接入和全任务规划尚未实现。


## 其他 Agent 的接入

能够在执行前后调用本地命令的宿主，可使用 [通用 JSON 事件](generic-hooks.md)。宿主提供稳定的 host-id、session_id、turn_id 和 call_id，按返回的 allow/deny 控制实际执行，再发送明确的 outcome。这个入口与 Python Engine、MCP 和原生 Hook 可以分别选用，具体范围见 [跨 Agent 使用](portability.md)。

可运行 python scripts/generic_host_demo.py 查看完整本地示例。示例通过独立 Hook 进程记录失败，真实执行文件读取，第三次被拒绝时跳过读取。过程仅使用临时目录，不调用外部模型。
