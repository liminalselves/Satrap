# chat_quota 插件

`chat_quota` 是面向 Satrap Chat 会话的额度使用限额插件, 用于在发送消息前检查当前模型所关联的限额池与分组用量, 超限时阻止继续发送, 并在 Chat 对话栏与设置面板实时展示额度状态与快捷调整入口.

## 核心特性

1. **零热路径 Hook 侵入**: 仅使用标准 `SessionHandler.before_user_send` 在发送前拦截 (`HandlerResult.reject(...)`); 对话过程中多轮工具调用、子代理与上下文压缩消耗统一直接汇总自宿主 `Telemetry` (含持久化桶、边缘记录与内存待写队列), 不向 `LLMCall` / `Workflow` 注入运行时 Hook.
2. **四维精确计费**:
   - 非缓存输入 (`uncached_input_tokens`)
   - 缓存读取 (`cache_read_tokens`)
   - 缓存写入 (`cache_write_tokens`)
   - 输出 (`output_tokens`)
   - 计算公式: `(uncached_input * input + cache_read * cache_read + cache_write * cache_write + output * output) / price_unit_tokens`
3. **三类池化策略与 AND 语义**:
   - **先独立后共享 (`isolated_first`, 独立策略条目默认)**: 优先扣除模型自身的独立池额度; 独立池用尽且全局共享池启用时, 超出部分自动结转至共享池继续消耗; 仅当独立池与共享池均耗尽时阻止发送.
   - **仅独立池 (`isolated`)**: 严格隔离在模型自身独立池内, 不占用也不溢出到共享池, 用尽即阻止.
   - **共享池 (`shared`, 未在独立策略列出的模型默认)**: 直接消耗全局共享池 (`shared_pool`) 额度.
   - **多分组限额 (`groups`)**: 同一模型可加入任意多个分组. 分组层严格采用 **AND (与)** 语义 —— 模型所属的任意分组一旦用尽 (`used >= effective_limit`), 即便池仍有余量也会阻止本次发送.
4. **四周期独立开关叠加（`hours_limit` / `day_limit` / `week_limit` / `month_limit`, 与 AND 匹配）**: 共享池、各独立模型策略以及多分组均固定拆分为「滚动小时 / 自然日 / 自然周 / 自然月」四组独立开关与上限配置（结构上避免重复添加同周期规则）。可同时开启多项（例如同时启用日限额 `$10`、周限额 `$25` 与 5 小时限额 `$5`），任一已启用规则到达上限即视为耗尽。
5. **极简前台展示 (`frontend` 扩展)**:
   - 在输入栏模型标签旁以紧凑环形进度圈实时展示当前生效的主限额占比 (已在前台展示的插件不再重复渲染到 `v` 折叠菜单中);
   - 点击环形圈展开浮层后, 直接展示所有已配置额度池与分组的横向进度条 (`all_scopes`); 策略修改、拦截开关与窗口调节集中于插件设置与管理端「运行状态」标签页.

## 启用与配置

在 Chat 设置「插件」页或管理端「插件详情 -> 全局参数」启用 `chat_quota` 后, 可调整以下主要配置:

- **通用设置**: `enabled_enforce` (是否拦截)、`currency_symbol` (货币符号)、`price_unit_tokens` (单价基数, 默认 1M)、`timezone` (默认 `Asia/Shanghai`).
- **定价配置**:
  - `default_pricing`: 未配置独立单价时的兜底四维单价.
  - `model_pricing`: 按逻辑模型 (`llm`) 单独配置的四维单价列表, 支持从现有 LLM 目录一键同步补齐.
- **限额策略**:
  - `shared_pool`: 启用开关、周期类型/长度及基础额度 (`limit = 0` 表示零额度拦截).
  - `model_policies`: 按模型指定 `isolated_first` / `isolated` / `shared` 策略及独立窗口上限.
  - `groups`: 定义多分组及其包含的逻辑模型列表 (`llms`) 与窗口上限.

> **遥测依赖说明**: `chat_quota` 的消费统计完全依赖宿主使用量遥测 (`Telemetry`). 若全局关闭了使用量统计, 插件会展示"遥测未启用"告警且按 `0` 消耗处理, 不会错误拦截正常对话.
> **热重载**: 插件声明了 `reload_mode: hot`, 修改全局参数或通过前端快捷动作切换池策略后会热同步至活动 Chat 会话, 无需重建会话.
