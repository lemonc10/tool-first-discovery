本包版本为 0.8.0，运行环境为 Python 3.10 或更新版本，Python 侧仅使用标准库。浏览器读取另外使用机器上已经安装的 Chrome、Chromium 或 Edge。本次验证使用 Windows 与 Python 3.13。

在技能目录执行以下命令，可以生成真实的示例 ZIP、Markdown、CSV 和执行报告。输出位置由参数指定。

~~~powershell
python scripts/agent_loop.py demo --output ./tool-first-demo
~~~

能力扫描接收文本、上下文、链接、附件及显式能力要求。available 文件可传能力 ID 列表，或包含 capabilities 列表的工具描述。READY 表示输入声明覆盖已识别需求，实际调用时仍需检查工具与结果。词表用于辅助判断，未识别出需求时返回 NEEDS_ASSESSMENT。

~~~powershell
python scripts/detect_capabilities.py --task "这个" --attachment "资料.zip" --json
python scripts/detect_capabilities.py --task "读这个链接" --url "https://example.com" --json
~~~

执行器通过 JSON 文件接收参数。例如，把下面内容保存为 request.json，可使用演示产生的 ZIP。

~~~json
{
  "path": "./tool-first-demo/sample.zip"
}
~~~

~~~powershell
python scripts/agent_loop.py run --capability archive_inspect --args ./request.json --state-dir ./local-state
~~~

网页参数使用 url，可增加 required_text 和 min_chars 设置内容验收条件。通用默认检查确认正文存在并达到长度要求，任务需要的完整性、事实准确性和特定字段应由宿主增加验收。浏览器运行于独立临时配置目录，使用显式进程超时。HTTP 401 或 403 返回 NEEDS_AUTHORIZATION。

网页读取会检查起始地址，静态 HTTP 还会逐跳检查重定向目标。URL 只接受 0x21 到 0x7E 的 ASCII 字符，拒绝反斜杠、空格及控制字符，显式端口限制在 1 到 65535。HTTP 301、302、303、307、308 在 urllib 规范化前检查原始 Location，兼容的 URI 响应头也接受相同检查，解析后的完整地址再接受语法与地址检查。重定向语法错误按 permission 返回 NEEDS_AUTHORIZATION。默认拒绝回环、私网、链路本地、保留及多播地址。按用户任务授权访问本机或内网页面时，可显式传入 allow_private 为 true，该选项仅放宽地址范围，URL 与重定向语法检查始终保留。浏览器后续跳转和子资源不受该检查约束，DNS 预检查也未将解析结果绑定到实际连接。严格的网络访问范围需要宿主通过浏览器网络控制或受控代理落实。

包含中文的原始链接仍会被拒绝，调用方应预先编码。路径和查询值使用 UTF-8 百分号编码，国际化域名使用 IDNA 的 ASCII 形式。以下示例仅展示编码，不发起请求。

~~~text
https://example.invalid/资料?q=工具
https://example.invalid/%E8%B5%84%E6%96%99?q=%E5%B7%A5%E5%85%B7

https://例子.invalid/
https://xn--fsqu00a.invalid/
~~~

分别处理域名、路径和查询值，保留 URL 的分隔符。已经编码的百分号序列应保持原样。

工具可以在定义中声明 argument_schema，使用 required 与 optional 字段到类型的映射，支持 string、integer、number、boolean、array、object。这是本包的简化格式，其他格式需要由宿主转换。可选字段可以省略，显式 null 不符合这些类型。number 拒绝 NaN 与 Infinity，integer 不接受布尔值。schema 声明格式在工具登记时检查，本地清单格式错误会返回 DISCOVERY_FAILED。

参数类型校验在缺少验收器判断之前进行。缺少必填字段或类型不符时返回 NEEDS_INPUT，处理函数不会执行，attempts 为 0，也不消耗工具调用预算。有多个候选工具时，选择参数符合 schema 的候选。未声明 schema 的自定义工具需要自行检查参数，并用 ToolError 的 invalid_argument 标签报告输入错误。处理函数内部未预期异常记为 tool_error，在预算内重试。

ZIP 参数使用 path，可增加 extract_to。会校验目录及 CRC，提取后比对文件内容。提取限制为最多 1000 项、声明解压总量最多 64 MiB，避免无界读取。路径越界、符号链接、重复提取路径会被拒绝。已有目标文件保持原内容。文本读取支持 UTF-8，其他编码通过 encoding 指定。

Markdown 参数使用 output、body，可增加 title。CSV 参数使用 output、rows，可增加 fieldnames。rows 必须是非空的字典列表，键和列名必须是字符串。fieldnames 中的列名应唯一，所有行的键都应在所选列中，缺失单元格按空值输出。未提供列名时从首行推断，也可显式列出各行需要的全部列。输出扩展名分别为 .md 和 .csv。已有文件与所需内容相同可直接验证，内容不同时返回 NEEDS_INPUT。

Word、PDF 和 Excel 工作簿需要增加对应工具及验收器。local_files 对 .docx 等未知后缀返回 NEEDS_VERIFICATION，可通过 Python API 提供验收函数和版本号。doc_generation 没有适用生成工具时返回 NEEDS_CAPABILITY。未知格式不会自动套用文本验收器。

执行结果包含 status、tool_id、data、attempts 和 events。调用成功并通过验收时才返回 SUCCESS，命令行退出码为 0。其他执行状态的退出码为 2。扫描与历史检查属于信息查询，成功输出后的退出码为 0。

| 状态 | 处理方式 |
| --- | --- |
| SUCCESS | 使用已验证的结果继续任务 |
| NEEDS_CAPABILITY | 当前目录没有适用工具，补充对应工具或继续独立步骤 |
| BLOCKED | 已发现的适用工具均受阻，保留具体失败信息 |
| NEEDS_INPUT | 修正参数或补充输入 |
| NEEDS_AUTHORIZATION | 保留受影响操作的授权边界 |
| NEEDS_VERIFICATION | 提供验收函数和带版本的验收器 ID |
| VERIFICATION_FAILED | 验收器自身出错，需要修复验收过程 |
| DISCOVERY_FAILED | 工具目录或发现接口出错 |
| BUDGET_EXHAUSTED | 预算已耗尽，保留结果并由宿主判断任务后续安排 |

默认预算由 Policy 定义，包括最多 8 次调用、4 次发现、单工具最多 4 次尝试、2 次无新增进展后切换，以及 60 秒总时间。CLI 可以通过 --max-calls 和 --deadline 修改调用及时间预算，Python API 可以配置全部字段。

进度状态按请求和具体工具分别维护。输入、能力或验收器变化后可以重新评估，同一 Session 的总预算仍然共享。相同请求再次执行时复用已发现且未受阻的候选，事件中记录 candidates_reused，不额外消耗发现预算。工具调用、输出验收和时间预算仍然执行。需要发现替代项时重新查询工具目录并消耗发现预算。临时错误按预算重试，有新的进展可以继续有限探索，旧失败工具保留当前请求的拦截状态。验证成功后该工具的连续尝试计数清零。已受阻请求在发现预算耗尽后再次查询仍返回 BLOCKED，调用和时间预算也继续生效。

复用记录默认保存在用户目录的 .tool-first-discovery/memory.sqlite3，也可以使用 --state-dir 指定。记录只保存输入特征摘要、工具与验收器版本以及验证时间。过期或版本不符的记录不再优先使用。记忆存储发生故障时，当前执行仍可继续。

历史检查和运行时使用相同的 ProgressMonitor。历史条目包含 capability 或 tool_id、ok，以及可选的 error_tag 和 progress_token。同一工具的计数不受其他工具成功影响，后续成功清除当前错误标签。

~~~powershell
python scripts/check_stuck.py --capability page.http --attempts 2 --error-tag transient --json
python scripts/check_stuck.py --history ./history.json --json
~~~
