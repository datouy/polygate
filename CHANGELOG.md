# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式；版本号遵循语义化版本。
版本号唯一来源是 `polygate/__init__.py` 里的 `__version__`（发布时同步打 git tag）。

## [Unreleased]

### 修复 Fixed
- 预算预占不再因 `input/output` 为零而忽略 `per_request/per_image/per_character/per_document/per_second`，只配置非 token 价格的模型也会占用月预算。
- 语音转写/翻译的 2xx 响应读取失败、非法 JSON 或超过客户端体积上限时标记 `outcome_unknown` 并禁止故障切换，避免一次上传被多个 Provider 重复转写和计费；已声明 `Content-Length` 的超限响应会提前关闭。
- 极旧的 `costs` 表缺少 `client` 列时，索引创建不再早于补列迁移而阻止启动。
- 重放与重放实验室现在受 `privacy.body_view_role` 约束，operator 无法在正文策略为 `owner` 时绕过脱敏读取历史请求。
- 同名虚拟 Key 跨工作区不再共享 RPM、TPM、并发、日/月配额和月预算；内部使用稳定 Key ID，显示名继续用于管理界面与请求日志。
- 缓存 token 统一兼容 `prompt_tokens_details`、`input_tokens_details`、Responses 嵌套 usage、响应根级 details 与 `usage.cached_tokens`。
- 修复 SSE 解析中开始时间被循环变量覆盖的问题，流式请求延迟与 Prometheus 直方图恢复为真实毫秒/秒。
- `limits.total_timeout` 现在覆盖已开始输出的完整 SSE/二进制流；超时产生一个 `request_timeout` 终态事件，不再无限继续读取。
- 缺失或空 `messages` 返回 OpenAI 兼容 422；已配置但无健康路由的模型返回带 `Retry-After` 的 503，未知模型仍返回 404。
- 5xx 跳过同一 Provider 的剩余 Key；429 先尝试其他可用候选，不再等待单个 `Retry-After` 拖过总截止；全部 Key 401/403 保留认证状态。
- 已发送但未取得响应头的上游传输错误标记为 `outcome_unknown`，禁止自动跨 Provider 重放，避免请求重复执行和双重计费。
- 请求日志超长响应不再做字符切片，改为结构裁剪/整体丢弃 + `truncated` 标记，修复详情/重放接口 500（`JSONDecodeError`）。
- 请求日志新增 `upstream_model` 字段；重放使用对外模型名 + 独立 payload 副本，修复模型别名重放 404。
- 熔断器新增 `record_probe()`，健康探测不再清零业务失败计数。
- 多 Key 轮询在 401/403/429 时切换到下一个 Key（此前直接失败退出）。
- 流式请求在流结束后解析 SSE `usage` 并记账（token 与成本不再恒为 0）。
- 每个 Provider 的 `timeout` 配置真正生效。
- SQLite 写改为单连接 + 后台批量写入，消除事件循环阻塞与多连接写锁竞争。
- 热重载保留既有熔断器与限流器实例，不再重置失败计数、不再泄漏 Redis 连接池。
- 健康检查遍历全部 Key；401/403/404/5xx 不再被当作健康。
- `create_app` 状态挂载到实例局部作用域，去除模块级全局单例与 import 副作用。
- 删除 `config.py` 中会泄露明文密钥的死代码 `save_config`。
- 缺失环境变量启动时告警（不再静默降级为空串）。
- 管理台路由权重输入改为 `step=0.01`，与后端允许的正浮点权重一致；修复整数权重被浏览器误判无效。
- 虚拟 Key 唯一范围改为工作区内的有效名称，修复不同工作区不能复用业务名称的问题；SQLite 约束失败后显式回滚，避免连接残留事务。
- 音频上传大小限制覆盖转写与翻译完整路径；Responses 的 `input_tokens/output_tokens` 与嵌套 SSE usage 会正确归一化。
- 流式响应新增可对账的 `terminal_state`：正常 `done`、总超时 `timeout`、客户端断连 `client_disconnected`、上游异常或截断 `upstream_error`、协议错误 `protocol_error`；已开始输出的流仍记录 HTTP 200，业务终态由请求日志和 `polygate_stream_terminal_total` 区分。
- 增加真实 Uvicorn socket 客户端断连测试、声明 Content-Length 后提前关闭的上游截断测试，以及 OpenAI Python SDK 2.41.1 的 Chat、流式 Chat、Responses、Embeddings、404/422 合同测试。
- 备份恢复测试覆盖持续提交写入时在线备份、活跃写事务时拒绝恢复，以及替换前失败时保留当前数据库与完整性。
- 配置发布和热加载会拒绝负数、NaN、无穷值及非数字的 `pricing.input/output`，避免错误定价降低预占或生成负成本。

### 变更 Changed
- 请求日志 schema 升级到 v3、成本 schema 升级到 v4，新增稳定 `quota_key`；旧行自动以原显示名回填，保留历史配额口径。
- 预算租约 SQLite 改为 `synchronous=FULL`，资金预占提交在网络/进程异常后具有与主账本一致的持久性目标。
- `PUT /v1/config` 热更新支持 `privacy.body_view_role` 与 `privacy.retain_bodies`；模型路由更新未显式提交 pricing 时保留同 Provider/模型已有价格。
- 能力路由默认 `strict`：旧路由仅隐式支持 `stream`，工具、JSON 与视觉能力必须声明；`permissive` 保留为临时兼容模式。
- 预算模式新增 `strict|advisory`；strict 对无正价格模型的预算请求 fail-closed，缺 usage 时按预占上限生成 `estimated` 成本行，并暴露实际/超额。
- 请求、成本、预算租约与每个 attempt 增加共同关联键，新增追加式预算事件和 `/v1/billing/reconcile`；旧成本行标记 `legacy_unlinked`，不重写历史。
- schema 升级前自动创建并复查在线快照；备份失败、完整性失败或未来 schema 会在任何表结构修改前拒绝启动。回退旧程序需恢复该迁移前快照。
- 日/月配额与报表边界改用 IANA `billing.timezone`，默认 `Asia/Shanghai`；无效时区拒绝启动。
- `log_retention_days` 改为分批清空过期正文和删除旧 `calls`，保留请求元数据、成本、预算租约与事件；失败和清理量进入状态、诊断页和 Prometheus。
- `/v1/status` 增加 Redis 降级、计费周期、schema 升级备份、保留任务、SQLite/WAL/磁盘与写队列健康快照。
- 管理台拆分为总览、路由、用量与成本、请求、诊断、设置六个工作区，改为可直接打包的原生 HTML/CSS/JS；增加 hash 路由、请求详情、分页、可操作待处理项与机器可读页面状态。
- 管理台指标明确标注“本进程”和“近 30 天”口径；`/v1/usage` 返回 `scope: process`，`/v1/costs` 返回 `scope: rolling` 与 `window_days: 30`。
- `/v1/models` 只返回 chat 模型，避免 embeddings / audio 混入 OpenAI SDK 模型列表。
- 上游响应头透传（`ratelimit-*`、`retry-after`、上游 `x-request-id`），并在 `X-Request-ID` 返回网关 `req_id`。
- 流式中途出错输出 SSE `error` 事件；上游 200 非 JSON 转为 502。
- `stream_options.include_usage` 自动注入改为可配置（`stream_include_usage`），失败自动去掉重试。
- 管理面板全部动态字段转义，修复存储型 XSS。
- 新增 `/readyz` 就绪检查；`redis` 拆为可选依赖（`requirements-redis.txt` / `pip install "polygate[redis]"`）。
- 新增 `pyproject.toml`（版本单一来源、ruff/mypy/pytest 配置）。
- 配置写入改为 revision / ETag 校验并通过 `POST /v1/config/validate` 预审 diff，避免并发覆盖和无效配置上线。
- 请求页改为按逻辑请求展示；原请求详情接口继续保留，历史无 `logical_id` 的记录仍按单次请求展示。
- 兼容性结果可在管理台确认 diff 后合并到路由能力；`/models` 仍只作为端点诊断。
- 日/月调用配额可通过 Redis Lua 原子预占；Redis 故障回退本地/SQLite，不再声称多进程严格一致。
- 推理接口按模型 `kind` 做端点约束，错误类型会返回清晰的 400，不会误发到不匹配的上游路径。
- `/v1/models` 支持按 `kind` 查询，并返回 `polygate_kind`；默认仍只列 chat 模型以兼容旧客户端。
- `stream_include_usage` 策略保持仅对 chat 注入，Responses 等扩展协议按自身字段透传。

### 新增 Added
- 虚拟 Key 新增 TPM、进程内并发上限和单请求响应体上限，覆盖 JSON、二进制、SSE 与 multipart 响应路径。
- 成本定价新增缓存输入 token 与 `per_request/per_image/per_second/per_character/per_document` 计费单位，并记录 `cached_prompt_tokens`、`billing_units_json` 与 `pricing_revision`。
- 隐私策略支持正文查看最低角色与是否落库；viewer/operator/owner 的请求详情和 attempt 正文脱敏保持一致。
- 新增 `scripts/sqlite_capacity_drill.py`，用真实 `BatchWriter`、`RequestLog`、`CostTracker`、Online Backup API、恢复与对账流程生成 10k/50k/100k 容量证据。10k/50k 严格门禁通过；两次 100k 同步突发都发生 dropped（200,000 个预期操作中分别写入 102,136 与 104,985），记录为不稳定的单节点背压边界。
- 新增 `docs/production/`：单节点试点 SLO 与错误预算、预算对账不变量、故障注入矩阵、Provider 兼容性矩阵、FMEA 风险登记和 Go/No-Go 发布检查单。当前仅本地 Demo/Mock 为 Go，受控单节点试点为 Conditional Go，真实 Provider 生产与多节点 HA 为 No-Go。
- `/v1/billing/reconcile` 逐笔核对请求、attempt、成本与预算租约，报告缺行、重复结算、来源和未解释差额。
- 自动升级前备份、schema v1→v2 旧数据兼容与恢复回滚测试；正文保留与会计账本隔离测试。
- `polygate_sqlite_database_bytes`、`polygate_sqlite_wal_bytes`、`polygate_sqlite_disk_free_bytes`、`polygate_sqlite_disk_used_ratio`、`polygate_quota_backend_*` 与 `polygate_retention_*` 指标。
- 请求重放实验室：按历史 `req_id` 将同一请求依次重放到多个公开模型，对比 Provider、上游模型、延迟、成本与响应，并限制单次最多 20 个目标。
- Provider 兼容性矩阵：持久化探测基础对话、流式 usage、工具调用、JSON Mode 与 `/models`，提供管理接口、面板和最多 200 次探针调用保护。
- 预算预占账本：使用 SQLite `BEGIN IMMEDIATE` 原子预占月预算租约，按 usage 结算；缺少 usage 时按预占上限保守结算，面板展示 settled/reserved 与可追溯来源。该预占是基于 pricing 的保守估算，不是绝对的本次请求费用上限。
- 能力约束式路由：支持模型级/路由级 `capabilities`、自动能力推导、`X-Polygate-Require` 与 `polygate_requirements` 显式约束。
- CI（GitHub Actions：pytest + ruff + Docker 构建）。
- `Dockerfile` 与 `docker-compose.yml`。
- `CHANGELOG.md`、`CONTRIBUTING.md`、Issue/PR 模板。
- 虚拟 Key 生命周期：创建、编辑、轮换和软吊销；数据库只存 SHA-256 哈希与短前缀，明文仅在创建/轮换时返回一次。
- Provider 保存前测试：可提交尚未保存的地址和 Key，返回可达性、状态码、延迟与模型列表，不写配置。
- Provider 密钥加密存储：覆盖库只保存 Fernet 密文与版本化引用；支持 `POLYGATE_MASTER_KEY`，未配置时生成受忽略的本地主密钥文件，并自动迁移旧明文覆盖。
- 逻辑请求分组接口与 attempt 链详情，展示 Provider 切换顺序、每次状态码、延迟和最终响应。
- 零配置 `python run.py --demo`：本地 Mock Provider、临时数据库、五步体验任务、故障切换/能力路由/重放示例和管理台入口。
- 管理员治理：scrypt 密码、HttpOnly 会话、CSRF、viewer/operator/owner RBAC、最后 owner 保护、可撤销会话与不可篡改审计。
- 配置版本历史与原子回滚；历史快照剔除密码、Token、Key 等敏感字段，同时保留加密 Provider Key 引用以支持回滚。
- 生产安全启动：`POLYGATE_REQUIRE_SECURE=1` 拒绝默认入口 Key、缺失或过短主密钥、过短管理员密码、超长管理员用户名和缺失独立管理员凭据。
- schema 迁移登记、版本过高拒绝启动，以及 `python -m polygate.backup` 的在线备份、校验、恢复和安全回滚快照。
- 默认 JSON 结构化访问日志、可切换文本格式、可选 OpenTelemetry FastAPI instrumentation；日志字段禁止包含请求体和认证信息。
- `/v1/responses`（含 SSE）、`/v1/images/generations`、`/v1/audio/speech`、`/v1/audio/translations`、`/v1/rerank`，以及二进制音频与 multipart 的原样转发。
- 可复现的 `requirements.lock.txt`、非 root/只读根文件系统/资源限额/健康检查的 Docker 与 Compose 基线、可选 Redis profile。

## [0.1.0] - 初始版本
