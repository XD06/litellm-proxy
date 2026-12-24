# 系统 API 与管理接口规范 (API Reference)

> 本文档定义代理服务端暴露的所有对外 API（客户端协议端点）与内部管理 API（Admin API）。

---

## 1. 客户端代理端点 (Client Proxy Endpoints)

所有客户端接口支持标准 Bearer Token 认证（配置于 `server.admin_key` 或各客户端 API Key）。

> 三种客户端入口可路由到四种上游格式：`chat_completions` / `responses` / `anthropic_messages` 双向互转，另有 **`google_generate`（Google Gemini 原生 `generateContent`）仅作上游格式**——请求被渲染为 Gemini 原生 body，响应/SSE 转回客户端格式；不提供 `/v1beta` 客户端入口。

### 1.1 OpenAI Chat Completions
* **方法**: `POST`
* **路径**: `/v1/chat/completions`
* **说明**: 标准 OpenAI 格式对话接口，支持流式（SSE）与非流式。若上游仅支持 Anthropic Messages、Responses 或 Google `generateContent`，网关会自动完成格式转码（工具调用与 thought_signature 在多轮 Agent 循环中保真）。
* **主要参数**: `model`, `messages`, `stream`, `temperature`, `max_tokens`, `tools`, `tool_choice`。

### 1.2 Anthropic Messages
* **方法**: `POST`
* **路径**: `/v1/messages`
* **说明**: 标准 Anthropic Messages 接口，原生支持 Claude Code / Cursor 等客户端接入。
* **主要参数**: `model`, `messages`, `system`, `stream`, `max_tokens`, `tools`。

### 1.3 OpenAI Responses
* **方法**: `POST`
* **路径**: `/v1/responses`
* **说明**: OpenAI Responses 实验性规范接口。

### 1.4 模型列表
* **方法**: `GET`
* **路径**: `/v1/models`
* **说明**: 获取当前所有可用模型的联合快照（Union Snapshot）。支持返回已去重、已重命名的 Canonical Model 列表；运行态禁用供应商或单个 API Key 时，失去启用 Key 支持的模型与分组别名会实时从列表隐藏，重新启用后立即恢复。
* **客户端密钥可见性**: 若请求使用带模型白名单的客户端虚拟密钥（`models` ≠ `*`），本端点只返回白名单内的模型 id（`data` 被过滤，`first_id` / `last_id` 同步刷新），不泄漏完整目录；白名单为 `*` / 留空、管理员密钥直连、未签发密钥的开放模式仍返回完整列表。判定与请求时的 `model_not_allowed` 403 共用同一套 `client_key_store.model_allowed` 规则；`provider:model` 条目按 `model` 部分精确匹配，因此目录也只显示该条目的模型 id（条目本身不带供应商前缀，也不做通配）。`/anthropic/v1/models`、`/openai/v1/models` 同样遵循。

---

## 2. 管理面板与控制 API (Admin API)

所有 Admin 接口均需在 Header 中携带 `Authorization: Bearer <ADMIN_KEY>`。

### 2.1 系统配置与热重载
* **`GET /-/admin/config`**：获取当前运行时的全量合并配置（Base Config + Runtime Overlay）。快照含 `server` / `routing` / `retry` / `health_monitor` / `models` / `proxy` / `providers`（key 脱敏）。
* **`PATCH /-/admin/config`**：动态更新全局配置项（如代理设置、日志级别、并发限制等）。

### 2.2 供应商管理 (Providers)
* **`GET /-/admin/providers`**：获取所有供应商配置、Key 数量及实时健康状态。
* **`POST /-/admin/providers`**：新增供应商。
* **`PATCH /-/admin/providers/{provider}`**：更新指定供应商基础信息（`base_url`, `priority`, `weight`, `enabled` 等）。`formats` 支持第四键 `google_generate`（path 模板含 `{model}`，由路由逐 attempt 替换；鉴权自动用 `x-goog-api-key`）。
* **`PATCH /-/admin/providers/{provider}/priority`**：轻量热更新指定供应商的运行时优先级（无需重载配置，重启后自动恢复配置值）：
  * `{"priority": 90}`：热覆写该供应商运行时优先级（同时退出临时置顶状态）。
  * `{"top_priority": true|false}`：开启/关闭**临时最高优先级**。允许多个供应商同时开启，按**后开优先**（LIFO）依次排为置顶 `#1`、`#2`…，压过其他供应商及显式模型路由优先级；关闭后立即恢复配置默认优先级。
  * `{"reset": true}`：清除该供应商的运行时优先级覆写与临时置顶，恢复默认配置值。
* **`DELETE /-/admin/providers/{provider}`**：删除供应商。

### 2.3 密钥管理 (Keys)
* **`POST /-/admin/providers/{provider}/keys`**：为供应商新增一个或多个 API Key。
* **`PATCH /-/admin/providers/{provider}/keys/{index}`**：更新指定索引的 Key 或其模型白名单。
* **`DELETE /-/admin/providers/{provider}/keys/{index}`**：删除指定 Key。
* **`POST /-/admin/providers/{provider}/keys/{index}/test`**：按 key 发起最小真实请求探测（去重并发、15s 预算、结果记入请求历史）。控制台已不提供独立入口，由 `POST /-/admin/models/test` 复用其管道；另有 `.../disable|enable|state/clear` 用于运行态控制。
* 控制台"密钥"页签：每个 key 一张统一卡片（身份 + 状态徽标 + 代理/模型映射编辑 + fails/cooldown/disabled 指标 + 启用/禁用/清除/删除），底部为全宽"添加密钥"表单。

### 2.4 模型路由与映射管理 (Models & Routes)

模型与映射的写入端点全部按**供应商维度**（控制台供应商抽屉的"模型目录"即调用这些端点；此前文档里写作 `/-/admin/models/mapping|variants|disabled` 的路径并不存在）：

* **`PATCH /-/admin/providers/{provider}/models/map`**：更新该供应商的模型重命名映射（`provider_model_map`）。
  * Payload：`{"model": "deepseek-v4-flash-plus", "raw_model": "deepseek/deepseek-v4-flash-0731", "old_model": "deepseek-v4-flash"}`；`old_model` 是改名时被替换的旧键（新增时留空），`model` 留空表示恢复为自动映射。
  * 按组调用示例为 `{"raw_model":"gemini-4-carbon","aliases_only":true,"revision":7,"group_aliases":[{"group_id":"fast","alias":"gemini-4-carbon-fast"}],"group_disabled":{"basic":true},"hide_default":false}`。提交 `group_aliases` 数组替换该供应商此上游模型的全部显式别名，空数组清空，省略保留；`group_disabled` 按组启停该模型并写入组内 `disabled_models`。同时改默认名时去掉 `aliases_only` 并提交映射字段。`hide_default: true` 需要保留至少一个有效别名（显式或批量规则）。
  * 同一上游模型每组可设一个唯一调用名，允许 1–128 个字母、数字、下划线、点、斜线或短横线。`/v1/models` 展示有效别名，授权默认名不会自动授权别名。指定别名仅在该组内重试。
* **`PATCH /-/admin/providers/{provider}/key-groups`** 保存完整分组。例如 `{"revision":6,"group_mode":"weighted","hide_all_defaults":false,"key_groups":[{"id":"basic","name":"普通组","weight":70,"priority":1,"key_ids":["0123456789"]},{"id":"fast","name":"高速组","weight":30,"priority":2,"key_ids":["abcdef0123"],"alias_prefix":"","alias_suffix":"-fast","hide_default":false,"disabled_models":[],"static_models":[]}]}`。从最新配置取 `revision` 和 `keys[].key_id`。版本过期返回 400。每把密钥归属一个组，`priority` 模式数值高的优先，`weighted` 模式按每个模型实际支持且可用分组的权重动态归一，两项均为 1–9999 的整数。组可选配 `alias_prefix`/`alias_suffix` 批量生成别名（若与既有模型或别名冲突自动跳过不劫持）、`hide_default`（有有效别名时排除该组参与默认名调度）、`disabled_models`、`static_models`；省略上述可选字段时保留既有值。清空分组前需移除相关别名。启用分组后，`POST /-/admin/providers/{provider}/keys` 需携带 `group_id`。
* **`PATCH /-/admin/providers/{provider}/static-models`**：按作用域更新静态模型名单。Payload：`{"revision": 6, "provider_static_models": ["m-all"], "group_static_models": {"fast": ["m-fast-only"]}}`（两项均可选）；`provider_static_models` 对全部组生效，`group_static_models` 仅绑定到指定分组且不向其他组泄漏。
  * 响应含可选 `warning`（`last_model_mapping_warning`），两种真实来源：**改名时拒绝级联删除**（旧键当前指向的 raw 与本次提交的 raw 不一致时保留旧键并提示 "refused to remove mapping ..."），以及**覆盖已有映射**（同名键原本指向另一个 raw，提示 "overwrote mapping ..."）。跨供应商同名 canonical 只写日志不阻断（合法用法）。
* **`PATCH /-/admin/providers/{provider}/models/{model}/variants`**：整表改写该 canonical 的多变体回退列表（`provider_model_variants[provider][model]`）。
  * Payload：`{"variants": [{"model": "xai/grok-4", "priority": 10}, {"model": "xai/grok-4-mini", "priority": 5}]}`；元素也可为裸字符串（priority 记 0）。
  * 写入规则：必须是列表且 ≤ 32 条；`priority` 限 `[-1000, 1000]`；同名 raw 只保留**首现**一条；落库前按 `(-priority, 首现下标)` 稳定排序。
  * **空列表 = 删除该键**：该 canonical 若在基础 `config.json` 中存在则写 `null`（tombstone，用于遮蔽基础配置），否则直接 `pop`；该 provider 下已无键时连 provider 键一并移除。provider 级 `provider_model_map` 空表同样删键。
  * **改名没有原子端点**：URL 里的 `{model}` 就是 canonical，改名需要两次 PATCH（先写新键、再对旧键发空列表）；中途失败最多留下重复键，不会丢组。控制台在占用冲突时先二次确认再执行完整两步。
  * 该端点**不做跨来源冲突校验**：组与 `provider_model_map` / 自动发现映射 / `static_models` 同名时照样写入成功，冲突只在控制台以警告呈现（7 类警告码见 [docs/FEATURES.md](FEATURES.md) §10.5）。
* **`PATCH /-/admin/providers/{provider}/models/{model}/disabled`**：启用/禁用单个模型 id。Payload `{"disabled": true|false}`。
* **`PATCH /-/admin/providers/{provider}/models/disabled`**：批量改写该供应商的禁用表。Payload `{"models": {"grok-4.3": true, "grok-4": false}}`。
  * 判定口径：读路径先精确匹配 id，再 `lower()` 兜底（`provider_model_disabled`）；禁用 canonical 会让它从 `/v1/models` 消失，禁用某个 raw 只剔除该候选（聚合供应商的其他副本仍可用）。
* **静态模型名单**：沿用 §2.2 的 `PATCH /-/admin/providers/{provider}` 的 `static_models` 字段，**整表重写**语义——接受字符串数组或逗号分隔字符串（保序去重），传 `null` 清空。
* **`POST /-/admin/providers/{provider}/models/refresh`**：立即触发该供应商的 `/v1/models` 重新发现。Google 原生供应商默认走 `/v1beta/models`，`{"models":[...]}` 自动归一为 `{"data":[...]}`（剥 `models/` 前缀、按 `supportedGenerationMethods` 过滤）。
* **`POST /-/admin/models/refresh`**：立即触发全部供应商的模型发现。
* **`POST /-/admin/models/test`**：对指定供应商模型发起一次真实的最小测试请求（复用 key 探测管道，15s 预算，去重并发，结果记入请求历史）。
  * Payload：`{"provider": "requesty", "model": "runware/deepseek-v4-flash-0731", "key_index": 0}`（`key_index` 可选，默认 0）
  * **key 级解析**：探测按所选 key 的自身目录解析上游模型名（key 条目 `models` dict → `provider_key_model_capabilities` 指纹条目），无 key 级信息时回退 provider 级主 raw；控制台映射弹窗会展示该模型的归属 key 徽章（脱敏形态，可多选）并把所选 `key_index` 传入本端点。
  * 返回：`{"action": "model_tested", "result": {"ok": true, "format": "...", "upstream_model": "...", "latency_ms": 42}}`；失败时含 `http_status` / `error_type` / `error`（脱敏）。`format` 可为四种上游格式之一（含 `google_generate`；Google 原生供应商的 key/模型探测会渲染真实 generateContent 请求，流式探测 URL 为 `:streamGenerateContent?alt=sse`）。
* **模型目录可见性（`GET /v1/models`）**：候选 id 来自 5 类来源 —— 自动发现的 canonical、`provider_model_map` 键、`provider_model_variants` 键、`static_models`、`models.routes` 的模型键，外加全局 `client_model_map` 键（`model_registry._configured_model_ids` 去重后输出）；变体组只要**至少一条** raw 非空且 canonical 键自身未被禁用即出现在列表里。聚合供应商（如 requesty）同一基础模型的多个厂商副本归一为 1 个 canonical id 并记录 1 对多 `variant_map`，只要任一副本未被禁用 canonical 即可见，路由按副本优先级依次故障转移。

### 2.5 模型定价 (Model Pricing)
* **`PATCH /-/admin/models/pricing`**：设置人工模型价格覆盖（`models.pricing_overrides`）。保存后会自动重算历史请求中匹配该模型的价格记录（含此前 pending/unpriced 的记录），无法定价的键自动重新排队抓取。
* **`POST /-/admin/models/pricing/delete`**：删除价格覆盖，同样触发历史成本重算。
* **`GET /-/admin/model-pricing?models=...`**：批量读取本地 AA 缓存定价（只读，不触发网络）。
* **`GET /-/admin/model-summary/{slug}?refresh=true`**：拉取/刷新单个模型的 AA 评测摘要。
* **`GET /-/icons/{slug}.svg?type=color|mono`**：品牌图标本地代理（免鉴权）。内存 LRU + `data/icon_cache/` 磁盘缓存，上游 npmmirror 优先、unpkg 兜底，按需拉取一次；`Cache-Control: public, max-age=86400`；失败 404，前端自动降级为字母 fallback。

### 2.6 监控与审计 (Observability & Stats)
* **`GET /-/admin/stats`**：获取系统全局及各供应商的请求成功率、延迟百分位数、Token 消耗与费用统计。
* **`GET /-/admin/history`**：获取近期请求的详细调用链追踪记录（包含每轮 Attempt、上游响应时延、状态码；客户端断流统一记录为 `499 client_disconnected`，不误判惩罚上游供应商与密钥）。
* **`GET /-/admin/health`**：获取各供应商节点的实时探针健康度与冷却剩余时间；`/-/admin/metrics` 携带的 `patrol_state` 含断点续扫 `cursor` 与已完成键集 `swept_keys`。
* **缓存与压缩协议**：控制台静态资源与符合条件的 JSON 响应（`Accept-Encoding: gzip`）支持 `ETag` / `If-None-Match` (`304 Not Modified`) 与 `gzip` 传输压缩（`Vary: Accept-Encoding`）。
* **`GET /-/admin/models/usage`**：按**客户端模型 id** 聚合的用量列表（控制台「模型数据」子视图的数据源）。
  * 查询参数：`range`（`24h` / `7d` / `30d` / `90d` / `1y` / `all` / `custom`，默认 `7d`）、`query`（模型名过滤）、`sort`（`calls` 等）与 `order`（`asc|desc`）、`limit`（默认 50）与 `offset`、`start` / `end`（epoch 秒）、`provider`、`client_format`。
  * 与 `usage-statistics/*` **共用同一套区间解析**（`history_store._usage_window`）：`custom` 缺少 `start`/`end` 或 `start >= end` → **400** `custom range requires start < end`；相对区间只设**下界**（`end` 仅在显式传入或 `custom` 时生效），避免把与 `now` 同一秒写入的行排除。此前该端点只认 24h/7d/30d，其余区间被静默当作"无时间过滤"。
  * `provider` / `client_format` 过滤语义 = "被该供应商 / 客户端格式**成功服务过**"（`attempts` 子查询要求 `outcome = 'success'`），只产生失败尝试的供应商不计入。响应回显 `range` / `start` / `end` / `provider` / `client_format`。
* **`GET /-/admin/models/usage/{client_model}`**：单个客户端模型的用量明细（同样的区间与过滤参数，无分页与排序），并附该模型当前生效的供应商支持与路由总览；未知模型 → 404 `unknown model usage: {client_model}`。控制台模型数据抽屉复用与列表完全相同的参数（见 [docs/FEATURES.md](FEATURES.md) §10.6）。

### 2.7 客户端虚拟密钥 (Client Keys)
* **`GET /-/admin/client-keys`**：列出虚拟密钥（脱敏预览 + 用量计数 `requests_total` / `consumed_tokens` / `cost_usd` / `last_used_at`，随请求实时累加）。
* **`GET /-/admin/client-keys/catalog`**：只读的「供应商 → 模型」选择树，供设置页模型范围弹窗使用。返回 `{"providers": [{"name", "enabled", "models": [...]}], "models": [...]}`：`models` 与 `GET /v1/models` 同源（含 `client_model_map` / `routes` 等全局别名），每个 provider 的 `models` 是该供应商的已发现 canonical + 手动映射 / 变体组 / 静态模型 id 与全局目录的交集；不属于任何单一供应商的 id 只出现在 `models` 里，由前端归入「其它 / 全局模型」分组。该端点不触发上游发现 I/O，也不按任何客户端密钥过滤。
* **`POST /-/admin/client-keys`**：签发虚拟密钥（`name` / `quota`（支持 `100M`/`1.5B`）/ `rpm` / `models` / `expires`）。完整 Key 仅创建时返回一次，服务端只存哈希。`models` 支持 `*` 或逗号分隔白名单（也接受 JSON 数组），空值等价于 `*`；条目可写成 `provider:model`（如 `alpha:gpt-5.5`）把该模型严格限定到该供应商；设置页弹窗的每个 `(供应商, 模型)` 复选框相互独立，勾选即写入一条这种逐条前缀，重新打开时按前缀精确回显（不会联动其它供应商的同名模型）。搜索模型 id 后点「全选」可一次性允许多个供应商的同名模型。纯模型名条目仍表示任意供应商（向后兼容），无需数据库迁移。
* **`PATCH /-/admin/client-keys/{id}`**：更新备注、额度、RPM、模型范围、有效期、启用状态。`enabled`（布尔）用于暂停 / 恢复密钥而不删除它——控制台密钥表状态列的开关即调用此字段；停用后的请求返回 403 `key_disabled`，已过期密钥返回 403 `key_expired`（需先改有效期，界面会禁用开关）。
* **`POST /-/admin/client-keys/{id}/reset-usage`** / **`.../delete`**：重置用量计数 / 删除密钥。
* 额度拦截：`quota_tokens > 0` 且 `consumed_tokens >= quota_tokens` 时新请求返回 429 `quota_exceeded`；用量经可观测性 usage 监听器在请求结束时记账，设置页数据随 5s 轮询刷新（K/M/B 压缩显示）。
* 模型范围：请求 `model` 不在白名单内 → 403 `model_not_allowed`；白名单同时收敛 `GET /v1/models`（见 §1.4）。权限按客户端模型 id（canonical / 别名）匹配，纯模型名条目不区分供应商；设置页「选择」弹窗按供应商分组浏览目录，勾选结果写回白名单文本。
* **供应商限定**：条目写成 `provider:model` 时，`allowed_providers_for_model` 解析出允许集合，四个代理入口把该集合传给 `ROUTER.iter_attempts(allowed_providers=...)`，路由在产出候选前剔除其它供应商。此时**失去跨供应商故障转移**：限定供应商无可用 key / 被冷却时直接无候选，返回 503 `no_eligible_candidate`（不新增专门 403），不会转移到其它供应商。同一模型有多个带前缀条目时允许这几个供应商；若同一模型同时存在纯名条目，后端会视为不限供应商——因此设置页弹窗应用时会移除该模型的纯名条目，避免限定静默失效（其它手输纯名条目原样保留）。模型发现刷新后新增的模型不会自动获得权限，需手动更新白名单；聚合供应商（requesty / openrouter 等）限定到 provider ≠ 限定到厂商，请勿混淆。

### 2.8 控制台安全 (Console Security)
* **`PATCH /-/admin/server/admin-key`**：轮换控制台管理员密钥。Payload：`{"admin_key": "新密钥"}`（6–128 位、不含空白）。用**当前**密钥鉴权，保存后立即生效并写入 runtime overlay（`config.json` 永不改写）；响应、配置快照（掩码 `***`）与审计日志均不回显密钥明文。设置 `PROXY_ADMIN_KEY` 环境变量时拒绝修改（env 优先级高于 overlay，避免改动静默失效）。
* **请求归因**：经客户端虚拟密钥发起的请求在请求记录中携带 `client_key_id` / `client_key_name` / `client_key_masked` 快照（请求时固化，key 删除或改名后历史仍可读；管理员密钥直连与未启用密钥模式不归因），`GET /-/admin/requests` 列表与 `GET /-/admin/requests/{id}` 详情均携带，控制台请求详情页直接展示。
