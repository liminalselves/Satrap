# satrap_coding 插件: 简易 Coding Agent

`satrap_coding` 是官方预设目录 (`satrap/expend/plugins`) 下的目录插件, 把 SimpleSession / AsyncSimpleSession 扩展成一个可用的 Coding Agent: 文件读写、shell、子代理, 以及目标 / 计划两种工作模式。安装后能力自动注册进会话, 卸载时全量回收。

> 搜索 (search/fetch_page) 与代码沙箱 (code_sandbox) 由 `base_take` 提供, 长期记忆由独立 `memory` 插件提供; 两插件在同一会话内共享私有 sandbox。

## 安装

`satrap_coding` 位于官方预设目录, 可一键安装全部预设插件, 也可以手动安装:

```python
from satrap import SimpleSession
from satrap.edictum.plugin import install_all_plugins

session = SimpleSession("conv-1", llm, db_path="chat.db")
install_all_plugins(session)   # 安装全部预设插件 (含 satrap_coding)

# 或只安装单个插件
session.install_plugin("./satrap/expend/plugins/satrap_coding")

plugin = session.list_plugins()[0]
plugin.name          # "satrap_coding"
plugin.tools         # 13 个工具 (名称 -> 独立启用状态)
plugin.commands      # goal / plan
plugin.skills        # goal / plan
plugin.handlers      # satrap_coding.inject
plugin.capability_descriptions   # meta.yaml 声明的五类能力描述 (kind -> {名字: 描述})
plugin.list_capabilities()       # 每项能力带 name / enabled / description

session.uninstall_plugin("satrap_coding")   # 全部回收
```

异步版 `AsyncSimpleSession` 同样支持 (`await session.install_plugin(path)`)。

## 能力清单

| 类别 | 能力 | 说明 |
| --- | --- | --- |
| 文件 | read_file / write_file / edit_file / search_replace / apply_patch / list_dir / glob_files / grep_files | 工作区内操作, 外部单文件读取与写类按下表审批 |
| 工作区变更 | workspace_diff | 查看 Git 工作区变更摘要或单文件补丁 |
| 任务撤销 | workspace_undo | 预览并撤销同一任务已发布的普通文本文件变更 |
| 代码导航 | code_nav | 使用宿主配置的语言服务器查询定义、引用和文档符号 |
| 询问 | ask_user | 获取缺失信息, 建议提供 2-3 个推荐选项, 未配置输入通道时返回占位说明 |
| 执行 | shell | 本机 Windows PowerShell/cmd 或 POSIX bash/sh, 默认按系统选择, 按三档模式审批, 计划模式禁用 |
| 后台命令 | shell_control | 查询、读取输出尾部、等待或取消异步 Shell 命令 |
| 任务 | todo_write | 会话级任务清单, `add` 接受单条文本或按顺序追加 `item` 中的文本数组, 另支持 `done`、`list`、`clear` |
| 子代理 | subagent | `explore` 批量只读调研, `worker` 单项执行, 共用主会话审批约束 |
| 后台子代理 | subagent_control | 查询、等待、取消或接续异步后台探索 |
| 命令 | /goal /plan | 目标与计划模式的用户侧接口 |
| 技能 | goal / plan | 同命令的面向 Agent 的技能指令 |
| 处理器 | satrap_coding.inject | 用户消息进入模型前加载持续目标和工作区项目指令 |

> `ask_user` 需要宿主特殊适配: 宿主必须设置 `session.user_input_provider`, 展示工具提出的问题, 等待用户回答并把回答回填到当前工具调用。未适配时工具只返回占位说明, 不会自动暂停并跨消息恢复

### 项目指令

启用 `satrap_coding.inject` 后, 主会话在每轮首次调用模型前读取当前工作区根目录的 `AGENTS.md`。文件按 UTF-8 读取, 最多读取 128 KiB 正文, 超出时标记截断。项目指令随本轮请求固定, 恢复中断的任务使用原快照, 新一轮读取当前文件。

`read_file` 读取工作区内文件或 `list_dir` 查看工作区内目录时, 工具响应会附上根目录以下到目标目录沿途的 `AGENTS.md`。指令标明工作区相对路径, 只适用于所在目录及其子目录, 越具体的指令优先。准备新建文件或移动到新目录时, 可以先用 `list_dir` 查看最近的现有目标目录。每个工具响应最多附加 128 KiB 目录指令正文, 超出时优先保留距目标最近的指令。受保护路径、符号链接及工作区外的指令文件会跳过。

### 按任务撤销

`workspace_undo` 默认执行 `preview`, 传入原任务 `task_id` 获取净变化的逆向差异。执行时传 `operation="apply"` 及预览返回的 `preview_id`, 复用文件写审批和批量提交。任一路径发生外部覆盖或版本不匹配时整批取消, 重复提交已完成的预览返回原回执。只跟踪编程文件工具发布的工作区内普通文本, 一次最多撤销 32 个净变更路径。无法确认发布结果、历史仅有哈希、含硬链接或 NTFS 命名数据流时返回 `not_undoable`。原始字节存放于宿主私有目录, 每个任务有独立的快照上限。

### 任务工作树

Chat 的 `POST /api/chat/send` 接受 `workspace_mode="worktree"` 与可选的 `base_ref`, 默认从当前 `HEAD` 建立独立 Git worktree, 返回 `worktree_id`。原项目已有未提交修改不会复制到检出目录。恢复和重试沿用已登记的工作树, 本轮及其派生后台任务使用同一个工作区。通过 `POST /api/chat/worktree` 传 `conversation`、`worktree_id` 和 `operation="diff"` 查询相对基础提交的文本补丁, 或传 `operation="release"` 清理无在途引用的干净工作树。补丁导出受长度与保护目录限制, 遇到缺失路径或截断时通过 `omitted_paths` 和 `truncated` 提示。交付后的合并由用户或经批准的文件工具执行。

### 后台作业记录

`shell_control` 与 `subagent_control` 的 `list` 返回当前发起者最近的作业。已完成结果和 Shell 输出尾部可跨重启查询, 子代理按输入顺序保留已完成子项。旧进程中无法确认结束的作业标记为 `interrupted`, 不自动重试。Chat 的完成通知与作业终态同事务入队, 通过作业 ID 和执行序号去重。有工作树归属的通知只交给该工作树的轮次。结束后七天的查询记录在加载时清理。

### 代码导航

`code_nav` 提供 `definition`、`references` 和 `document_symbols`。给出工作区文件路径, 查询定义或引用时传从 1 开始的行号和 Unicode 字符列。结果位置使用工作区相对路径, 只返回通过文件保护校验的位置。

部署者通过 `python_lsp_command` 和 `typescript_lsp_command` 配置可信的本机语言服务器, 参数为 JSON 字符串数组。Windows 上可写成 `["C:/Program Files/nodejs/node.exe","C:/langservers/pyright/dist/pyright-langserver.js","--stdio"]`。语言服务器可能加载项目配置, 只在可信项目启用。没有配置时工具返回 `lsp_unavailable`, 文本搜索仍可使用。

### 子代理

`subagent` 传入单条 `task` 时默认使用 `worker`。持久会话中的单项结果包含 `agent_id`、`run_id`、`status` 和 `summary` 或错误说明。`worker` 和 `advance_worker` 都执行单项任务, 可以调用父会话中有效的工具, 文件写入、Shell 和其他受限操作继续使用宿主审批。`task` 数组默认使用 `explore`, 仅开放本插件的 `read_file`、`list_dir`、`glob_files`、`grep_files` 和已配置语言服务器的 `code_nav`。`tools` 可进一步收窄各角色的范围, 指定当前不可用的工具时委派失败。委派与后台控制工具由父代理调用。

在插件设置里可为三个角色分别选择命名模型。`explore` 和 `worker` 留空时沿用父会话模型。`advance_worker` 默认隐藏, 开启暴露开关并选定模型后, 主代理可以显式委派该角色。指定过命名模型的子会话会保存 `model_config` 和实际模型 `model`, 改配后追问与恢复仍按原配置名称查找。原模型配置不可用时返回 `model_unavailable`。

```json
{"task": ["梳理插件注册入口", "找出覆盖该入口的测试"], "role": "explore"}
```

每批最多 32 项, 异步会话的前后台子代理共享 `subagent_max_concurrency` 个并发名额 (默认 3), 同步批次按输入顺序执行。探索任务从开始执行起默认限时 120 秒, 可通过 `timeout_seconds` 设为 1 到 10,800 秒 (最长 3 小时)。同步工具在当前步骤返回后检查时限。批量结果按输入顺序返回 `results`, 每项包含 `index`、`task`、`status` 和 `summary` 或 `error`。任一项失败或超时时, 其余任务继续执行, 总结果的 `ok` 为 `false`。

在异步会话调用 `subagent` 时设置 `background: true`, 可立即取得 `job_id` 并继续主任务。后台模式使用 `explore`。后台单文件读取限于当前会话的工作区、上传目录和沙箱, 目录列表和搜索限于工作区。

自动续跑通知按原顺序附带整批的逐项状态和摘要, 单项超过 480 字符时标记截断。可通过 `subagent_control` 查询完整结果。

调用 `subagent_control` 时提供 `job_id` 和 `operation`。`status` 立即查询, `wait` 最多等待 `timeout_seconds` 秒, `cancel` 请求取消并在执行退出前显示 `cancelling`。加上从 1 开始的 `index` 可操作单项。`cancel_requested` 表示这次调用是否发出了取消请求。目标已结束时返回原终态及 `cancel_requested: false`、`reason: "already_terminal"`。`wait` 超时会返回当前状态和 `wait_timed_out: true`, 任务继续执行。整批到达终态时, Chat 实时流发送带 `job_id` 和 `status` 的 `subagent_job_update`。任务结果也进入主会话, 可在当前轮次消费或唤起后台续跑轮次。主代理已经通过 `wait` 收到整批终态时, 不重复投递。

`list` 默认列出后台作业, 设置 `scope: "agents"` 分页列出当前调用者的子会话, 使用返回的 `next_cursor` 继续查询。`status` 可按 `agent_id` 查询最近一轮, 或加 `run_id` 查询某一轮。异步后台仍可用 `job_id` 和 `index` 寻址。子会话与历史随父会话保留, 后台作业记录的七天清理后仍可按 `agent_id` 查询。

`message` 使用 `instructions` 向子任务补充指令, 可通过 `agent_id` 或后台作业的 `job_id` 与 `index` 寻址。返回的 `message_id` 可在子任务的 `messages` 中查询 `queued`、`applied` 或 `discarded`。运行中在下一次尚未冻结的模型请求前处理补充指令。已完成的子代理在原会话上开启新 `run_id`。同步和前台异步的接续等待本轮结束, 异步后台接续立即返回状态。

服务重启后, 原执行标为 `interrupted` 时可用 `resume` 加 `agent_id` 与原 `run_id` 继续。已确认完成的步骤直接使用原结果。工具步骤的结果未知时显示 `needs_attention` 和 `step_id`, 用户可通过 `POST /api/chat/runs/action` 提交 `conversation`、`agent_id`、`run_id`、`step_id` 与 `action: "authorize_retry"` 确认一次重试, 随后用 `resume` 恢复。模型、工具配置或工作树发生变化时返回相应错误。卸载插件会取消未结束的后台探索。只有作业摘要的旧记录仍可查询。

Chat 在后续普通轮次中也可以接续之前 worktree 上的子会话。运行中的补充消息直接进入原轮次; 启动新轮次或恢复中断轮次时, 宿主临时加载并锁住子会话原工作树。原目录已不可用时返回 `workspace_unavailable`。`resume` 查询已完成且无待处理消息的轮次时直接返回原状态。

### Shell 平台选择与生命周期

异步会话可用 `shell(command=..., background=true)` 启动后台命令。审批通过并实际创建进程后返回 `job_id`。每个会话可同时运行 2 个后台命令, `timeout` 仍按实际命令执行计时。`shell_control` 的 `status` 查询状态, `output` 读取当前输出尾部, `wait` 限时等待并返回输出, `cancel` 请求回收进程。进程退出并完成输出收尾后, Chat 可用结果摘要唤起主代理。

`shell` 参数默认 `auto`: Windows 使用 PowerShell, POSIX 优先 bash, 缺少 bash 时使用 sh。也可显式选择 `powershell`、`cmd`、`bash` 或 `sh`; 不支持的系统组合和缺少解释器会明确报错。审批记录包含实际解释器绝对路径、完整 argv 和工作目录, 执行使用同一份参数。

bash/sh 非交互运行, 不读取个人登录配置或继承 `BASH_ENV`/`ENV` 启动脚本。输出使用 UTF-8, stdin 关闭, stdout/stderr 分别持续排空且每路只保留最多 80 KB 的尾部, 返回正文最多 20,000 字符, 另附状态和截断说明。POSIX 执行使用独立进程组, 超时和取消会回收该组内后代; Shell 提前退出但后代仍持有输出管道时也受总超时限制。异步取消会等待实际回收后再结束调用。主动脱离进程组的程序不在此清理保证内。

命令分级支持 POSIX 引号、换行和常见嵌套 Shell, 动态展开保守按高风险处理。它提供审批辅助, 不是操作系统沙箱; 已批准的本机命令仍具有运行进程的系统权限。

### 文件读取与修改

`grep_files` 的 `path` 可指定目录或单个文件，省略时搜索工作区根目录。搜索单文件时，`glob` 按文件名过滤。显式目标不存在、受保护或读取失败时返回结构化错误。

`grep_files` 默认使用工作区根目录及各子目录的 `.gitignore`，普通目录也适用。Git 工作树设置 `core.ignorecase=true` 时，忽略规则匹配不区分大小写。设置 `include_ignored: true` 可搜索忽略文件，目录遍历仍会跳过受保护路径。结果按目录条目名称和文件内行号稳定输出。默认每页 100 条，`limit` 可设为 1 至 500，返回的 `next_offset` 是下一页应传入的 `offset`。

`workspace_diff` 查看当前 Git 工作区相对 `HEAD` 的文件状态和未跟踪文件名, 需要本机 Git 及已有的 `HEAD` 提交。摘要中 `changes` 和 `untracked` 各最多 500 条。提供 `path` 可查看单个文件的补丁, 补丁最多 32 KiB, 未跟踪文件仅返回名称。输出的 `scope: "workspace"` 表示共享工作区的变更, 可能包含其他任务或用户的改动。

设置 `scope: "task"` 可查询同一会话、同一工作区中当前任务的文件变更清单, 普通目录也适用。成功的编程写工具会返回 `task_id`, 可用它查询历史任务。主 Agent 与子 Agent 的记录汇总到同一任务, 并标明操作、执行角色和写入前后的内容版本。可用 `path` 筛选文件, 移动记录可按源路径或目标路径查询。使用 `next_offset` 接续下一页。任务清单记录的是工具成功发布的变更, Shell 和外部进程的修改通过工作区视图查看。

`read_file` 的 `offset` 从 0 开始。返回结果包含从 1 开始的行号、当前页范围和 `read_version`。同一工作流对同一版本的分页读取会合并已读范围。触及分页上限时可以缩小 `limit` 补读。单行超过 16 KiB 或无法无损解码时，该行不具备修改所需的已读证据。文件变化后要重新读取获得新版本。

- `edit_file` 传入 `path`、`read_version` 和 `new`。默认文本模式还需 `old`，匹配多处时可用 `replace_all: true`，并读全所有匹配行。设置 `mode: "lines"` 时传入 `start_line` 和 `end_line`，范围包含首尾两行。此模式可传 `expected_old` 核对原文，传 `new: ""` 删除整段。
- `search_replace` 接受同一版本上的多个文本或行范围替换。工具在原文上定位所有项。任一项校验失败或范围重叠时取消整个请求，错误包含对应的替换项序号。
- `apply_patch` 的 `files` 数组可混合新建、修改、重命名和删除，每批最多 32 项 UTF-8 文本文件操作。新建项传 `path` 和 `content`。修改项传 `path`、`read_version` 和 `replacements`，替换项格式与 `search_replace` 相同。重命名或移动传 `path`、`read_version` 和 `new_path`。删除传 `path`、`read_version` 和 `delete: true`。
- 每个路径在一批内只能出现一次，移动目标也计入。新建和移动的目标必须不存在，缺少的父目录会一并创建。需要审批时在同一张卡片上展示全部操作。发布遇到冲突或失败时，工具按反序尝试撤回本批变更并清理本批创建的空目录。修改时会暂存原文件以保留其身份和元数据。`rolled_back` 列出已恢复的路径，`rollback_failed` 列出未能恢复的操作。移动或删除无法恢复原路径时，`backup_path` 指向审批前的内容副本，`preserved_path` 指向包含外部更新的暂存原件（如有）。若暂存文件未能清理，回执会另列 `cleanup_failed`，并保留已应用的文件变更状态。
- `write_file` 新建文件时可省略版本。覆盖已有文件前需读全，追加需读到当前最后一行。空文件需先成功读取。

## 三档审批

审批策略由宿主统一持有, /approve 和 approval_model 已迁至独立的 [permissions 插件](permissions-plugin.md)。先启用该插件, Chat 可在「对话设置 → 对话 → 执行审批模式」切换当前会话模式, 与 `/approve mode` 共用同一份状态, 保存后立即生效并持久化; 默认 `user`:

| 操作 | user | auto | full-access |
| --- | --- | --- | --- |
| 工作区及当前会话上传/沙箱内普通文件读取 | 直接执行 | 直接执行 | 直接执行 |
| 实际会话沙箱内普通文件修改 | 直接执行 | 直接执行 | 直接执行 |
| 工作区其它文件修改 | 人工审批 | 独立模型审批 | 直接执行 |
| 本机 Shell | 人工审批 | 独立模型审批 | 直接执行 |
| 显式外部单文件读取 | 人工审批 | 独立模型审批 | 直接执行 |
| 外部目录枚举, 搜索和文件修改 | 拒绝 | 拒绝 | 允许, 修改仍受计划模式限制 |
| 硬保护路径, 黑名单命令, 已禁用或失效工具 | 拒绝 | 拒绝 | 拒绝 |

`/plan on` 独立于三档审批, 始终禁止文件修改和所有 Shell, 保留普通文件读取
Shell 运行在本机进程权限下, 没有操作系统文件或网络隔离; 命令分类只用于风险提示和硬拒绝, 不能证明命令只读
因此 `user` 和 `auto` 对所有 Shell 创建审批请求, 不采用命令首词白名单免审批

### 单次精确动作

审批请求绑定会话, 轮次, 真实调用者, 工具, 权限版本和十分钟有效期
文件包含实际修改前后内容及 diff, Shell 包含完整命令, argv, 解释器, cwd, 超时和环境变量放行名称
审批等待后及实际副作用前重新核验模式, 原始文件字节, 路径, 工具安装启用状态, 平台账号与路由代次
原文件或宿主边界改变时取消执行, 不用旧批准覆盖外部修改
这些核验用于避免等待期间的普通状态变化, 不代替操作系统沙箱或抵御恶意宿主进程的并发文件替换

`read_file` 与 `base_take.read_document` 共用 `core/file_access/` 的文件边界。外部读取审批固定真实路径, 文件指纹和精确分页/解析参数, 不提前读取正文; 每次调用重新审批, 不持久授予文件或父目录权限。异步工具先在事件循环完成审批, 再在线程内复核和解析, 读取后变化也会丢弃结果。目录枚举, glob/grep 和写入的原有范围不变。

### auto 的独立审查

默认使用当前模型客户端; permissions 插件的 `approval_model` 可指定宿主模型表中的配置名称
请求使用独立消息列表, 不注册工具, 不运行主 Agent 或子代理循环
证据包含有界主会话及实际执行工作流的用户消息, 可见助手消息和工具调用结果, 不读取隐藏思考
执行协议在工具边界冻结本轮尚未提交的可见消息, 嵌套子代理保留主代理证据入口; 作用域结束即撤销, 不为了审批提前写入历史
子代理证据单独标记, 不能冒充主会话用户的授权
模型必须返回严格 JSON `{"decision":"allow|deny|ask","reason":"依据"}`:

- `allow`: 真正批准当前精确动作
- `deny`: 不执行, 返回 `approval_denied` 与具体原因; 主模型应选择实质上更安全的做法或向用户澄清, 不应变换写法绕过
- `ask`, 格式错误, 模型异常或六十秒超时: 转人工
- 无人工通道: 返回 `approval_required`, 不执行

同步模型调用在有界等待线程中完成; 超时后晚到的模型结果不能授权动作, 网络请求本身仍受模型客户端超时控制
超过模型审查材料限额的动作直接转人工, 不截掉实际修改后自动批准
审批日志保存动作摘要, 决定, 审查来源和原因, 不落盘完整文件与对话

### 人工回填与宿主权限

`ask_user` 只负责询问信息, 不再授予执行权限
宿主通过 `session.approval_provider` 接收不可变 `ApprovalRequest`, 返回绑定该请求的 `ApprovalResult`
Chat 复用带独立 request_id 的待回答回填链路, 使用专用审批卡片; 命令或文件操作详情默认折叠, 不把模型审查使用的对话证据作为卡片正文。Shell 展开后显示本次命令, 解释器和工作目录, 可进一步查看固定参数。卡片只提供 `批准本次` 和 `拒绝`, 无自由输入或跳过入口; 后端拒绝非选项回答, 重连快照保留卡片类型和实际动作
普通 `y`, `all` 或后续群聊消息不能批准操作, 也不能隐式切换模式
平台或嵌入式宿主未接入专用回调时, 人工审批返回 `approval_required`, 不假装已挂起并可跨消息自动恢复

原生命令:

```text
/approve mode user
/approve mode auto
/approve mode full-access
/approve status
/plan on
/plan off
/goal <目标描述>
```

本地 Chat 允许用户通过真实原生命令切换模式
已获 permissions 插件授权的宿主管理员可以通过平台调度器前置检查; 旧 command_operators 名单不会替代最终插件授权
平台来源还必须获得 `permissions.approval_manage` 宿主管理权限; 系统管理组按 permissions 插件授权范围判定
QQ 群管理员或群主身份本身不授予机器执行权限, 模型和子代理也不能自行提高模式
模式保存于当前会话宿主审批目录, 子代理使用相同共享引擎; 不保存一次性批准
旧版无版本状态, 包括 `auto-agent`, `full` 和操作类别级宽泛规则, 原字节备份为 `permissions.legacy-v1.json` 后迁移为 `user`
旧 `rule/rules` 放行机制及通过 `all` 改模式的行为已移除, 必须明确选择新模式

`/goal` 仍负责持续目标注入, 不授予工具执行权限
`/plan` 的文件写入限制不影响 memory 插件的元信息管理

## 工作区与免审批语义

插件不再提供独立 sandbox 工具 (与 shell / 文件工具重复, 已移除)。平台运行时注入会话私有 sandbox; Chat 项目会话可以操作外部工作区, 但插件缓存和沙箱仍属于当前会话。

文件/shell 工具在调用时优先读取宿主注入的 `plugin_host.environment_snapshot().workspace_root`; 未注入时使用安装期保存在工具实例上的 `workspace_root`, 再回落项目根。其他会话的安装或空配置不会修改已有工具的工作区。文件写操作审批后会复核计划模式、工作区和目标路径, 审批期间发生变化则取消执行。

免审批范围:

- 文件和目录只读工具访问工作区内路径
- 文件写工具修改有效沙箱内的非保护路径; 沙箱按宿主环境的 `sandbox_root`、工具实例 `sandbox_root`、固定默认目录依次选取, `/plan on` 仍拒绝所有文件写入

文件保护与免审批共用实际沙箱的选择规则, 包括宿主属性、插件实例配置和固定默认值。工作区与沙箱可以相同或互相包含; 位于系统数据目录时, 只有同时属于工作区和实际沙箱的普通文件获得例外, 不因其祖先是系统 `.satrap` 而误拦截。沙箱内 `.env`、`.git`、`.satrap`、`node_modules` 和额外保护目录仍拒绝, 其余运行数据不被放行。

以下情况需要审批或直接拒绝:

- user/auto 下沙箱外文件修改和所有 Shell 命令进入对应审批
- 环境修改类命令 (pip install 等)
- 黑名单命令直接拒绝
- user/auto 的文件工具拒绝工作区外路径; full-access 可访问显式外部路径, 仍遵守文件硬保护

`ask_user` 工具建议模型提供 2-3 个推荐选项 (options 参数, 编号展示), 用户可输入序号选择。执行本机程序走 `shell`, 文件读写走文件工具; 已授权 Shell 仍具有宿主进程的实际权限。`code_sandbox` 由 base_take 提供, 继续使用独立 Python worker, 库白名单和网络能力限制, 不受这里的三档模式控制。

## 数据目录

目标命令和目标注入处理器共用 coding 数据根。宿主 session_root/cache/satrap_coding 优先, 否则使用插件的 data_root, 再按会话数据库目录推导。coding 目录只持有 goal.json, 审批模式和日志由宿主统一维护, 默认位于 session_root/cache/permissions。

旧 permissions.json 和 approval_log.jsonl 在目标不存在时复制到宿主目录, 原文件保留。显式配置旧数据根时继续识别该目录; 新配置优先。一次性操作批准不会持久化。

## 卸载与隔离

`uninstall_plugin` 回收全部工具 / 命令 / 技能 / 处理器并调用插件清理回调, 重置 coding 内存状态 (计划模式 / 注入缓存), 保留宿主审批模式, 不遗留孤儿; 目标等数据文件保留, 重装后数据仍在。插件级共享状态按会话隔离 (state.py), 同一会话的工具、命令、处理器共享同一份宿主审批引擎和插件目标状态。安装失败时回滚已注册能力与 sys.path, 并调用清理回调释放已构建的共享状态; 重复安装已安装插件只报错, 不清除其正常状态。

## 插件配置

meta.yaml 声明 `config_schema`, 支持以下配置项 (全局默认 + 按会话覆盖两级):

| 配置键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| workspace_root | path | 项目根 | 文件工具白名单根目录 |
| data_root | path | 会话缓存 | 目标数据根, 选择规则见“数据目录” |
| sandbox_root | path | 项目根/.satrap/sandbox | 文件免审批目录; 宿主会话路径优先, 内部敏感路径和计划模式仍受保护 |
| shell_timeout | number | 120 | 1-3600 的整数秒; 按工具实例保存; 模型调用可省略 timeout, 单次调用可覆盖; 工厂拒绝超出范围或非整数的生效值 |
| subagent_max_concurrency | number | 3 | 1-32 的整数, 异步会话的前台和后台子代理共用, 安装插件时生效 |
| subagent_explore_model | llm | 父会话模型 | 只读探索角色的命名模型配置 |
| subagent_worker_model | llm | 父会话模型 | 普通执行角色的命名模型配置 |
| subagent_advance_worker_model | llm | - | 高级执行角色的命名模型配置 |
| subagent_advance_worker_enabled | boolean | false | 已选定高级模型时, 向主 Agent 暴露高级执行角色 |
| protected_dirs | string | - | 额外保护目录名 (逗号分隔, 忽略大小写); 按工具实例保存, 空配置仅保留内置保护 |
| allowed_env_vars | string | - | Shell 子进程显式放行的环境变量名 (逗号分隔); 其他密钥类变量默认剥离 |

安装时经 `install_plugin(path, config={...})` 传入会话级覆盖; 全局默认存于 `.satrap/config/plugins/satrap_coding.json`。配置在安装时解析, 不支持原地改绑数据根; 更改配置须卸载后重装, 防止已有工具、命令和处理器指向不同状态。卸载不搬迁或删除持久文件。
