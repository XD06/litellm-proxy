# LiteLLM Proxy 功能特性全景文档

> 本文档全面、详细地记录 LiteLLM Proxy 的所有功能特性、能力边界和技术特点。
> 更新日期：2026-07-04

---

## 目录

- [1. 项目定位](#1-项目定位)
- [2. 三格式互转引擎](#2-三格式互转引擎)
- [3. 智能路由系统](#3-智能路由系统)
- [4. 故障转移与冷却策略](#4-故障转移与冷却策略)
- [5. 流式处理能力](#5-流式处理能力)
- [6. 非流式处理能力](#6-非流式处理能力)
- [7. 模型管理系统](#7-模型管理系统)
- [8. 配置系统](#8-配置系统)
- [9. 可观测性系统](#9-可观测性系统)
- [10. Web 控制台](#10-web-控制台)
- [11. Admin API](#11-admin-api)
- [12. 安全特性](#12-安全特性)
- [13. 并发安全与运行时一致性](#13-并发安全与运行时一致性)
- [14. 部署能力](#14-部署能力)
- [15. 零配置模式](#15-零配置模式)
- [16. 兼容性能力](#16-兼容性能力)
- [17. 测试体系](#17-测试体系)
- [18. 已知限制](#18-已知限制)

---

## 1. 项目定位

LiteLLM Proxy 是一个基于 Python 的**格式感知 LLM API 代理**，位于 LLM 客户端和多个上游 LLM 供应商之间。

### 核心价值

| 价值 | 说明 |
|---|---|
| 一个端点，多个供应商 | 客户端只需访问一个 URL，代理自动路由到最佳供应商 |
| 格式自由 | 用 Anthropic 格式请求一个只支持 OpenAI 格式的供应商，反之亦然 |
| 弹性容错 | 跨供应商和密钥的自动故障转移，配合冷却策略 |
| 可观测性 | 完整请求历史、逐次尝试追踪、费用估算 |
| 零重启配置 | 控制台编辑直接写入运行时覆盖层，`config.json` 永不被修改 |

---

## 2. 三格式互转引擎

### 2.1 支持的 API 格式

| 格式 | 标识 | 客户端端点 | 典型客户端 |
|---|---|---|---|
| OpenAI Chat Completions | `chat_completions` | `POST /v1/chat/completions` | OpenAI SDK、Cherry Studio |
| OpenAI Responses | `responses` | `POST /v1/responses`、`POST /openai/v1/responses` | OpenAI SDK (Responses API) |
| Anthropic Messages | `anthropic_messages` | `POST /anthropic/v1/messages`、`POST /v1/messages` | Claude Code、Anthropic SDK |

### 2.2 转换矩阵

代理支持任意两种格式之间的**双向转换**，共 6 条跨格式转换路径：

| 客户端格式 → 上游格式 | 流式 | 非流式 |
|---|:---:|:---:|
| Chat ↔ Responses | ✅ | ✅ |
| Chat ↔ Anthropic | ✅ | ✅ |
| Responses ↔ Anthropic | ✅ | ✅ |
| Chat → Chat（同格式直通） | ✅ | ✅ |
| Responses → Responses（同格式直通） | ✅ | ✅ |
| Anthropic → Anthropic（同格式直通） | ✅ | ✅ |

### 2.3 转换覆盖的内容

- **文本增量**：逐 chunk 文本流转换
- **推理/思考块**：`reasoning_content`（Chat）、`thinking` / `thinking_delta`（Anthropic）、`reasoning_summary_text`（Responses）之间的互转
- **工具调用**：`tool_calls`（Chat）、`tool_use`（Anthropic）、`function_call`（Responses）之间的互转
- **工具结果**：`tool` 角色消息（Chat）、`tool_result`（Anthropic）、`function_call_output`（Responses）之间的互转
- **使用量统计**：跨格式的 token 用量归一化

### 2.4 同格式直通优化

当客户端格式与上游格式相同时，代理跳过 JSON 转换：
- **流式**：`relay_sse_stream()` 逐行转发原始 SSE 字节，可选扫描 usage
- **非流式**：解析校验后转发上游原始 JSON（`validated` 模式），或重新序列化（`safe` 模式）

---

## 3. 智能路由系统

### 3.1 五种路由模式

| 模式 | 标识 | 行为 | 适用场景 |
|---|---|---|---|
| 优先级故障转移 | `priority_failover` | 按 priority 排序供应商，出错时故障转移 | **默认**，保护上游缓存命中、固定主供应商 |
| 轮询 | `round_robin` | 供应商之间公平轮询 | 主动均衡多供应商流量 |
| 加权轮询 | `weighted_rr` | 按 weight 权重轮询 | 按比例分摊流量 |
| 随机 | `random` | 同一请求内顺序稳定的随机 | 临时打散 |
| 自动 | `auto` | 基于健康分数动态调整优先级（每 15 秒） | 自适应场景 |

### 3.2 模型级路由

支持为每个 canonical model 配置专用路由：

```jsonc
"routes": {
  "deepseek-v4-flash": {
    "providers": [
      { "name": "opencode", "weight": 1, "priority": 100 },
      { "name": "deepseek", "weight": 1, "priority": 90 }
    ],
    "provider_select": "priority_failover"  // 可覆盖全局策略
  }
}
```

- 未在 `routes` 中配置的模型使用 `routing.default_provider_pool`
- route 中的 `priority` 覆盖 provider 自身的 `priority`
- `weight` 仅在 `weighted_rr` 模式下生效

### 3.3 格式感知路由

路由器的格式偏好由 `routing.format_preference` 控制，默认为 `priority_first`：
1. **priority_first（默认）**：供应商 `priority` 决定全局顺序；同格式（native）仅在相同优先级时作为 tie-breaker 优先于跨格式（fallback）供应商
2. **native_first（传统模式）**：所有 native 供应商排在所有 fallback 供应商之前，不受 priority 影响
3. 可通过 `models.routes.{model}.format_preference` 为单个模型覆盖全局策略
4. 避免在同一请求中重试相同的 `provider + key_index + upstream_format` 组合

### 3.4 模型能力过滤

- 基于 `provider_model_capabilities` 快照过滤不支持目标模型的供应商
- 安全归一化：大小写、vendor 前缀（`vendor/model`）、空格/下划线自动合并
- 手工 `provider_model_map` 优先级最高，覆盖自动发现
- `assume_supports_unknown_models` 控制未发现能力时的容错行为

### 3.5 健康分数系统

`auto` 模式下，后台每 15 秒计算一次供应商健康分数：
- 综合成功率、延迟、错误类型权重
- 动态调整供应商优先级
- 健康分数影响 `priority_failover` 中的排序

### 3.6 空闲健康检测

代理空闲时会运行轻量级 provider 探测，用来在下一次真实请求到来前发现不可用 key/provider。它只在 `priority_failover` 和 `auto` 模式下启用，因为这两种模式有明确的优先级顺序。

#### 自适应探测频率（Adaptive Cadence）

探测间隔根据距离上一次真实请求的时间动态调整，越空闲探测越少：

| 层级 (tier) | 空闲时间 | 探测间隔 | 说明 |
|---|---|---|---|
| `cold_start` | 从未完成过请求 | 45s | 冷启动，首次探测延迟 |
| `recent` | < 2 分钟 | 30s | 刚有请求，高频探测 |
| `medium` | 2 - 10 分钟 | 60s | 中等空闲，降低频率 |
| `long` | 10 - 30 分钟 | 5 分钟 | 长时间空闲，大幅降频 |
| `deep` | 30 分钟以上 | 3 - 6 小时（随机） | 深度空闲，极低频探测 |

一旦有新请求完成，空闲计时器重置，立刻回到 `recent` 层级恢复高频探测。长时间睡眠使用分块（chunked sleep，≤30s）以便在新请求到达时提前唤醒。

#### 行为要点

- 仅在没有 in-flight 请求时运行，避免和真实流量争抢。
- 按当前路由优先级探测 provider，并在首个健康 provider 成功后停止本轮。
- 探测请求使用最小 payload：空消息、`max_tokens: 1`、`temperature: 0`、非流式，最大限度减少 token 消耗和延迟。
- **探测模型选择**（优先级从高到低）：
  1. `recent_success` — 该 provider 最近一次真实请求成功使用的 **upstream 模型名**，但会先验证该模型在当前配置中是否仍被支持（检查 `provider_model_map`、`canonical_map`、`static_models`、`routes` 的键和值）。不支持则自动回退。
  2. `capability` — 从已发现的 provider 模型能力快照中选第一个模型。
  3. `manual_map` — 从 `provider_model_map` 配置中选第一个模型。
  4. `static` — 从 `static_models` 列表中选第一个模型。
  5. `route` / `route_fallback` — 从路由配置中选模型。
- 探测事件不会进入普通 Requests 历史，不会增加请求数、成功率、Token 或费用统计。
- 探测事件会出现在 Provider 维度：provider 卡片显示最近一次探测摘要，provider 抽屉显示 `Background health probes` 事件列表。
- 如果 fallback 模型探测返回普通 `client_error`（非 401/403/402/429/5xx），默认只记录为 `observed_only`，不直接 cooldown，避免因错误探测模型误伤 provider/key。

#### 前端可视化

- Provider Drawer 中的探测列表标题下方显示实时 `idle_state` 状态条（当前 tier、cadence、idle duration）。
- 每条探测记录显示 `idle_tier` 标签（如 recent、long）和下次探测时间提示（如 `→ 5m`）。
- 每条探测记录显示具体时间戳（格式 `MM/DD HH:MM`，悬停显示完整时间）。
- `/admin/metrics` API 返回实时的 `idle_state` 字段，包含 `tier`、`next_probe_in_s`、`last_request_finished_at`、`idle_seconds`。

#### 配置热加载期间的线程安全

配置热加载（`_apply_runtime_config`）会创建新的 `ProxyObservability` 实例。为确保 `_last_request_finished_at` 不丢失：

1. `migrate_counters_from` 迁移旧 observability 的 `_last_request_finished_at` 标量值。
2. 旧 observability 设置 `_migrated_to` 转发引用，in-flight 请求在旧 observability 上调用 `record_request_end` 时，时间戳同步传播到新实例。
3. `last_request_finished_at()` 在标量值为 0.0 时，从 `_recent` 队列的最新条目读取 `finished_at` 作为 fallback（`_recent` 是共享引用，始终包含最新数据）。

---

## 4. 故障转移与冷却策略

### 4.1 错误分类

| 错误类型 | 触发条件 | 默认冷却范围 | 默认冷却时间 | 是否禁用密钥 |
|---|---|---|---|:---:|
| `key_invalid` | HTTP 401/403 | key | 3600s | ✅ |
| `rate_limited` | HTTP 429 | key | 30s | ❌ |
| `quota_or_balance` | HTTP 402 | key | 3600s | ❌ |
| `server_error` | HTTP 5xx | key | 10s | ❌ |
| `network_error` | 超时/断开/连接失败 | key | 10s | ❌ |
| `provider_compat` | 格式不兼容 | 无 | 0s | ❌ |
| `empty_visible_output` | 200 但无可视输出 | 无 | 0s | ❌ |
| `client_error` | HTTP 4xx（非上述） | key | 10s | ❌ |

后台空闲健康检测复用同一套错误分类和失败策略，但 `client_error` 有额外保护：当探测模型不是来自该 provider 的最近成功真实请求时，4xx client error 只作为观察事件记录，不会直接触发 key/provider cooldown。探测模型选择会验证供应商是否实际支持该模型（参见 §3.6），避免使用过时或自定义模型名导致 404 误报。

### 4.2 可配置失败策略

每种错误类型的冷却行为均可通过 `retry.failure_policies` 自定义：

```jsonc
"failure_policies": {
  "network_error": {
    "cooldown_scope": "key",  // none | key | key_provider（代码内置默认只冷却 key）
    "cooldown_s": 10,
    "provider_cooldown_s": 0,
    "disables_key": false
  }
}
```

### 4.3 重试机制

- **总尝试次数上限**：`routing.max_attempts`（默认 6），跨供应商+密钥的总和
- **仅响应头前重试**：一旦向客户端发送任何字节（SSE headers），不再透明重试
- **候选去重**：同一 `provider + key_index + upstream_format` 不会在同一请求中重试
- **Retry-After 尊重**：429 响应的 `Retry-After` 头优先于配置冷却时间
- **密钥失效梯子**：同一密钥连续失败时，冷却时间按 `key_failure_ladder_s` 递增（默认 `[10, 60, 3600]`）
- **跳过冷却（`providers.{name}.skip_cooldown`）**：开启后该供应商及其密钥的失败**不写入冷却、也不触发阶梯禁用**，下次请求仍按 `priority` 正常参与排序；失败计数、健康分与审计照常记录（`state_action.action` 为 `observed` 而非 `cooldown`）。凭证失效（`401`/`402`）不受影响，仍走 `credential_failure_ladder_s` 并在超出阶梯后禁用该 key。控制台路径：供应商 → 配置 → 高级行为 → 跳过冷却。

### 4.4 同密钥瞬时重试

对于瞬时错误（如 429、网络超时），支持同一密钥内重试，无需切换供应商：
- 由 `retry.same_key_retries`（默认 1）控制
- 适用于流式和非流式路径
- 重试不消耗 `max_attempts` 配额

### 4.5 工具选择自动降级

当上游返回 `tool_choice` 不支持的错误（HTTP 400/404）时：
1. 自动将 `tool_choice` 降级为 `auto`
2. 记录 `provider_compat` / `tool_choice_auto_retry`
3. 使用同一供应商+密钥重试
4. 不冷却密钥

### 4.6 空输出检测与重试

当上游返回 HTTP 200 但转换后无可视文本输出（如只有 `reasoning_content` 但 `content` 为空，且 `finish_reason=length`）时：
1. 记录 `empty_visible_output`（不冷却密钥）
2. 自动切换到下一个供应商重试
3. 避免将"推理截断但无可见回答"的响应当作成功返回给客户端

---

## 5. 流式处理能力

### 5.1 SSE 流式转换

6 个流式转换器覆盖全部跨格式路径：

| 转换器 | 客户端格式 | 上游格式 |
|---|---|---|
| `stream_openai_sse_to_anthropic` | Anthropic | Chat |
| `stream_openai_sse_to_responses` | Responses | Chat |
| `stream_anthropic_sse_to_openai_chat` | Chat | Anthropic |
| `stream_anthropic_sse_to_responses` | Responses | Anthropic |
| `stream_responses_sse_to_openai_chat` | Chat | Responses |
| `stream_responses_sse_to_anthropic` | Anthropic | Responses |

### 5.2 流式直通

`relay_sse_stream()` 用于同格式流式请求：
- 逐行转发原始 SSE 字节
- 可选扫描 usage 数据（`native_stream_usage: full`）或跳过解析（`off`）
- 首字节后切换读取超时（从 `first_token_timeout_s` 到 `read_timeout_s`）

### 5.3 流式预取

`prefetch_initial_stream_lines()` 在发送客户端响应头之前预读上游首条 SSE data 事件：
- 用于 `safe` 模式下验证上游连通性
- 支持保留 prelude 行（注释、空行）用于回放
- 可配置最大 prelude 行数和字节数上限
- 超时或超限时关闭上游连接，可在响应头前切换供应商

### 5.4 流式配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `routing.native_stream_mode` | `guarded` | 同格式流式：`safe`（等首事件）或 `guarded`（立即发头） |
| `routing.first_token_timeout_s` | 30 | 首个可输出事件的超时秒数 |
| `routing.read_timeout_s` | 120 | 流式读取超时秒数 |
| `routing.stream_flush_interval_ms` | 0 | SSE 刷新间隔（0=每 delta 刷新） |
| `routing.stream_flush_bytes` | 0 | SSE 刷新字节阈值（0=禁用） |
| `routing.stream_prefetch_max_lines` | 128 | 预取最大 prelude 行数 |
| `routing.stream_prefetch_max_bytes` | 65536 | 预取最大 prelude 字节数 |
| `observability.native_stream_usage` | `full` | 同格式直通 usage 扫描模式 |

### 5.5 客户端断连处理

- `BrokenPipeError`、`ConnectionResetError`、`ConnectionAbortedError` 记录为 499
- Windows 特有的 `OSError`（winerror 10053/10054/10058）也识别为客户端断连
- 客户端断连不触发供应商冷却
- 响应头已发送后的流式中断发送格式适当的终止事件

### 5.6 流式错误优雅关闭

所有 6 个流式适配器在错误处理中：
- 发送格式适当的终止事件（`[DONE]`、`message_stop`、`response.failed`）
- 客户端已断连时静默处理
- 返回 `None` 信号失败，不抛出二次异常

---

## 6. 非流式处理能力

### 6.1 非流式转换

`protocol_adapters.py` 实现完整的请求/响应双向转换：
- 请求转换：客户端格式 → 上游格式
- 响应转换：上游格式 → 客户端格式
- 覆盖文本、推理、工具调用、工具结果

### 6.2 非流式配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `routing.native_nonstream_mode` | `validated` | 同格式非流式：`safe`（重序列化）或 `validated`（转发原始 bytes） |

### 6.3 空输出检测

非流式响应转换后检测：
- Chat：`choices[].message.content` 为空且无 `tool_calls`
- Anthropic：`content[]` 中无 `text` 或 `tool_use` 类型的 block
- Responses：`output[]` 中无文本内容

检测到空输出时自动切换供应商重试。

---

## 7. 模型管理系统

### 7.1 模型映射层级

```
客户端模型名
  ↓ client_model_map（全局别名映射，可用 disable_client_model_map 关闭）
canonical model
  ↓ provider_model_variants（1 对多候选 + priority，遮蔽其余来源）
  ↓ provider_model_map（per-provider 手工重命名，1 对 1）
  ↓ 自动发现映射（canonical_map primary + 同 canonical 的 variant_map 副本）
上游实际模型 ID
```

- `disable_client_model_map`：禁用客户端别名映射，原样传递
- `client_model_map`：全局别名映射
- `provider_model_variants`：per-provider 的 1 对多候选列表，**解析优先级最高**，命中即可遮蔽 `provider_model_map` 与自动发现映射
- `provider_model_map`：per-provider 的手工 1 对 1 重命名，优先级高于自动发现、低于变体组
- 完整解析顺序（6 级）与"变体组存在时 provider 级 canonical_map 不进候选"的不对称行为见 [docs/MODEL_ROUTING_LIFECYCLE.md](MODEL_ROUTING_LIFECYCLE.md)

### 7.2 模型发现

- **后台异步发现**：`model_discovery_queue.py` 在独立守护线程中逐个拉取每个启用供应商的 `/v1/models`
- **TTL 缓存**：成功的快照有 TTL，失败的供应商在慢节奏上重试
- **安全归一化**：大小写、vendor 前缀、空格/下划线自动合并
- **手工映射覆盖**：手工 `provider_model_map` 优先于自动发现

### 7.3 模型列表端点

`GET /v1/models` 支持两种策略：

| 策略 | 说明 |
|---|---|
| `first_healthy_provider` | 返回首个健康供应商的模型快照（默认） |
| `union` | 返回所有启用供应商的模型并集 |

- 只读取本地快照，不临时请求上游
- 快照随运行时状态保存，重启后立即可用
- 客户端虚拟密钥带 `models` 白名单时，响应只保留白名单内的 id（`first_id` / `last_id` 同步刷新）；管理员密钥直连、未签发密钥的开放模式与 `models="*"` 仍返回完整目录，见 [docs/API_REFERENCE.md](API_REFERENCE.md) §1.4
- 白名单条目写成 `供应商:模型`（设置页弹窗每个独立勾选写入）时，该模型被严格限定到该供应商：路由在产出候选前剔除其它供应商，该供应商不可用时直接返回 503 `no_eligible_candidate`，**不再跨供应商故障转移**；纯模型名条目仍表示任意供应商。弹窗内每个 `(供应商, 模型)` 复选框相互独立，不联动同名模型；搜索模型 id 后「全选」只选中当前可见项，用于一次允许多供应商的同名模型。见 [docs/API_REFERENCE.md](API_REFERENCE.md) §2.7
- 候选 id 由 5 类来源合并去重：自动发现的 canonical、`provider_model_map` 键、`provider_model_variants` 键、`static_models`、`models.routes` 键，外加全局 `client_model_map` 键（`model_registry._configured_model_ids`）；详见 [docs/MODEL_ROUTING_LIFECYCLE.md](MODEL_ROUTING_LIFECYCLE.md) 的"变体组的不对称语义与客户端可见性"
- 变体组的键即客户端模型 id：组内至少一条 raw 非空、且该键本身未被 `provider_model_disabled` 命中才出现；禁用该键 = 整组消失，禁用某个 raw 只剔除该候选

### 7.4 模型摘要预取

启动时后台预取模型摘要信息（如 context window 大小、定价等），用于控制台展示。

---

## 8. 配置系统

### 8.1 三层配置优先级

```
config.json（基础配置） → runtime_config.json（运行时覆盖） → 环境变量
```

- `config.json`：启动时读取一次，**永不写入**
- `runtime_config.json`：控制台/Admin API 写入的覆盖层
- 环境变量：最高优先级，覆盖一切

### 8.2 Tombstone 删除机制

通过控制台删除配置项时：
1. 覆盖层存储 `null` 墓碑标记
2. 合并时 `null` 值移除对应的基础配置项
3. 基础配置项也被移除时，墓碑自动修剪

### 8.3 RLock 序列化提交

所有配置变更通过 `_locked_overlay()` 在可重入锁下完成：
1. 深拷贝当前覆盖层
2. 修改副本
3. 修剪墓碑
4. 原子写入文件（temp file + `os.replace`）
5. 交换覆盖层引用
6. 重新合并生成最终配置

### 8.4 环境变量

| 变量 | 作用 |
|---|---|
| `PROXY_CONFIG_PATH` | 基础配置路径 |
| `PROXY_RUNTIME_CONFIG_PATH` | 运行时覆盖路径 |
| `PROXY_PORT` | 覆盖 `server.port` |
| `PROXY_MAX_WORKERS` | 覆盖 `server.max_workers` |
| `PROXY_LOG_DIR` | 覆盖日志目录 |
| `PROXY_ADMIN_KEY` | 覆盖管理员密钥 |
| `PROXY_PROVIDER_KEYS__name` | 覆盖单个供应商密钥（JSON 数组） |
| `OPENAI_API_KEY` | 零配置自动检测 |
| `ANTHROPIC_API_KEY` | 零配置自动检测 |
| `DEEPSEEK_API_KEY` | 零配置自动检测 |
| `GROQ_API_KEY` / `OPENROUTER_API_KEY` | 零配置自动检测 |
| `MISTRAL_API_KEY` / `TOGETHER_AI_API_KEY` / `FIREWORKS_API_KEY` | 零配置自动检测 |
| `PERPLEXITY_API_KEY` / `XAI_API_KEY` | 零配置自动检测 |
| `SILICONFLOW_API_KEY` / `MOONSHOT_API_KEY` / `ZHIPUAI_API_KEY` | 零配置自动检测 |
| `DASHSCOPE_API_KEY` / `VOLC_API_KEY` | 零配置自动检测 |

> 完整零配置预置列表见 [§15 零配置模式](#15-零配置模式)。

### 8.5 CLI 参数

```bash
litellm-proxy                              # 使用默认配置启动
litellm-proxy --init                       # 从模板创建 config.json
litellm-proxy --config my.json --port 8080 # 自定义配置和端口
litellm-proxy --host 0.0.0.0 --port 8080   # 自定义绑定地址和端口
```

### 8.6 供应商代理链

代理 URL 优先级：`key.proxy → provider.proxy → 全局 proxy → 直连`

支持两种写法：
- 简单：`"proxy": "http://127.0.0.1:10808"`
- 完整：`"proxy": {"http": "...", "https": "..."}`

---

## 9. 可观测性系统

### 9.1 请求历史

- **SQLite 持久化**：WAL 模式，`synchronous=NORMAL`
- **异步写入**：后台单线程写入队列，不阻塞请求线程
- **有界队列**：默认 1000 条，满时丢弃历史记录但不阻塞请求
- **保留期修剪**：默认 30 天自动清理
- **重启恢复**：从 SQLite 重建内存计数器

### 9.2 逐次尝试追踪

每个请求记录完整的 attempt 链路：
- 供应商名称、密钥（脱敏）、上游格式
- HTTP 状态码、错误类型、错误摘要
- 首字节延迟、总延迟
- 路由解释（为什么选了这些供应商）

### 9.3 指标系统

- 实时活跃请求追踪
- Per-provider/per-key 成功/失败计数
- 首字节延迟分布
- 供应商活动事件流
- 后台健康检测事件流（独立于普通请求历史）
- Token 用量和费用估算

### 9.4 费用估算

- 支持 per-provider 和 per-model 的定价配置
- 单位：USD / 1M tokens
- 跨格式的 token 用量归一化
- 控制台实时显示费用

### 9.5 诊断日志

- JSONL 格式，stdlib 无额外依赖
- 记录错误分类、上游错误摘要、脱敏密钥
- 区分上游 HTTP 错误、格式兼容重试、请求转换错误、网络传输错误、代理内部异常
- **不记录**请求正文、响应正文或完整 API 密钥

### 9.6 审计日志

- JSONL 格式
- 记录所有 Admin API 变更操作
- 敏感字段自动脱敏（`key`、`keys`、`api_key`、`authorization`、`admin_key`、`bearer`、`sk-*` 前缀）
- 最多保留 1000 条（可配置）

---

## 10. Web 控制台

### 10.1 功能概览

| 功能 | 说明 |
|---|---|
| 供应商健康 | 实时健康卡片、调用条形图、冷却状态、后台健康检测原因 |
| 供应商管理 | 添加/编辑供应商、密钥、代理设置、上游格式；筛选工具条：搜索框内嵌清除按钮（有内容才出现）、格式/状态/密钥筛选、卡片与表格切换 |
| 路由配置 | 编辑路由模式、重试策略、失败策略、模型路由 |
| 请求历史 | 逐次尝试追踪、延迟分解、Token 用量、费用估算 |
| 用量统计 | 时序趋势与分组明细（Token/成本/请求数/TTFT），24h/7d/30d/90d/1年/全部/自定义时间范围与模型/供应商/格式筛选 |
| 模型数据 | 客户端模型维度的用量聚合与明细抽屉，与用量统计**共用同一排**时间范围与筛选控件（区间与过滤口径完全一致） |
| Playground | 内置 API 测试器，支持三种格式，SSE 流式 |
| 运行时覆盖 | 导出、验证或清除运行时覆盖配置 |
| 审计日志 | 管理员操作记录，敏感字段自动脱敏 |
| 模型定价 | 基于 Artificial Analysis 数据的模型定价查询 |
| 模型目录 | 供应商抽屉的模型目录：变体组 / 静态声明 / 重命名映射 / 上游发现四源合一，铅笔按类型分流到对应编辑器；头部可在紧凑网格与详细列表间切换 |

### 10.2 技术栈

- 原生 JS + Vite 构建
- morphdom 进行高效 DOM diff
- i18n 国际化支持
- 无前端框架依赖

### 10.3 Playground

- 支持 Chat Completions、Responses、Anthropic Messages 三种格式
- SSE 流式实时显示
- 模型选择器（搜索/过滤）
- 路由追踪条（显示供应商、密钥、格式、模型、尝试次数、延迟、Token 用量）
- 后端注入 `X-Route-*` 响应头

### 10.4 安全特性

- 登录门控：验证管理员密钥后才渲染控制台
- 密钥错误不短暂暴露应用界面
- `admin_key` 登录后通过 `history.replaceState` 从 URL 移除
- 刷新时显示中性检查状态而非登录表单

### 10.5 供应商抽屉 · 模型目录与变体组

供应商抽屉"模型"页签的目录不是"上游发现列表"，而是**四源合一**（前端纯函数 `planCatalogEntries`）：变体组（`provider_model_variants` 的键）→ 静态声明（`static_models`）→ 重命名映射（`provider_model_map` 的键）→ 上游发现（canonical）。同一个 id 命中多个来源时合并为一行，并保留全部来源标记（`refs`）；排序固定为 变体组 → 静态 → 其余（同组内稳定）。

* **行样式**：变体组紫色点 + 「变体 N」徽标 + 生效链悬浮提示（`raw (priority) → ...`）；静态声明琥珀色「静态」角标；重命名映射蓝色；禁用灰。
* **双视图（紧凑网格 / 详细列表）**：目录头部"显示 N 个"旁的分段切换（网格 / 列表图标按钮 + tooltip，`role="group"` / `aria-pressed`）在密集 chip 网格与明细行之间切换——明细行**复用小目录的行组件**（状态点 / 模型 id / 上游 raw 与来源 / 状态徽标 / 映射 + 启停图标操作），两种视图共用同一份 data 属性，行内开关与批量启停无需分别接线。默认 `auto`＝过滤后超过 24 个模型用网格、否则用行；显式选择存 `localStorage.proxyConsoleProviderModelsView` 并对所有供应商生效。大目录的列表与网格共用同一滚动容器高度（切换时抽屉不跳动），列表按 `PROVIDER_MODEL_LIST_LIMIT`（200 行）截断并提示剩余数量，越界行由 `content-visibility` 跳过布局/绘制。
* **行级开关**：写 canonical 到 `provider_model_disabled`；对变体组是**整组开关**（禁用后该 id 从 `/v1/models` 消失），组内单个 raw 的禁用状态只读展示。
* **铅笔按类型分流**：变体组 → 变体组编辑器（改 canonical 键名、增删改上游成员与 `priority`）；静态声明 → 静态模型编辑器（改 ID 或移除）；重命名映射 / 上游发现 → 映射弹窗。三个编辑器顶部一律标注当前类型与"保存会做什么"，被更高优先级来源覆盖时给出警告。
* **写入口径与 API 一致**：变体组改键名是两次 PATCH（先写新键、再对旧键发空列表，占用冲突先二次确认）；目录侧编辑与抽屉"别名"区块共用同一份写入计划，两处改动相通（端点细节见 [docs/API_REFERENCE.md](API_REFERENCE.md) §2.4）。
* **冲突警告（7 类）**：`variant_shadows_manual_map`（变体组遮蔽手动重命名）、`variant_shadows_discovered`（遮蔽自动发现）、`same_name_static`（与静态声明同名）、`shared_upstream`（多个 id 共用同一上游 raw）、`case_only_duplicate`（仅大小写不同的重复键）、`stale_upstream_disabled`（组内上游已禁用）、`empty_variant_group`（空组，不会出现在 `/v1/models`）。警告只出现在悬浮提示与 `aria-label` 计数里，**不阻塞保存**（后端同样保持"最高优先级生效、永不阻塞"）。
* 设计决策与取舍见 [2026-10-10 变体组进入模型目录设计文档](superpowers/specs/2026-10-10-variant-group-catalog-design.md)。

### 10.6 配置与统计 · 统一工具条与同步 chip

"数据统计"页的两个子视图（使用统计 / 模型数据）共用**同一排工具条**，靠根节点 `data-view` 属性切换：使用统计显示 `.usage-only` 控件、模型数据显示 `.models-only` 控件，两组样式上互斥（`display: none !important`），因此不会再出现"两个视图各有一套范围控件、口径又不一致"的情况。

* **控件分工**：时间范围（24h / 7d / 30d / 90d / 1 年 / 全部 / 自定义）、供应商下拉、客户端格式下拉、自定义日期浮层都在工具条里；搜索、排序、分页留在面板内（避免同页两组范围控件）。范围是**会话内共享**的：两个子视图各自记住自己的选择（`state.modelUsageRange` / `state.usageStatisticsRange`）。
* **后端口径一致**：两个视图的区间与过滤走同一套解析与同义过滤（`provider` = 被该供应商成功服务过），详见 [docs/API_REFERENCE.md](API_REFERENCE.md) §2.6。
* **布局契约（单行优先，装不下整组换行）**：工具条是 `flex-wrap: wrap` 容器，子项一律 `flex: 0 0 auto`（不收缩，避免控件被压成不可用宽度），右侧同步组 `flex: 0 0 auto` + `padding-left`（保证与筛选控件的最小间距，同时不因换行被裁）。**不允许**用 `flex-wrap: nowrap` + 隐藏滚动条的横向溢出省空间——实测 1100px 窗口下溢出 297px，右侧 chip/刷新会被推到容器外，既看不见也滚不到。用 headless Chrome 在真实 viewport 下实测：≥ ~1350px 窗口单行，更窄时右侧同步组整体落到第二行，任何宽度零溢出、右侧控件距右边缘固定 13px。
* **同步 chip 契约**：只显示同步状态文字（数据已完整同步 / 数据不完整）与状态圆点，高度 28px（与刷新按钮同高）、字号 11.5px；**有效数据窗口（"自 N月N日"）只放在 chip 悬浮提示与图表副标题里**——内联进 chip 会让它从 120.5px 涨到 188.1px，把 ~1400px 窗口的单行工具条顶成两行。回归守护见 `dashboard_src/tests/usage-observability.test.mjs`（含"不许 nowrap / 不许横向溢出滚动 / chip 高度与字号 / 不许内联窗口标注"五条反向验证过的断言）。

### 10.7 请求详情 · 结果横幅跳转与返回

请求日志点击单条记录打开的详情抽屉（`#detailDrawer`）顶部是结果横幅，按"状态 / 指标条 / 结论"三级纵向排列。指标条里的**模型 / 最终提供商 / 客户端密钥**三块可点击，直达对应实体：

| 指标块 | 落点 | 实现 |
|---|---|---|
| 模型 | 配置与统计 → 模型数据 → 该模型用量抽屉 | `setView("config")` → `switchConfigTab("models")` → `switchStatisticsView("models")` → `openUsageModelDrawer(model)` |
| 最终提供商 | 提供商页 → 该 provider 抽屉 | `setView("providers")` → `openProviderDrawer(final_provider)` |
| 客户端密钥 | 系统设置 → 密钥 → 该 key 编辑抽屉 | `setView("settings")` → `switchSettingsTab("keys")` → `ensureClientKeysFresh()` → `openKeyDrawer("edit", record)` |

* **交互契约**：有落点的块渲染为真正的 `<button>`（原生 Enter/Space、`focus-visible` 焦点环），`↗` 角标**常驻在标签行内**而非 hover 才出现（悬浮提示不可发现），也**不允许绝对定位覆盖标签**——650px 抽屉下标签只有几个字宽，覆盖式角标会把"最终提供商"截成"最终提供"。值缺失时（模型空 / 无最终提供商 / 无 `client_key_id`）退化为原来的 `<div>`，不产生点了没反应的死按钮。耗时与成本**刻意不可点**（没有唯一落点）。
* **返回入口放在目标抽屉自己头上**：三个目标抽屉打开时都会关闭请求抽屉，因此 `providerDrawer` / `modelDrawer` / `keyDrawer` 头部各有一个默认隐藏的「返回请求」按钮，点击关闭当前抽屉 → 回到请求日志 → 重开原请求。返回目标存在抽屉的 `dataset.returnRequest`，**打开抽屉永不清除、关闭抽屉必清除**，避免"从别处打开抽屉却冒出无关返回按钮"。
* **密钥已删除/重建**：仍停在「设置 → 密钥」并弹出说明（`req.jump_client_key_missing`），不静默失败。`ensureClientKeysFresh()` 绕开 `loadClientKeys` 的 5s 陈旧预算与 fire-and-forget 语义，保证拿到记录。
* **布局契约**：指标条是 `flex-wrap: wrap` 的可换行容器（`flex: 1 1 104px`），**不允许**退回固定 N 列网格——5 列挤在 650px 下每个标签都被截断；也**不允许**用 `nth-of-type` 按位置定位单元格（`has-client-key` 会多插一块，有无密钥时指向不同两块）。
* **控件一致性**：抽屉关闭按钮与「返回请求」同属一个控件族——同 30px 高、同中心线、同 `--text-soft` 颜色、同源 24px 图标集（13px / 12px）。历史实现用文字字形 `×`（18px 字形、墨迹高 23px、`--muted` 灰），与 SVG 箭头一重一轻。

回归守护：`dashboard_src/tests/request-result-band-jump.test.mjs`（按钮/div 分流、三处落点、返回目标的存与清、换行布局、i18n 双语）。

### 10.8 概览可视化增强、统计活动热力图与响应式侧边栏

* **概览微视觉**：顶部 4 张 KPI 卡片内置迷你柱状趋势 SVG（Token / 成功率 / 首字节延迟）与 Key 可用率进度条；模型用量排行以品牌图标替代纯数字序号，整体沿用纯白卡片与冷中性工具后台风格。
* **使用统计活动视图**：在既有白卡风格下，配置与统计「使用统计」子视图采用 4 联 KPI + 62/38 趋势与环形下钻明细 + 62/38 近 36 周活动热力图与按星期/按小时柱状分布；窄屏热力图保持等宽方格与左侧 `sticky` 星期标签，并在首次渲染后通过 `requestAnimationFrame` 自动滚动至最近几周（不触发同步布局回流，不覆盖用户手动滚动）。
* **全站页头统一与紧凑侧边栏**：7 个主视图统一 `*-page-head` 排版规格，隐藏侧边栏左下角自动刷新开关并底对齐状态栏；平板端（`≤ 1080px`）与移动端（`≤ 760px`）统一为左侧可展开图标侧边栏，路由策略四张卡片统一表面边框与单列堆叠。
* **供应商临时最高优先级置顶**：供应商抽屉「路由」页签新增「临时最高优先级」胶囊开关，纯运行时内存生效（不写盘、重启自动恢复），支持多供应商按**后开启者排最前（LIFO）**依次置顶为 `#1`、`#2`…，压过显式模型路由优先级与 `auto` 健康扣分，关闭即刻恢复原配置优先级；供应商卡片/表格行同步显示 `置顶 #N` 徽标。
* **禁用密钥/供应商联动 `/v1/models` 与模型目录**：运行态禁用供应商或单个 API Key 时，失去可用 Key 支撑的模型与分组别名即时从 `/v1/models` 隐藏；前端供应商卡片同步更新可用模型数，模型目录保留条目并灰显标注「密钥已禁用 / 提供商已停用」。
* **思考强度转换与同 Key 报错自愈**：跨格式转换前置清理 Anthropic `thinking` 冲突采样参数与关闭语义；上游返回 400/422 拒绝思考字段或强度枚举时，自动同 Key 渐进重试（采样冲突剥离 → `output_config.effort` 剥离 → 强度降档 `xhigh→high` / `minimal→low` → 剥离思考字段），避免误冷却健康密钥。

---

## 11. Admin API

所有管理端点位于 `/-/admin/*`，需要管理员密钥认证。

### 11.1 认证方式

| 方式 | 说明 |
|---|---|
| `X-Admin-Key` 头 | 推荐方式 |
| `Authorization: Bearer` 头 | 兼容方式 |
| `?admin_key=` 查询参数 | 需 `server.allow_query_admin_key=true`（默认关闭） |

认证使用 `hmac.compare_digest` 进行时序安全比较。

### 11.2 主要端点

| 端点 | 方法 | 功能 |
|---|---|---|
| `/-/admin/status` | GET | 供应商状态、健康、密钥可用性、零配置预置信息 |
| `/-/admin/metrics` | GET | 轻量指标快照（计数器 + 失败摘要 + 活跃数） |
| `/-/admin/metrics/full` | GET | 完整指标快照（含 recent_requests 环形缓冲） |
| `/-/admin/metrics/timeseries` | GET | 时序指标桶 |
| `/-/admin/requests` | GET | 请求历史列表（支持筛选/分页） |
| `/-/admin/requests/{id}` | GET | 单条请求详情 |
| `/-/admin/requests/clear` | POST | 清空请求历史（需 `confirm: clear_request_history`） |
| `/-/admin/requests/delete` | POST | 删除指定请求记录（需 `confirm: delete_request_records`） |
| `/-/admin/requests/delete-matching` | POST | 按筛选条件批量删除请求记录 |
| `/-/admin/routing` | GET | 路由策略快照 |
| `/-/admin/routing` | PATCH | 修改路由配置 |
| `/-/admin/retry` | PATCH | 修改重试策略 |
| `/-/admin/retry/failure-policies` | PATCH | 修改单种错误类型的失败策略 |
| `/-/admin/config` | GET | 当前配置快照（脱敏） |
| `/-/admin/config` | POST | 重新加载基础配置文件 |
| `/-/admin/config/overlay` | GET | 查看运行时覆盖层 |
| `/-/admin/config/overlay/validate` | POST | 预览覆盖层合并结果（不保存） |
| `/-/admin/config/overlay/clear` | POST | 清除运行时覆盖层（需 `confirm: clear_runtime_overlay`） |
| `/-/admin/config/overlay/compact` | POST | 压缩覆盖层为持久化增量 |
| `/-/admin/providers` | POST | 新增供应商 |
| `/-/admin/providers/{name}` | PATCH | 修改供应商配置（模型映射/禁用模型等） |
| `/-/admin/providers/{name}` | POST (`/delete`) | 删除供应商（需 `confirm: delete_provider`） |
| `/-/admin/providers/{name}/enable` | POST | 启用供应商 |
| `/-/admin/providers/{name}/disable` | POST | 禁用供应商 |
| `/-/admin/providers/{name}/cooldown/clear` | POST | 恢复供应商路由：清除供应商冷却、全部密钥的冷却/凭据禁用/失败计数与兼容性熔断（不改启用状态） |
| `/-/admin/providers/{name}/keys` | POST | 添加密钥 |
| `/-/admin/providers/{name}/keys/{idx}/enable` | POST | 启用密钥 |
| `/-/admin/providers/{name}/keys/{idx}/disable` | POST | 禁用密钥 |
| `/-/admin/providers/{name}/keys/{idx}/delete` | POST | 删除密钥 |
| `/-/admin/providers/{name}/keys/{idx}/test` | POST | 探测密钥可用性 |
| `/-/admin/providers/{name}/models/refresh` | POST | 刷新指定供应商的模型发现 |
| `/-/admin/models/refresh` | POST | 刷新全部模型发现 |
| `/-/admin/models/routes` | PATCH | 新增/修改模型路由 |
| `/-/admin/models/routes/delete` | POST | 删除模型路由 |
| `/-/admin/models/infer-mapping` | POST | 推断模型到供应商的映射 |
| `/-/admin/models/capabilities` | GET | 模型能力快照 |
| `/-/admin/models/discovery-status` | GET | 模型发现队列状态 |
| `/-/admin/model-pricing` | GET | 批量模型定价查询（本地 AA 缓存） |
| `/-/admin/health/scores` | GET | 供应商健康分数（0–100） |
| `/-/admin/provider-activity` | GET | 供应商活动汇总（含最近健康检测摘要） |
| `/-/admin/provider-activity/{name}` | GET | 指定供应商的活动详情（含健康检测事件列表） |
| `/-/admin/audit` | GET | 审计日志 |
| `/-/admin/diagnostics/clear` | POST | 清空诊断日志 |

---

## 12. 安全特性

### 12.1 密钥安全

- 所有 API 响应和历史记录中密钥始终脱敏（`sk-xxx**xx` 格式）
- 日志中密钥截断显示（`log_key_mask` 可配置前缀和后缀位数）
- 审计日志自动脱敏敏感字段
- 请求正文**不记录**到历史或日志中

### 12.2 管理员认证

- `hmac.compare_digest` 时序安全比较
- 查询参数认证默认关闭（`server.allow_query_admin_key`）
- 登录后从 URL 移除 `admin_key`
- 绑定地址警告（`0.0.0.0` 时打印安全提示）

### 12.3 请求体大小限制

- `server.max_request_body_bytes`（默认 32 MiB）
- 超限返回 413
- 畸形 `Content-Length` 返回 400
- 0 禁用限制

### 12.4 诊断安全

- 诊断日志只保存 request_id、provider/model/format、错误分类、上游错误摘要和脱敏密钥
- 不保存请求正文
- 不保存完整 API 密钥
- `X-Route-*` 响应头不含完整密钥

---

## 13. 并发安全与运行时一致性

### 13.1 RuntimeContext 原子快照

```python
class RuntimeContext:
    __slots__ = ("config", "router", "upstream_client", "observability", "audit")
```

- 所有五个运行时对象捆绑为一个不可变 bundle
- 配置重载时原子交换 `RUNTIME` 引用
- 请求线程在入口处捕获一次快照，整个请求生命周期使用同一快照

### 13.2 线程级运行时存储

- `_set_request_rt(rt)` 将快照绑定到当前线程
- 模块级辅助函数通过 `_current_rt()` 访问同一快照
- 防止配置热加载期间辅助函数使用新 router/observability 而请求的 attempt 由旧 router 创建
- `_clear_request_rt()` 在请求结束后清理

### 13.3 配置覆盖序列化

- `RLock` 可重入锁保护完整的读-改-写-持久化-交换序列
- 深拷贝覆盖层副本，防止并发修改
- `temp file + os.replace` 原子写入
- 防止并发 Admin API 变更导致更新丢失

### 13.4 流式适配器错误安全

- 所有 6 个流式转换器在错误处理中 `try/except` 包裹
- 客户端已断连时静默处理
- 不抛出二次异常

---

## 14. 部署能力

### 14.1 Docker

| 特性 | 说明 |
|---|---|
| 基础镜像 | Python 3.12-slim |
| 多架构 | amd64 + arm64 |
| 权限降级 | gosu 切换到 `appuser` |
| 健康检查 | `docker-compose.yml` 内置 |
| 卷挂载 | config、runtime、data、logs 分离 |

```bash
docker pull dsk3/litellm-proxy:latest
docker compose up -d --build
```

### 14.2 裸金属部署

- `deploy/systemd/litellm-proxy.service`：安全加固的 systemd unit
  - `NoNewPrivileges`、`ProtectSystem`、`PrivateTmp`
- `deploy/nginx/litellm-proxy.conf`：Nginx 反向代理配置
  - SSE 友好（`proxy_buffering off`、长超时）

### 14.3 CI/CD

| 工作流 | 触发 | 功能 |
|---|---|---|
| CI | push/PR 到 `main` | Python 3.10-3.13 矩阵测试、编译检查、控制台语法检查、Docker 构建+冒烟测试 |
| Docker 发布 | push 到 `main`、tag `v*` | 多架构构建、推送 Docker Hub、冒烟测试 |

---

## 15. 零配置模式

无 `config.json` 时，代理自动从环境变量推断供应商配置：

| 环境变量 | 自动创建的供应商 | 上游格式 | Base URL | 优先级 |
|---|---|---|---|---|
| `OPENAI_API_KEY` | `openai` | chat_completions + responses | `https://api.openai.com` | 10 |
| `ANTHROPIC_API_KEY` | `anthropic` | anthropic_messages | `https://api.anthropic.com` | 10 |
| `DEEPSEEK_API_KEY` | `deepseek` | chat_completions | `https://api.deepseek.com` | 8 |
| `XAI_API_KEY` | `xai` | chat_completions | `https://api.x.ai` | 7 |
| `GROQ_API_KEY` | `groq` | chat_completions | `https://api.groq.com/openai` | 7 |
| `MISTRAL_API_KEY` | `mistral` | chat_completions | `https://api.mistral.ai` | 7 |
| `OPENROUTER_API_KEY` | `openrouter` | chat_completions | `https://openrouter.ai/api` | 6 |
| `TOGETHER_AI_API_KEY` | `together` | chat_completions | `https://api.together.xyz` | 6 |
| `FIREWORKS_API_KEY` | `fireworks` | chat_completions | `https://api.fireworks.ai/inference` | 6 |
| `SILICONFLOW_API_KEY` | `siliconflow` | chat_completions | `https://api.siliconflow.cn` | 6 |
| `MOONSHOT_API_KEY` | `moonshot` | chat_completions | `https://api.moonshot.cn` | 6 |
| `ZHIPUAI_API_KEY` | `zhipuai` | chat_completions | `https://open.bigmodel.cn/api/paas` | 6 |
| `DASHSCOPE_API_KEY` | `dashscope` | chat_completions | `https://dashscope.aliyuncs.com/compatible-mode` | 6 |
| `VOLC_API_KEY` | `volcengine` | chat_completions | `https://ark.cn-beijing.volces.com/api` | 6 |
| `PERPLEXITY_API_KEY` | `perplexity` | chat_completions | `https://api.perplexity.ai` | 5 |

- 自动生成随机 `admin_key`（打印到终端）
- `models_source` 默认 `union`（自动拉取并合并所有供应商模型）
- `provider_select` 默认 `priority_failover`

```bash
OPENAI_API_KEY=sk-... DEEPSEEK_API_KEY=sk-... python sse2json.py
```

---

## 16. 兼容性能力

### 16.1 客户端兼容

| 客户端 | 兼容性 |
|---|---|
| Cherry Studio | ✅ 完整支持 |
| Claude Code | ✅ 完整支持（含 `count_tokens` 端点） |
| OpenAI SDK | ✅ 完整支持 |
| Anthropic SDK | ✅ 完整支持 |
| 任意 OpenAI 兼容客户端 | ✅ 通过 `/v1/chat/completions` |
| 任意 Anthropic 兼容客户端 | ✅ 通过 `/anthropic/v1/messages` |

### 16.2 推理模式兼容

- **DeepSeek Chat 思考模式**：`force_reasoning_content` 自动为历史 assistant 消息填充 `reasoning_content` 占位符
- **DeepSeek Anthropic 思考模式**：`force_anthropic_thinking` 自动为历史 assistant 消息填充 `thinking` block 占位符
- 防止 `content[].thinking must be passed back` / `thinking_content_required` 错误

### 16.3 旧版端点兼容

- `/v1/messages`：旧版 Anthropic Messages 别名
- `/openai/v1/responses`：命名空间 Responses 别名
- 旧环境变量（`UPSTREAM_URL`、`UPSTREAM_API_KEY`、`MODEL_MAP`、`DISABLE_MODEL_MAP`）仍兼容

### 16.4 SSE 解析容错

- 支持无空格 `data:{...}`（SSE 规范允许）
- 支持尾随空白 `data: [DONE]\r`
- 统一通过 `sse_data_payload()` / `is_sse_done()` 解析

---

## 17. 测试体系

### 17.1 测试规模

- **1053 个测试用例**（58 个测试文件，`python -m pytest tests/ --collect-only` 实测）
- 覆盖路由、转换、配置、流式、Admin API、可观测性、基础设施、模型管理

### 17.2 测试分类

| 分类 | 关键测试文件 |
|---|---|
| 路由与故障转移 | `test_router.py`、`test_auto_routing.py`、`test_scheduler_policy.py` |
| 格式转换 | `test_conversions.py`、`test_format_adapters.py`、`test_stream_adapters.py` |
| HTTP 路由 | `test_http_route_dispatch.py`、`test_request_routes.py` |
| 配置 | `test_config_loader.py`、`test_config_manager.py`、`test_zero_config.py`、`test_runtime_config_migration.py` |
| 代理处理器 | `test_chat_proxy.py`、`test_anthropic_proxy.py`、`test_responses_proxy.py` |
| 流式 | `test_stream_adapters.py`、`test_stream_interruption.py` |
| Admin API | `test_admin_api.py` |
| 可观测性 | `test_observability.py`、`test_history_store.py`、`test_provider_activity.py` |
| 基础设施 | `test_upstream_client.py`、`test_timeout_budget.py`、`test_health_scores.py` |
| 模型 | `test_model_registry.py`、`test_model_inference.py`、`test_model_discovery_queue.py` |

### 17.3 CI 矩阵

- Python 3.10 / 3.11 / 3.12 / 3.13
- 编译检查核心文件
- 控制台语法检查
- Docker 构建 + 冒烟测试

---

## 18. 已知限制

| 限制 | 说明 |
|---|---|
| 托管工具 | 供应商私有工具扩展（如 OpenAI hosted tools）未完整支持 |
| 复杂多模态 | 多模态 content chunk 的转换覆盖有限 |
| 供应商私有 SSE 事件 | 非通用 SSE 事件变体可能不被识别 |
| 流式 JSON 片段 | 畸形或不完整的流式 JSON 参数片段可能导致解析问题 |
| 响应头后重试 | SSE 响应头写出后不再支持透明重试（设计决策） |
| 连接池 | 代理核心使用 urllib3，无 HTTP/2 支持 |
| Windows 部分错误 | 部分 Windows socket 错误可能未被识别为客户端断连 |

---

## 技术栈一览

| 层 | 技术 |
|---|---|
| 语言 | Python 3.10+（推荐 3.12） |
| HTTP 服务器 | Python stdlib `http.server` + `ThreadingMixIn` |
| 上游 HTTP 客户端 | urllib3（代理核心，生产）/ urllib（测试可选）；httpx（AA 子模块） |
| 数据存储 | SQLite（stdlib，WAL 模式） |
| 日志 | JSONL（stdlib `json` + `open`） |
| 控制台前端 | 原生 JS + Vite + morphdom |
| 容器 | Docker（Python 3.12-slim，多架构） |
| CI/CD | GitHub Actions |
| 外部依赖 | urllib3（代理核心）、httpx + beautifulsoup4（AA 模型定价抓取子模块） |
