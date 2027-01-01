# Changelog

## 0.8.0

基于 0.7.1 修复数据库故障恢复，并增加真实模型驱动的宿主验证。

### 状态恢复

- MCP 代理为完成事件分配唯一编号。恢复时合并未提交事件，在事务中重放近期完成顺序，避免按时间选择整条快照造成其他进程的失败丢失或成功重置丢失。
- 后续 check 也会刷新当前请求的待提交事件。内存中已经受阻的请求在数据库恢复后可以写回，刷新失败继续采用本进程状态。
- 重复提交使用事件编号去重。近期事件按保留期整理为检查点，保留活跃失败序列，正常顺序写入只应用新增事件。
- 旧版聚合记录自动导入为检查点。共享同一状态目录的代理应一起升级，旧版写入器不理解新增事件表。

### 重试与兼容性

- 建表、锁等待和写入共用单调时钟重试预算，默认每次状态操作 0.5 秒，可通过 --store-timeout-seconds 调整。状态不可用时保持已有放行与进程内回退行为。
- 恢复 doctor 的 --json 兼容别名，默认 JSON 输出保持不变。
- 卸载没有本技能 handler 的既有配置时保留原始字节，回执哈希以真实文件字节计算。卸载不存在的配置继续不创建空文件。

### 独立测试发现的协议与退出问题

- 上游先退出而客户端输入仍打开时，原输入线程阻塞在标准输入缓冲读取中，Windows 解释器终止时可能崩溃。管道读取现可响应停止事件，完整输入行、分段输入及重定向文件继续保留原始字节。代理等待输入线程结束，并保留上游退出码。
- 特殊 Unicode 转义参数可能令键摘要抛出异常，原逻辑会静默结束上游。观测异常现仅输出一次不含载荷的类型提示，并按原始字节继续转发请求或结果。

### 验证范围

- 新增状态合并、完成顺序、重复提交、检查时写回、保留期整理、旧库迁移、隐私和真实 SQLite 锁等待等回归。
- 使用本机 Codex CLI 和 app-server 连接现有配置的模型服务，验证经过 MCP 代理的真实模型调用。工具使用本地可观测测试服务，模型响应没有使用固定回放。
- 真实宿主测试的逐轮结果、发现的问题和版本信息随独立交付报告提供。Claude Code、Gemini CLI 和当前桌面对话的生效情况不由这些测试推定。

## 0.7.1

基于 0.7.0 修复独立复查发现的问题。原始 0.7.0 发行包与安装副本保持不变。

### 修复

- MCP 状态库的建表从每次连接的事务外 DDL 改为首次使用时在 BEGIN IMMEDIATE 事务内创建，并对锁冲突重试。多个代理进程在全新状态目录上并发首次写入时不再触发 `OperationalError('attempt to write a readonly database')` 并把记录静默降级到各自进程内存；冷启动并发新增真实子进程回归测试。
- 数据库写入失败后回退的内存记录参与后续读取：同一进程随后的 `check()`/`record()` 采用较新的内存记录（含未能落盘的写入），数据库恢复后写回持久化。此前警告提示"使用内存状态"，但数据库可读时读取路径会忽略它。
- `doctor` 移除解析后从未使用的 `--json` 参数；输出保持 JSON，文档与测试同步改为无参数调用。
- 对不存在的配置文件执行 `--uninstall` 不再创建 `{"hooks": {}}` 空文件；已存在文件的卸载行为不变，回执仍记录卸载状态（`config_sha256` 记为 null）。

### 测试

- 保留 0.7.0 的 282 项用例（其中 doctor 的两项 CLI 用例改为无 `--json` 调用），新增 6 项回归：冷启动并发落盘（6 进程 × 2 轮）、内存回退后计数与拦截判定、内存记录优先于旧行、卸载不建空文件、卸载保留既有配置、doctor 裸调用无字节码，共 288 项。

## 0.7.0

在独立目录升级 0.6.0，原始 ZIP 与现有安装保持不变。

### 修复

- 独立分类外层和 structuredContent 的状态字段，任一明确失败优先，同名成功字段不再覆盖内层失败。
- MCP SQLite 的读取、计算与写回置于同一个 BEGIN IMMEDIATE 事务，跨进程并发保留全部失败计数。过期读取不删除其他进程可能更新的行，内存记录按保留期清理。
- Claude Code 默认生成 command 与 args 分离的 exec 配置，旧宿主可选 shell 模式。Windows Bash 路径正确引用，Gemini 使用编码 PowerShell 命令并保持 UTF-8 输入输出。
- 安装回执按配置路径和工作区分别保存，保留其他 Python Hook。支持旧回执迁移，回执写入失败时恢复原配置。
- Gemini 同时间戳的多次调用分别登记，完成事件匹配待完成调用并保留原轮次，未配对结果忽略。缺少原生调用 id 时的重发及并发限制明确记录。

### 通用接入

- 新增 generic provider，接受 pre/post JSON 事件和宿主明确给出的 outcome，以 host-id、会话、轮次和调用 id 隔离状态。
- 新增只读 doctor，报告组件可用性、Python 与 PATH，保留宿主激活和端到端验收的未知状态。
- 新增 generic_host_demo.py，宿主根据判决实际跳过第三次失败文件读取，并验证修正输入和新轮次恢复。
- 精简 SKILL.md，补充跨 Agent 接入矩阵、通用事件契约与设计研究，保留标准目录和按需引用。

### 验证范围

保留 0.6.0 的 238 项用例，增加状态冲突、真实进程并发、shell、安装迁移、通用事件和诊断的行为测试。真实 Claude Code 和 Gemini CLI 的完整会话验收仍待目标环境执行。Python 实测版本与最终用例数记录在交付验证文件。

## 0.6.0

基于 0.5.0 增加 Claude Code 与 Gemini CLI 的通用命令 Hook 适配器与安装辅助脚本。原始 0.5.0 及更早发行包与安装副本保持不变。

### 新增

- `scripts/hook_adapter.py` / `tool_first.hook_adapter`：同一入口支持 `--provider claude-code | gemini-cli | codex`。Claude Code 归一化 `PreToolUse`/`PostToolUse`/`PostToolUseFailure`（`prompt_id` 作为轮次归属，`tool_use_id` 配对，`hookSpecificOutput` 编码）；Gemini CLI 归一化 `BeforeTool`/`AfterTool`/`BeforeAgent`（无调用 id 时按时间戳+工具+参数去重，顶层 `decision/reason` 阻断，`BeforeAgent` 轮次标记）；Codex 委托给现有 `CodexHookStore`。
- 共享 SQLite `universal-hooks.sqlite3`：`requests`/`calls`/`turns` 三表，沿用 `ProgressMonitor` 阈值与清零语义，按工作区限制作用域，保留 7 天；支持 `--status` 与 `--reset`。
- `scripts/install_hook_adapter.py`：合并/备份/卸载 Claude Code（`.claude/settings.json`）与 Gemini CLI（`.gemini/settings.json`）的项目或用户配置；`--dry-run` 只预览，不自动批准或修改宿主权限。
- `references/hook-adapters.md` 描述支持矩阵、编码差异、安装步骤与限制；`SKILL.md`、`integration.md`、`validation.md` 同步链接。

### 测试

- 保留 0.5.0 的 212 项测试，新增 18 项 Hook 适配器测试与 8 项安装辅助测试，共 238 项。适配器用固定样例 payload 与子进程验证，尚未在真实 Claude Code / Gemini CLI 中做端到端验收。

## 0.5.0

基于 0.4.0 增加通用 MCP 适配器，并修复 0.4.0 审查发现的问题。原始 0.4.0 发行压缩包与安装副本保持不变。

### 新增

- MCP stdio 代理适配器：`scripts/mcp_guard_proxy.py` 与 `tool_first.mcp_proxy`，任意 MCP 客户端可用。按 `server_id + 工具名 + 规范化 arguments` 记录连续失败，达到阈值后在代理本地返回 MCP 工具错误结果（`isError: true`），上游不收到该调用。成功清零、参数变化重评、取消不计入、并发按 id 关联，非 JSON 行与其余协议消息原样透传。
- 代理状态使用 SQLite 持久化（`--state-dir`，默认 `~/.tool-first-discovery/mcp-guard`），可跨代理进程共享；支持 `--memory-only`；状态库损坏或不可用时回退内存并在 stderr 警告一次。参数 `--failure-limit`、`--retention-seconds`、`--server-id`。

### 修复

- `classify_response` 对只有 `structuredContent` 而没有 `content` 列表的 MCP 结果按显式 `isError/exit_code/ok` 字段分类，不再因为缺少 `content` 忽略失败；多个信号冲突时失败优先（如 `exit_code: 0` 与 `ok: false` 判失败）。桥接 `completion_kind` 与钩子同步受益。
- `codex_hook.py` 新增 `--reset`，可清空状态库中的 calls/requests 计数；`CodexHookStore.reset()` 返回清理行数。交付前可用它移除验证残留数据。
- `codex_app_server.py` 解析 Codex 路径时按 `--codex`、环境变量 `TOOL_FIRST_CODEX`、PATH 顺序查找，缺失时提示两种配置方式。

### 文档

- 新增 `references/mcp-proxy.md`；`SKILL.md`、`usage.md`、`integration.md`、`validation.md` 同步描述 MCP 代理、状态回退与编码解析。

### 测试

- 保留 0.4.0 的 191 项测试，新增 15 项 MCP 代理测试与 6 项回归测试，共 212 项。

## 0.4.0

### app-server 事件桥接

- 新增 stdio 桥接入口，将公开 item/completed 事件与原生钩子关联，补齐命令退出码、MCP isError=true 和异步命令结束状态。
- 两路结果并发或交错到达时仅计一次，unknown 可以由明确结果补齐，未配对、已拒绝、过期和范围外的事件不建立失败状态。
- 按原始字节透传协议与审批消息，不自动批准、不修改宿主沙箱或用户 config.toml，不开放额外网络端口。
- 新增钩子登记与信任的就绪检查，核对范围和策略。安装器支持自定义失败阈值与调用上限，配置写入失败时清理临时文件并保留原文件。
- 增强能力适用于通过桥接入口启动的新会话，现有官方桌面对话不自动切换。其他工具类别仍需要逐项验证。

### 验证

- 新增 36 项桥接和安装回归测试，保留原有 155 项测试。
- 使用真实 app-server 与本地固定响应验证原生命令、MCP 错误返回、MCP 业务失败、异步句柄与轮询、跨用户轮次恢复和参数修正，不调用外部模型。

## 0.3.0

### Codex 运行时接入

- 新增原生 PreToolUse 与 PostToolUse 命令钩子适配器，通过 SQLite 在独立进程间共享连续失败状态，并沿用 ProgressMonitor。
- 相同执行轮次、工具与输入连续明确失败两次后，在后续执行前拒绝重复调用。修改输入、切换工具和新的用户轮次可重新评估。
- 保留未知返回状态，支持结果对象和 MCP structuredContent 中的明确退出码与布尔错误标志。字符串正文不解析为状态。新增重复事件去重、并发更新、结果分类统计、状态保留期限与无正文持久化。
- 新增带备份、合并与卸载能力的注册脚本，默认仅在指定工作区与子目录工作，保留 Codex 自身的审查、沙箱和权限控制。
- 默认不设置总调用次数上限，可通过适配器参数单独配置。
- 适配器负责已支持事件上的重复失败拦截，输出质量验收和自动备用工具执行仍通过 Engine.execute 或宿主规划完成。
- 当前本地宿主的命令执行后事件缺少退出码，MCP isError=true 不产生执行后事件。两类情况无法累计失败。已在新 app-server 会话用结构化状态工具验证第三次拦截与修正参数后恢复，现有桌面对话热加载尚未验证。

### 测试

- 新增 27 项原生钩子与注册脚本测试，覆盖跨进程、事务、去重、失败恢复、正文与状态隔离、缺失轮次、隐私、范围、异常与无损卸载。保留原有 128 项测试。

## 0.2.4

基于 0.2.3 补齐重定向检查，并增加可运行的宿主接入示例。保留原始发行包与升级前安装备份。

### 修复

- allow_private 为 true 时仍安装重定向处理器，该选项仅放宽地址范围，保留 URL 语法检查。
- 在 urllib 规范化前检查原始 Location 与兼容的 URI 响应头，拒绝反斜杠、空格、控制字符和非 ASCII，复检解析后的 HTTP 或 HTTPS 地址及端口。
- 301、302、303、307、308 统一使用新的前置检查，畸形 IPv6 重定向返回结构化 permission 错误。
- 继续由标准库处理相对地址、重定向次数与循环限制，合法百分号编码路径保持可用。
- 补充中文路径、查询参数与国际化域名的编码示例，保留 0.2.3 的 ASCII 输入范围。

### 宿主接入

- 新增 host_integration_demo.py，通过本地宿主回调实际读取临时文件，展示工具发现、失败切换、独立验收、跨轮次状态和共享调用预算。
- 接入文档明确 Engine.execute、Session、event_sink 与宿主工具传输的职责，说明同步接口与宿主接线边界。
- 当前接口支持宿主集成，具体应用的调用入口仍由适配代码接线。

### 测试

- 原有 106 项测试保留，新增 16 项重定向回归测试和 6 项宿主集成测试，共 128 项。
- 重定向测试同时覆盖真实本地 HTTP 服务与 urllib 完整处理入口，检查两种地址模式、五种状态码、多跳、合法编码路径、方法别名和命令行 JSON。

## 0.2.3

基于 0.2.2 修复 URL 主机解析不一致导致的 SSRF 绕过。原始 0.2.2 压缩包与升级前安装均未改动。

### 修复

- 静态 HTTP 与浏览器入口共用 `_parse_http_url`：URL 只接受可打印 ASCII（0x21 到 0x7E），拒绝反斜杠、空格、控制字符和非 ASCII 字符；端口为 0 返回 `invalid_argument`，接受范围为 1 到 65535。
- 拒绝反斜杠形式的 userinfo（如 `http://127.0.0.1:port\@example.com/`）：`urlsplit` 把主机解析为公网域名，而 urllib、环境代理或 Chromium 会将反斜杠归一化为路径分隔符并连接到 127.0.0.1。静态 HTTP 直接请求与浏览器回退路径均已封堵。
- HTTP 重定向目标通过同一解析函数校验，含反斜杠、非 ASCII、控制字符或端口 0 的目标按 `permission` 拒绝。
- 版本号：包、内置工具与 SKILL.md 元数据升至 0.2.3；旧复用记录按版本规则失效。

### 测试

- 原 99 项测试继续通过，新增 7 项 URL 解析边界测试，共 106 项。

## 0.2.2

基于 0.2.1 修复审查中复现的问题。原始发行压缩包和升级前安装均单独保留。

### 修复

- 缺少文件路径或路径类型错误会返回 NEEDS_INPUT，参数校验先于缺少验收器判断。
- 可选字段可以省略，已声明字段的显式 null 返回输入错误。schema 校验失败不加载工具，不计入 attempts 或工具调用预算。
- 完成 CSV 行类型、键类型、列名与列集合检查，明确的输入错误返回 NEEDS_INPUT，避免无效重试及错误拦截。
- 工具登记时检查 schema 的映射结构、类型名和重复字段，发现过程中遇到配置错误返回 DISCOVERY_FAILED。
- schema 参与发现回调的定义一致性检查，包括同一对象被原地修改的情况。工具定义导出提供独立 schema 副本。
- 畸形 URL 和错误端口返回结构化输入错误，profile 生成能够容忍解析失败。非映射参数、混合键及循环输入也有明确输入状态。
- number 与时间预算拒绝 NaN、Infinity，计数预算要求正整数。文本大小限制为零时返回输入错误。
- 同一 Session 对相同请求复用已发现且未受阻的候选，避免连续成功调用耗尽发现预算。调用与时间预算继续生效。
- 文档明确简化 schema 的格式、null 语义、状态优先级与浏览器网络检查范围。

### 兼容性

- schema 检查失败时 attempts 从 1 改为 0，用于反映工具没有进入加载或执行阶段。
- 修改工具契约需要新的 ToolCatalog 与工具版本，旧版本记忆按版本规则自然失效。
- 保留 Python 3.10+ 与标准库实现。宿主强制拦截集成和浏览器网络隔离仍由宿主提供。

### 测试

- 原有 62 项测试继续通过，新增 37 项边界测试，共 99 项。Windows、Python 3.13.3 实测全部通过，没有跳过。新增用例覆盖参数、CSV、schema、URL 与预算行为。

## 0.2.1

相对 0.2.0 的修改，原包文件未改动。

### 修复

- 状态机：验证成功后清零该请求的失败尝试计数，避免此前成功积累导致后续单次失败立即拦截。
- 状态机：同一 Session 中已受阻的请求在发现预算耗尽后继续返回 BLOCKED，不再变为 BUDGET_EXHAUSTED。
- 参数校验：`ToolSpec` 支持 `argument_schema`（required / optional 字段与类型）；内置工具在调用处理函数前校验，缺字段或类型不符返回 NEEDS_INPUT。`url`、`path`、`output` 等字段为非字符串时不再让 `Engine.profile` 抛出 AttributeError / TypeError。
- 错误分类：处理函数内部未预期的 ValueError / TypeError / KeyError 记为 `tool_error`；只有 schema 校验失败或 `ToolError("invalid_argument")` 才返回 NEEDS_INPUT。
- 验收器：`validator_for` 不再把未知格式回退为文本验收器，未匹配时返回空验收器，由调用方得到 NEEDS_VERIFICATION。
- 网页读取安全：`page.http` 与 `page.browser` 默认拒绝解析到回环、私网、链路本地、保留及多播地址的目标；HTTP 重定向逐跳复检。显式传入 `allow_private: true` 才放行本机或内网目标。浏览器模式只校验起始地址，页面内跳转与子资源不再复检，DNS 重绑定仍属剩余风险。
- 版本号：包与内置工具版本升至 0.2.1，旧复用记录按版本规则自然失效。

### 测试

- 62 项 unittest（原 51 项 + 11 项回归测试），在 Windows、Python 3.13 下全部通过。
