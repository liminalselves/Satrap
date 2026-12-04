# 插件系统 (Plugin)

插件是 edictum 的**可分发能力组合包**: 一个目录即一个插件, 由 `meta.yaml` 声明身份, 可同时携带工具 / 技能 / MCP 接入 / 处理脚本 / 命令。安装后其能力全部注册进会话, 并支持**双层启停** (插件级开关 × 能力独立状态, 能力生效 = 两者皆开)。

> 本文专注插件系统本身 (结构 / 安装 / 启停 / 错误处理 / 扫描机制)。会话框架整体见 [简易 Agent 框架](simple-session.md); 官方示例插件见 [satrap_coding 插件](../plugins/satrap-coding-plugin.md)。

## 目录结构

```text
插件名/
├── meta.yaml     # name(必填) / version / author / repo / description
│                 # 及可选能力组成描述: tools/skills/handlers/commands/mcp (名字 -> 描述)
├── tools.py      # 可选: Tool 子类 (同步版) / AsyncTool 子类 (异步版), 或 get_tools(session, config?, resources?) 工厂
├── skills.py     # 可选: 导出 skills: list[Skill]; 或 skills/ 子目录 (skill.md 文件夹式)
├── mcp.py        # 可选: 导出 clients: dict[str, MCPClient] 或 build_clients() (仅异步版)
├── commands.py   # 可选: 导出 commands / async_commands 字典, 或 build_commands(session) 工厂, 或 cmd_* 约定
├── handlers.py   # 可选: 导出 handlers: list[SessionHandler]; 或 build_handlers(session) 工厂, 或 4 个约定函数
├── state.py      # 可选: 导出 cleanup(session) 卸载清理回调 (兼容旧命名 reset_plugin_state)
└── ...           # 插件私有模块 (安装时插件目录加入 sys.path, 可互相 import)
```

## meta.yaml

### 兼容版本与适用会话

插件可以声明框架版本范围和适用会话入口, 在导入插件代码及初始化插件资源之前检查:

```yaml
compatibility:
  satrap: ">=0.2,<0.3"
applicability:
  session_types: [platform]
  platforms: "*"
```

`session_types` 支持 `chat` (Web Chat), `platform` (外部平台会话), `embedded` (直接 Python 调用). `platforms` 可为 `"*"` 或适配器类型列表, 如 `[onebot, misskey]`, 不使用平台实例 ID

`session_commands` 声明为仅平台会话可用, Chat 会展示不可用原因并拒绝启用. 通用内置插件声明支持三种会话入口. 版本范围遵循 PEP 440; 示例范围应按插件实际使用的 API 调整

宿主通过 `PluginEnvironment(session_type="platform", platform_type="onebot")` 明确传递环境, Python 直接创建会话默认为 `embedded`. `SimpleSession` 和 `AsyncSimpleSession` 均接受 `plugin_environment=`. 平台管理器和 Chat 自动提供该信息, 不能通过插件配置覆盖

未声明字段的旧插件保留原行为并返回未完整声明的提示; 显式错误的声明不能降级为无限制. 目录, 安装, 启用和运行协调预检共用同一兼容性判定. 不兼容的新规格会在卸载原实例之前被阻止; 已保存的插件配置不会因为当前入口不适用而被删除

### 身份字段

```yaml
name: my-plugin        # 必填, 插件唯一标识
version: 0.1.0
author: ...
repo: ...
description: "..."
```

### 能力声明 (可选)

`meta.yaml` 除身份字段外, 还可用六类键声明插件的**能力组成描述** (名字 -> 描述), 供前端 / 文档展示; `commands` 同时提供 `/help` 的命令说明:

```yaml
name: my-plugin
version: 0.1.0
description: "..."
# 以下为可选: 能力组成描述 (名字 -> 描述)
tools:
  read_file: 读取工作区内文件
  shell: 执行本机 shell 命令
skills:
  plan: 计划模式
handlers:
  my-plugin.inject: 注入上下文
commands:
  plan: 进入/退出计划模式
services: {}
mcp: {}
```

> 声明仅作**描述补充**: 能力的实际注册由自动扫描 (`collect_*`) 决定 (真相源), meta.yaml 声明不改变安装行为。声明了但扫描不到的能力仅在安装时给出 `warning` 日志; 扫描到但未声明的能力照常安装 (描述留空)。声明经 `plugin.capability_descriptions` 读取, 并在 `plugin.list_capabilities()` 的每项以 `description` 字段返回。

插件命令注册时, 优先将 `commands.<命令名>` 的非空说明作为 `intro`, 同步和异步入口共用该声明。旧插件未提供说明或声明为空时, 兼容回退到对应命令函数 docstring 的首行; 两者均缺失时 `/help` 显示“暂无说明”。因此新插件的用户文案应写在 `meta.yaml`, 代码注释只需说明实现。描述在安装时读取, 更新后需重新安装插件或重启会话。

普通命令仍可通过 `session.add_command(name, handler, intro="用户说明")` 或命令处理器的 `register_command(..., intro=...)` 显式指定, 不改变原有接口。

### 配置项声明 `config_schema` (可选)

插件可在 meta.yaml 用 `config_schema` 声明配置项 (键 -> `{type, default, description, options?}`), 供前端渲染配置表单, 解析后存于 `plugin.config_schema`:

```yaml
config_schema:
  db_scope:
    type: select            # string / path / number / bool / select
    default: session
    options: [global, session, session_global]
    description: "检索范围"
  write_db_id:
    type: knowledge_base    # 模型/资源选择器: knowledge_base / knowledge_bases / llm / embed / rerank
    default: ""
    description: "默认导入目标"
```

- 基础类型: `string` / `path` / `textarea` / `number` (可加 `integer` / `minimum` / `maximum`) / `bool` / `select` (配 `options`);
- 模型与资源选择器: `llm` / `embed` / `rerank` (引用后端模型配置名) 与 `knowledge_base` / `knowledge_bases` (引用 RAG 知识库), 前端以下拉选项渲染, 模型引用的运行时注入与校验见 [RAG 与会话覆盖](../plugins/rag-and-session-overrides.md);
- 配置值按四级合并后注入工具工厂 (见下"插件配置与会话级覆盖"), schema 不提供校验之外的安装行为变化。

### 管理权限声明 (可选)

插件通过 meta.yaml 显式声明哪些工具 / 命令属于管理入口, 由宿主统一授权; 不按工具名, 配置字段名或描述猜测。用户侧的管理组配置见 [系统管理员](../plugins/system-administrators.md)

| 字段 | 契约 |
| --- | --- |
| `permission_schema_version` | 填 1; 不支持的版本拒绝加载 |
| `management_permissions` | 权限 ID -> 规则, ID 只在当前插件内有效 |
| `tool_permissions` | 已声明工具名 -> 所需权限 ID 列表 |
| `command_permissions` | 已声明命令名 -> `{default?, subcommands?}` |

每条规则的字段:

| 字段 | 要求 | 含义 |
| --- | --- | --- |
| `description` | 必填非空字符串 | 前端显示的权限用途 |
| `requirements` | 可选, 最多 32 项非空字符串 | 展示仍需满足的开关 / 范围 / 审批, 只作说明不参与判断 |
| `caller_list` | 可选, config_schema 中的 ID 名单字段 | 以插件实际安装配置中的名单作为本地授权来源 |
| `empty_policy` | caller_list 存在时必填, `allow` / `deny`; 否则不得出现 | 名单为空时的本地判断 |
| `system_admin` | 必填布尔 | true 时允许管理组授予; false 只认本地名单 |

```yaml
permission_schema_version: 1
tools:
  group_admin_list_group_requests: 查询申请
  group_admin_handle_group_request: 处理申请
config_schema:
  allowed_read_callers:
    type: textarea
  request_managers:
    type: textarea
management_permissions:
  read:
    description: 使用群管理查询工具
    caller_list: allowed_read_callers
    empty_policy: allow
    system_admin: true
  requests:
    description: 查询和处理入群申请与邀请
    caller_list: request_managers
    empty_policy: deny
    system_admin: true
tool_permissions:
  group_admin_list_group_requests: [read, requests]
  group_admin_handle_group_request: [requests]
```

命令写法为 `command_permissions: {<命令名>: {default: [...], subcommands: {<子命令>: [...]}}}`, 命令须列入 `commands`, 子命令须在命令注册信息中声明

判定规则:

- 一个入口列出多个权限时全部满足 (AND); 每个权限内部为"本地名单允许 OR 管理组与成员例外授权"。没有 caller_list 的权限本地路径恒为拒绝, 只能由管理组或成员例外授予
- 子命令使用 `default` 与精确匹配子命令规则的并集, 子命令配置不能解除命令默认权限; 子命令名精确匹配已解析的原生命令 token, 不按前缀匹配。命令授权需要宿主识别原生命令后创建的可信作用域, 模型工具作用域不能创建
- 未绑定管理权限的已声明入口是普通入口, 行为不变; 未知入口, 已停用入口, 管理入口缺少可信平台身份或名单结构错误一律拒绝
- 没有声明的旧插件保持原行为。权限映射引用未声明入口 / 未定义权限, 列表为空或重复, 未知规则字段, 非法 empty_policy 或非布尔 system_admin 均视为无效 metadata: 拒绝加载该插件, 前端显示原因并记日志, 不退化成允许, 不中断目录扫描与平台进程
- 至少一条 `system_admin: true` 的合法声明才算"已接入"管理组与成员例外授权

宿主接口位于权限服务, 插件只调用这两项: `authorize_plugin_entry(binding, subcommand=None)` 返回判定结果 (用于工具过滤与预览), `require_plugin_entry_permission(...)` 在 denied 时抛 `PluginPermissionDenied` (用于执行边界)。binding 由宿主创建并固定插件, 入口种类, 名称与实例, 调用身份取自可信作用域, 模型参数不能提供身份, 名单或配置版本

判定结果 `AuthorizationDecision` 含 `status` (allowed / denied / not_applicable), 入口身份, `required_permissions`, 每项 `grants` (来源 local_list / local_empty_allow / administrator_group / administrator_override 及命中组或例外条目 ID), `reason_code`, `policy_revision` 与 `permission_fingerprint` (供持久申请复核)。`reason_code` 取值: `permission_denied` (确未授权), `identity_missing`, `entry_disabled`, `stale_authorization` (检查与写入之间版本变化), `invalid_permission_config` (名单结构错误), `authorization_error` (检查本身异常, 记完整堆栈, 提示查看后端日志), `unknown_entry`

工具过滤结果不能作为执行凭证; 同一处理步骤内复用一份判定, 步骤结束即失效, 复制出去的上下文同样失效, 并按当前调用身份区分, 异步等待后和平台写入前重新校验

## 安装 / 启停 / 卸载

```python
from satrap import SimpleSession

plugin = session.install_plugin("./plugins/my-plugin")   # 返回 Plugin 实例
plugin.name / plugin.version / plugin.author / plugin.repo   # meta.yaml 元信息

session.disable_plugin("my-plugin")    # 聚合停用: 压制名下全部能力
session.enable_plugin("my-plugin")     # 聚合启用: 按独立状态恢复
session.uninstall_plugin("my-plugin")  # 卸载: 全量回收, 不留孤儿
session.list_plugins()
```

异步版 `install_plugin` / `uninstall_plugin` / `enable_plugin` / `disable_plugin` 均为 async (`await session.install_plugin(path)`), 并支持 `mcp.py` 自动接入。同步版安装含 `mcp.py` 的插件会跳过该文件并警告。

也可一键扫描安装全部可用插件:

```python
from satrap.edictum.plugin import install_all_plugins, install_all_plugins_async

install_all_plugins(session)              # 同步: 扫描官方预设目录 + 用户目录
await install_all_plugins_async(session)  # 异步
```

**插件目录扫描**: 官方预设目录 `satrap/expend/plugins` (只读基线) 在前, 用户插件目录 `.satrap/plugins` (用户自添加) 在后; 同名插件冲突时官方优先 (用户同名被跳过并记 info)。单个插件安装失败不影响其余 (记 error)。

## 双层启停与独立接口

插件内每项能力可**独立启停**, 聚合恢复不会误开独立停用的能力。推荐通过插件实例接口操作:

```python
plugin.disable_tool("calc")      # 独立停用插件内工具
plugin.enable_tool("calc")       # 独立启用
plugin.disable_skill("demo")     # 同步版返回 bool; 异步版需 await
plugin.disable_mcp("fs")         # 独立停用 MCP 连接的全部工具
plugin.disable_handler("log")    # 独立停用处理器
plugin.disable_command("plan")   # 独立停用命令
plugin.list_capabilities()        # 展示插件内每项能力的实效状态 (含 meta.yaml 声明的 description)
```

> 注意: 插件内能力的独立启停建议走插件实例接口, 会话全局接口 (`session.disable_tool`) 不维护插件状态; 插件停用期间对名下能力的操作以恢复时的独立状态为准。
>
> 工具定义与执行均按「独立位 ∧ 插件聚合开关」过滤: 插件停用后, 即使 `enable_tool` / `enable_all_tools` 更新了独立位, 工具也不会出现在模型收到的 `get_tools_definitions()` 中, 直接执行仍返回 disabled 错误. 当前调用不可用的工具也会从模型定义中隐藏. 处理器同样按独立位与插件聚合开关过滤; 停用期间修改独立状态不会绕过插件开关, 重新启用插件后按独立状态恢复

## 插件配置与会话级覆盖

声明了 `config_schema` 的插件支持运行时配置, 按**四级合并** (后者覆盖前者):

```text
schema 默认 < 全局插件配置 (.satrap/config/plugins/<name>.json) < Edictum 命名配置 (session_class_config) < 当前会话覆盖
```

- **会话级覆盖**存平台库 `session_config_overrides` 表, 按会话与配置域隔离; 空值按 schema 校验, **删除键表示恢复继承**, 不保存合并结果, 对象和数组按字段整体替换;
- 合并后的配置作为 `config` 参数注入 `get_tools(session, config, ...)` 等工厂, 工具按当前生效配置工作;
- Chat 前端经 `GET/PUT /api/chat/session-plugin-config` 读写覆盖 (GET 返回合并后配置与各字段来源), 控制服务另有 `/config/session-plugin-config` 冷接口; 覆盖记录随会话进入删除 / 归档 / 恢复 / 分支生命周期;
- 完整语义 (字段来源、并发控制、RAG 插件示例) 见 [RAG 与会话覆盖](../plugins/rag-and-session-overrides.md)。

## 能力收集约定 (collect_*)

每个能力文件支持多种导出方式, 安装时按优先级自动扫描:

| 文件 | 收集方式 (按优先级) |
| --- | --- |
| `tools.py` | ① `get_tools(...)` 工厂, 按签名自适应绑定: `(session, config, resources=...)` → `(session, config, resources)` → `(session, config)` → `(session)` → `()`; ② 模块内 `Tool`/`AsyncTool` 子类 (无参构造, 排除基类) |
| `skills.py` | ① `skills/` 子目录 (每个文件夹一个 `skill.md`); ② 导出 `skills: list[Skill]` |
| `mcp.py` | ① 导出 `clients: dict[str, MCPClient]`; ② `build_clients()` 工厂 |
| `commands.py` | ① `build_commands(session)` 工厂 (返回 (同步, 异步) 二元组或同步映射); ② 导出 `commands` / `async_commands` 字典; ③ `cmd_*` (同步) / `cmd_*_async` (异步) 约定 |
| `handlers.py` | ① `build_handlers(session)` 工厂; ② 导出 `handlers: list[SessionHandler]`; ③ 4 个约定函数 (`before_user_send` / `after_user_send` / `before_model_reply` / `after_model_reply`) |
| `state.py` / `hooks.py` | 导出 `cleanup(session)` 卸载清理回调 (兼容旧命名 `reset_plugin_state`) |

**冲突即失败**: 安装过程中任一能力与已注册能力同名冲突 (工具 / 技能 / 处理器 / 命令 / MCP 连接), 或插件名重复, 立即抛 `ValueError` 并**回滚**已注册能力与 `sys.path`, 不留孤儿。

## 宿主能力扩展、高级配置与声明式前端协议

### 1. PluginHost 与 StandalonePluginHost

插件能力工厂 (`build_tools` / `build_handlers` 等) 若声明了仅关键字参数 `*, plugin_host: PluginHost | None = None`, 以及独立前端模块 (`frontend.py`) 均可通过宿主安全接口访问以下隔离能力 (无需直接读写内部数据库或全局配置文件):

- `plugin_host.models`: 只读读取已配置模型目录 (API Key 与 URL 凭据已自动脱敏), 支持按类型筛选 (`list_models("llm")`, `get_model(name)`).
- `plugin_host.telemetry`: 只读查询宿主使用量遥测 (`usage_enabled()`, `query_llm_usage(start=..., end=..., service=..., model_configs=...)`), 自动合并预聚合桶、边缘明细与内存待写队列 (含 `uncached_input_tokens` 与 `cache_write_tokens`).
- `plugin_host.storage`: 读写当前插件专属的隔离存储目录 `.satrap/data/plugin_data/<plugin_name>/` (`read_json`, `write_json_atomic`), 自动防目录穿越并用 `FileLock` 加锁.
- `plugin_host.config`: 读取与原子局部修补全局插件配置 (`get()`, `patch(updates)`), 走 strict schema 校验与共享配置锁.
- `plugin_host.ui`: 在工具、命令或前端动作修改持久化状态后调用 `notify(*slots)` 提示宿主防抖推送最新挂载点视图 (`plugin_frontend_update`).
- `plugin_host.interaction`: 通过 `available`、`ask_sync(question, options)`、`ask_async(question, options)` 复用宿主注入的 `user_input_provider` 提问通道, 与普通 `ask_user` 共享统一的 `ChatDock` 交互停靠栏.

### 2. 结构化 config_schema 与 reload_mode

- 支持嵌套类型 `llms` (多选 LLM 模型名)、`object` (嵌套固定键对象) 与 `list` (动态列表, 最多 3 层嵌套; 支持 `display: table | cards`、`unique_by`、`sync_from: llm` 及 256 KiB JSON 上限).
- `meta.yaml` 支持 `reload_mode: hot | reinstall` (默认 `reinstall`). 声明为 `hot` 的插件在保存全局配置或触发 `config_updated` 前端动作后, 会话运行时原地更新配置而不触发卸载/重装周期.

### 3. 受控声明式前端扩展 (`frontend`)

插件可在 `meta.yaml` 的 `frontend` 节声明严格白名单约束的 UI 组件与动作 (不允许注入脚本或任意 HTML):

- **允许挂载点 (`slots`)**: `chat-bar` (`display: inline | collapsed`; `inline` 最多 2 项且仅限 `ring` / `badge` / `toggle` / `button`, `collapsed` 最多 6 项)、`chat-dock` (输入区上方停靠栏, `display: always | active | auto`, 最多 3 项且禁用 `table` 与 `section`)、`chat-sidebar` (右侧可伸缩工作区侧栏, 最多 16 项, 配合 `frontend.sidebar` 声明单面板 `title` / `description` / `icon` / `badge`, 或经 `frontend.sidebar.panels` 拆分最多 4 个独立子面板 `{id, title, description?, icon?, badge?, components?}`; `icon` 白名单含 `list-todo`, `activity`, `bot`, `cpu`, `folder`, `git-branch`, `git-compare`, `terminal`, `puzzle`, `sparkles`, `layers`)、`chat-setting` (最多 8 项)、`plugin-detail` (最多 12 项).
- **10 类固定组件**: `ring`, `badge`, `line-item`, `progress`, `table`, `button`, `toggle`, `select`, `checklist`, `section`, 其中 `ring` 与 `badge` 可携带最多 6 项子组件的 `popover`, `section` 可携带最多 10 项子组件 (不可嵌套 `section` 或 `popover`). 文本插值仅支持纯数据路径 `{key}`.
- **配套 `frontend.py`**: 提供同步函数 `get_frontend_data(context, config, *, plugin_host)` 返回不超 64 KiB 的纯 JSON 数据, 以及 `invoke_frontend_action(action, params, context, config, *, plugin_host)` 处理白名单动作 (`FrontendActionResult`). Chat 与 Control 服务分别经 `/api/chat/plugins/frontend`、`/config/plugins/{name}/frontend` 及对应 `/frontend/action` 接口调度, 活跃 Chat 会话还可通过 WebSocket `plugin_frontend_update` 事件实时接收更新.

## 错误处理

### 安装期

- `meta.yaml` 缺失 / 格式非法 / 缺 `name` → 抛 `ValueError`
- 能力冲突 / 插件名重复 → 抛 `ValueError`, 全量回滚
- `mcp.py` 客户端连接失败 → 关闭已建连接后 re-raise, 触发回滚
- 能力声明 (meta.yaml 五类键) 与扫描结果不匹配 → 仅 `warning`, 不改变安装行为
- 异步回调混入 (handlers 含 `async def`) → 全同步协议统一抛 `TypeError`

### 运行期 (handler 异常)

插件 handler 与会话内 handler 走相同的 `_invoke_handler` 隔离路径, 按 `SessionHandler.error_policy` 处理:

| 策略 | 行为 | 适用 |
| --- | --- | --- |
| `"continue"` (默认) | 异常记 `error` 日志后返回 `None`, 该 handler 本次调用视为透传, **后续 handler 与模型调用照常** | 通知型 / 注入型 handler, 不应因自身故障拖垮会话 |
| `"abort"` | 异常被包装为 `HandlerAbortError` 抛出, **中断整轮 run** | 关键前置校验, 失败必须终止 |

**主动短路** (仅 `before_user_send`): `HandlerResult.respond(text)` / `reject(reason)` 短路跳过模型 (text 作为 run 返回, `after_model_reply` 仍执行); `abort(reason)` 抛 `HandlerAbortError` 故障终止 (此异常不被隔离, 直接透传)。

**各阶段异常路径**:
- `before_user_send` / `after_user_send` / `before_model_reply`: 异常走隔离, 默认不影响主流程
- `after_model_reply`: 在模型调用的 `finally` 中执行; 模型异常时 `result=None` 且 `ctx.error` 置位, 此时 handler 仍被调用, 但其返回的改写被忽略 (`ctx.error is None` 才接受改写)
- 模型调用本身异常 (`except BaseException`): 记录到 `ctx.error` 后**原样 re-raise** (不隔离), 传播给 `run()` 调用方

**异步版超时**: `_invoke_handler_async` 用 `asyncio.wait_for(to_thread(fn), timeout)` (默认 `HANDLER_TIMEOUT=30s`, 可被 `handler.timeout` 覆盖), 超时抛 `TimeoutError` 按 `error_policy` 处理。关键语义: **超时只放弃等待结果, 底层工作线程仍跑完**, 故约定 handler 网络调用需自设超时。

### 卸载期

`close()` 异常不阻断: 卸载 / 移除 handler 时 `close()` 抛错仅记 `warning`, 不影响其余清理。`close()` 契约: 同步函数、幂等、容忍回调曾被超时取消的中间状态。

## 安全提示

安装插件 = 执行其代码 (tools.py / skills.py / mcp.py / handlers.py 均会被 import)。meta.yaml 的 `author` / `repo` 仅用于溯源, 不提供安全保证, 请仅安装可信来源的插件。

## 同步 / 异步差异

| 能力 | SimpleSession (同步) | AsyncSimpleSession (异步) |
|---|---|---|
| 插件接口 | 同步 (`install_plugin` 等) | async (`await install_plugin` / `uninstall_plugin` / `enable_plugin` / `disable_plugin`) |
| 工具基类 | `Tool` | `AsyncTool` |
| MCP 接入 | 不支持 (插件 `mcp.py` 跳过并警告) | 支持 (`mcp.py` 自动接入, 工具注册进主工作流) |
| 命令 | 仅同步命令 (`commands` / `cmd_*`) | 仅异步命令 (`async_commands` / `cmd_*_async`) |
| handler 执行 | 同步直调, 无超时保护 | `to_thread` + `wait_for` 超时 (默认 30s) |
