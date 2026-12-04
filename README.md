# polygate

国产大模型统一 API 网关。对外提供一个 OpenAI 兼容端点，统一处理多 Provider 路由、故障切换、限流、配额、成本和管理面板。

[快速开始](#快速开始--quick-start) · [管理面板](#管理面板--admin-panel) · [API](#api) · [运维](docs/OPERATIONS.md) · [生产门禁](docs/production/README.md) · [变更记录](CHANGELOG.md)

---

## 功能 · Features

| 特性 Feature | 说明 Description |
|---|---|
| 多 Provider 统一 · Multi-provider | DeepSeek / Qwen / GLM / Kimi / OpenAI，皆走 OpenAI 兼容协议 |
| 多 Key 轮询 · Key rotation | 同一 Provider 配多个 Key 自动轮换；401/403/429 自动换下一个 Key |
| 权重负载均衡 · Weighted LB | 同一模型配多个 Provider，按 weight 加权随机 |
| 故障自动切换 · Failover | 连接错误 / 5xx 换 Provider；400/404/422 请求本身问题不重试 |
| 请求总超时/重试预算 · Request budget | 单次逻辑请求可设总超时、最大候选数与 429/401 退避，避免全挂时长期占用连接 |
| 原子热重载 · Atomic hot reload | 配置先构建成不可变快照再一次性切换；构建失败保留旧配置、不写 SQLite |
| 配额预占 · Quota reservation | 日/月调用配额用进程内计数预约，请求热路径不重复扫库；成本预算另由 SQLite 租约账本控制 |
| 请求体大小限制 · Body limits | 普通请求 10MB / 音频 25MB，Content-Length 与 chunked/multipart 读取路径都拦截 |
| 流式透传 · Streaming | SSE 原样转发，自动注入 `stream_options.include_usage`（可用 `stream_include_usage` 开关） |
| 流式终态 · Stream terminal state | 正常完成、总超时、客户端断连、上游截断和协议错误分别记录 `terminal_state`，并导出 Prometheus 计数 |
| Embeddings 转发 · Embeddings | `/v1/embeddings` 统一转发 |
| 语音转写转发 · Transcription | `/v1/audio/transcriptions` 统一转发（multipart） |
| 扩展协议 · Extended protocols | `/v1/responses`（含 SSE）、图像生成、TTS、语音翻译与 Rerank；音频二进制响应与 multipart 上传按原协议处理 |
| 令牌桶限流 · Rate limiting | 按 Provider + Key 维度（内存 / Redis 分布式） |
| 分布式日/月配额 · Distributed quota | Redis Lua 同时检查日/月上限，仅两者都通过时原子递增；Redis 故障回退本地检查 |
| 熔断器 · Circuit breaker | 连续失败自动熔断，冷却后半开放行单个探测，自动恢复 |
| 用量统计 · Usage stats | 按模型/Provider 记录调用数、错误数、token、延迟 |
| SQLite 持久化 · Persistence | 每次调用落库，支持按日汇总 |
| 请求日志与重放 · Request replay | 列表/详情/一键重放，便于回归与排障 |
| 逻辑请求聚合 · Attempt groups | 将故障切换中的多次尝试合并为一条逻辑请求，保留完整 attempt 链 |
| 多模型重放实验室 · Replay lab | 同一历史请求依次重放到多个模型，对比 Provider、延迟、成本与响应 |
| Provider 兼容性矩阵 · Compatibility matrix | 主动探测对话、流式 usage、工具调用、JSON Mode 与 `/models` 端点，结果持久化 |
| Provider 保存前测试 · Pre-save test | 使用新地址与 Key 探测 `/models`，返回延迟、状态码和发现的模型，不写配置 |
| 能力约束式路由 · Capability routing | 控制器会从 tools、JSON Mode、图片输入和 stream 自动推导能力要求，只在兼容候选间切换 |
| 预算预占账本 · Budget ledger | 月预算在调用前按成本上限原子预占，调用后按 usage 结算；未定价模型可 fail-closed，账本支持逐笔对账 |
| 按 Key 成本记账 · Cost accounting | 结合各家 token 单价，按 Key/模型汇总成本 |
| Prometheus 指标 · Metrics | `/metrics` 导出调用、错误、token、延迟、熔断状态 |
| 排障透传 · Observability | 透传上游 `ratelimit-*` / `retry-after`，响应头带 `X-Request-ID` 可对齐请求日志 |
| Web 管理面板 · Admin panel | `/admin` 实时查看 Provider、模型、用量、成本、最近请求 |
| 在线改配置 · Live config | 面板内改 Provider / 模型 / 预算参数，存 SQLite（**不改 config.yaml**），保存即热重载 |
| 网关鉴权 · Gateway auth | 用你自己的 Key 保护入口，不暴露上游 Key |
| 加密密钥存储 · Encrypted secrets | Provider Key 在 SQLite 中加密；虚拟 Key 只存 SHA-256 哈希，明文仅在创建或轮换时返回一次 |
| 可审阅配置发布 · Reviewable config | revision / ETag 防止并发覆盖；先验证、查看 diff，再原子应用 |
| 管理员治理 · Administration | SQLite 管理员、scrypt 密码、12 小时会话、viewer/operator/owner 权限、CSRF 与不可篡改审计日志 |
| Schema 与恢复 · Schema & recovery | 组件 schema 版本登记、旧库升级、新库拒绝旧程序启动；SQLite Online Backup、完整性校验与回滚快照 |
| 结构化可观测 · Structured observability | 默认 JSON 访问日志、请求 ID、Prometheus；可选 OpenTelemetry，缺少依赖时明确告警 |
| SDK 合同测试 · SDK contract | 使用 OpenAI Python SDK 2.x 对 Chat、流式 Chat、Responses、Embeddings 与错误映射做端到端合同验证 |
| 安全容器基线 · Container baseline | 非 root、只读根文件系统、丢弃 Linux capabilities、健康检查、资源与日志轮转限制 |

---

## 快速开始 · Quick Start

```bash
# 1. 安装依赖（建议用虚拟环境）· Install deps (venv recommended)
python -m venv .venv
.venv\Scripts\activate        # Windows；macOS/Linux 用 source .venv/bin/activate
pip install -r requirements.lock.txt   # 推荐：完整可复现版本
# 或 pip install -r requirements.txt   # 开发时使用版本范围
# 可选：启用 Redis 分布式限流时再装（或 pip install "polygate[redis]"）
# pip install -r requirements-redis.txt

# 2. 准备配置 · Prepare config
copy config.example.yaml config.yaml    # Windows
cp config.example.yaml config.yaml      # macOS/Linux
# 编辑 config.yaml，填入你的 Key（或用环境变量 ${DEEPSEEK_API_KEY} 等）
# Edit config.yaml and fill in your keys (or use env vars like ${DEEPSEEK_API_KEY})

# 3. 启动 · Run
python run.py
# 无需真实 Key、使用本地 Mock 的十分钟体验 · self-contained 10-minute demo
python run.py --demo
# 或指定端口 / 配置 · or custom port/config
POLYGATE_PORT=8000 POLYGATE_CONFIG=config.yaml python run.py
```

打开 `http://127.0.0.1:8000/docs` 查看交互式 API 文档。· Open `http://127.0.0.1:8000/docs` for the interactive API docs.

> 💡 配置加载顺序：`POLYGATE_CONFIG` 环境变量 → `config.yaml`（存在则优先）→ `config.example.yaml`。
> 也可以启动后打开 `http://127.0.0.1:8000/admin`，在面板里**在线改 URL / Key**（存 SQLite，不改 `config.yaml`，保存即生效）。

> 🔐 生产环境请设置 `POLYGATE_MASTER_KEY` 为至少 32 字节的随机值。未设置时会自动生成 `polygate.db.master-key`；两者都能让现有数据库继续工作，但环境变量更适合容器和独立备份。

> 🧱 请求体大小限制（防内存被打满）：POLYGATE_MAX_REQUEST_BYTES 默认 10MB（JSON 请求），POLYGATE_MAX_AUDIO_BYTES 默认 25MB（音频上传）。超限直接返回 413；限制按实际读取字节数校验，chunked 编码同样生效。

### Docker

```bash
# 1. 准备配置与密钥 · prepare config and secrets
cp config.example.yaml config.yaml
cp .env.example .env
# 编辑 .env：必须替换管理员密码和 POLYGATE_MASTER_KEY
# config.yaml 中 auth.api_key 可写 ${POLYGATE_GATEWAY_KEY}

# 2. 构建并启动
docker compose up -d --build
```

Compose 默认开启 `POLYGATE_REQUIRE_SECURE=1`，默认凭据、缺少主密钥或缺少独立管理员凭据时拒绝启动。网关只绑定 `127.0.0.1:8000`，公网入口应由 HTTPS 反向代理接管；`config.yaml` 与数据目录 `./data` 通过卷挂载。

需要 Redis 时：

```bash
# 在 .env 中设置 POLYGATE_REDIS_URL=redis://redis:6379/0
docker compose --profile redis up -d --build
```

---

## 配置 · Configuration

`config.example.yaml` 结构 · Structure：

```yaml
db_path: polygate.db             # SQLite：用量持久化 + 配置覆盖（留空则禁用）· persistence & config overrides
stream_include_usage: true       # 流式自动注入 include_usage 统计 token（部分厂商不兼容可关）· stream usage injection
log_retention_days: 0            # 0=永久；>0 清空旧正文并删除旧 calls，保留成本/预算/请求元数据 · content retention
routing:
  capability_mode: strict        # strict 对未声明能力的路由 fail-closed；permissive 仅兼容旧配置
privacy:
  body_view_role: operator       # viewer/operator/owner 可读取请求正文与执行重放
  retain_bodies: true            # false 时只保留元数据、状态、成本与预算关联
limits:                          # 单次逻辑请求的容错预算 · per-request fault-tolerance budget
  total_timeout: 180             # 整个请求（含故障切换重试）的总超时（秒）· total timeout (s)
  max_attempts: 8                # 最多尝试的 Provider × Key 候选数 · max upstream attempts
  retry_backoff: 0.15            # 重试基础退避（秒），带随机抖动，指数封顶 · retry backoff base (s)
budget:                          # 月预算保守预占（不是绝对费用上限）· conservative reservations
  mode: strict                   # strict 对未定价模型 fail-closed；advisory 仅记录
  default_max_output_tokens: 4096
  bytes_per_token: 2.0           # 估算宽度，越小越保守 · smaller values reserve more
  reservation_ttl: 900           # 异常中断预占失效时间（秒）· stale reservation TTL
billing:
  timezone: Asia/Shanghai         # IANA 时区；日/月配额周期边界 · billing boundaries
auth:
  api_key: "change-me"           # 网关入口密钥 · gateway key
  admin_key: ""                  # 管理端口密钥（留空复用 api_key）· admin key

health:                          # 健康检查与熔断 · health & circuit breaker
  enabled: true
  interval: 30                   # 检查间隔（秒）· interval (s)
  failure_threshold: 3           # 连续失败 N 次后熔断 · trip after N failures
  cooldown: 60                   # 熔断冷却（秒）· cooldown (s)

# redis:                          # 可选：Redis 分布式限流 · optional distributed rate limiting
#   url: redis://127.0.0.1:6379/0

pricing:                          # token 单价按每百万；per_* 按请求/图片/秒/字符/文档计价
  deepseek-chat: { input: 2, output: 8 }
  chat-with-request-fee: { input: 2, output: 8, per_request: 0.01 }
  image-model: { per_request: 0.02, per_image: 0.08 }
  tts-model: { per_character: 0.0001 }
  "*": { input: 0, output: 0 }    # 兜底默认价 · fallback price

providers:
  deepseek:
    base_url: https://api.deepseek.com
    api_key: ${DEEPSEEK_API_KEY}   # 支持环境变量 · env var supported
    api_keys: []                    # 多 Key 轮询（可选）· extra keys
    rate_limit: { rate: 10, burst: 20 }   # 令牌桶限流（可选）· rate limiting

models:
  - name: deepseek-chat           # 对外暴露的模型名 · exposed model name
    providers:
      - provider: deepseek
        model: deepseek-chat
        weight: 1
        pricing: { cached_input: 0.5 }    # 路由级价格覆盖模型默认值

  - name: chat-fallback           # 故障切换示例 · failover example
    providers:
      - { provider: deepseek, model: deepseek-chat, weight: 3, capabilities: [stream, tools, json] }
      - { provider: qwen, model: qwen-plus, weight: 1, capabilities: [stream, tools] }

  - name: qwen-text-embedding-v3  # Embeddings 模型 · kind: embeddings
    kind: embeddings
    providers:
      - { provider: qwen, model: text-embedding-v3 }

  - name: whisper-1               # 语音转写模型 · kind: audio
    kind: audio
    providers:
      - { provider: openai, model: whisper-1 }
```

> 📝 **配置优先级**：`config.yaml`（模板，只读）→ 叠加 SQLite 覆盖（`polygate.db`，管理面板写入）。<br>
> 面板里改的 URL / Key **只进 SQLite，不写回 config.yaml**；想恢复 yaml 原值，点面板「重置为 yaml 配置」或调 `DELETE /v1/config`。
>
> Provider Key 在覆盖库中只保存加密密文和版本化引用。旧版本留在 `config_overrides` 中的明文会在启动时迁移；虚拟 Key 的旧 `auth.client_keys` 会迁移为哈希记录。

虚拟 Key 由管理 API/面板创建，支持模型白名单、RPM、TPM、进程内并发上限、响应体上限、日/月调用数、月预算和到期时间。配额与预算内部使用 Key 的稳定 ID，名称仅用于界面和请求日志，因此不同工作区可以安全复用同名 Key。

### 各 Provider 官方 OpenAI 兼容地址 · Provider base URLs

| 厂商 Provider | base_url |
|---|---|
| DeepSeek | `https://api.deepseek.com` |
| 通义千问 DashScope · Qwen | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| 智谱 GLM · Zhipu | `https://open.bigmodel.cn/api/paas/v4` |
| Moonshot Kimi | `https://api.moonshot.cn/v1` |
| OpenAI | `https://api.openai.com/v1` |
| 任意 OpenAI 兼容服务（vLLM/Ollama/one-api 等） | 自定义 · custom |

---

## 管理面板 · Admin Panel

启动后打开 `http://127.0.0.1:8000/admin`。首次启动可设置 `POLYGATE_ADMIN_USERNAME` / `POLYGATE_ADMIN_PASSWORD` 创建 owner；已有管理员使用账号登录。显式管理密钥仍保留为兼容入口，放在高级折叠区。

| 区域 | 能做什么 |
|---|---|
| 总览 | Provider 健康、本进程请求与错误率、Token、近 30 天成本、7 天趋势、可跳转的待处理项 |
| 路由 | Provider 状态、密钥数量、连续失败、限流；新建或编辑模型、多上游权重与能力 |
| 用量与成本 | 模型用量、延迟、每日历史、按 Key / 客户端成本、客户端配额 |
| 请求 | 按逻辑请求聚合、过滤、分页、完整 attempt 链、请求和响应详情 |
| 诊断 | 运行/恢复状态、SQLite/WAL/磁盘水位、Redis 降级、日志保留、升级备份、Provider 兼容性探针与多模型对比 |
| 设置 | Provider 测试与修改、新增 Provider、虚拟 Key 生命周期、预算参数 |
| 治理 | 管理员与角色、配置版本、回滚、审计事件；viewer 只读，operator 可诊断/重放，owner 可发布配置和管理用户 |

账号会话通过 HttpOnly Cookie 持有，写操作要求 CSRF Token。兼容管理密钥可在当前浏览器会话的高级区使用，页面不会把密钥放在接口响应中。生产环境应使用 HTTPS，并配置独立的 `auth.admin_key` 或管理员账号。

---

## API

支持 OpenAI 风格的对话、Responses、图像、语音和 Embedding 协议；不同上游实现细节仍以对应 Provider 为准。把 OpenAI SDK 的 `base_url` 指向网关即可。仓库中的 `tests/test_openai_sdk_contract.py` 使用官方 OpenAI Python SDK 验证本地 Demo 的 Chat、流式 Chat、Responses、Embeddings 与错误响应；这证明网关合同，不替代真实 Provider 验收。

| 方法 Method | 路径 Path | 说明 Description |
|---|---|---|
| GET | `/healthz` | 健康检查 · health check |
| GET | `/readyz` | 就绪检查（至少一个可用 Provider Key）· readiness |
| GET | `/v1/models?kind=chat` | 按类型列出模型；`kind=all` 返回全部，条目含 `polygate_kind` |
| POST | `/v1/chat/completions` | 对话 · chat（支持 `stream: true`） |
| POST | `/v1/responses` | Responses API（支持 SSE 事件流） |
| POST | `/v1/completions` | 旧版补全 · legacy completion（自动转 chat） |
| POST | `/v1/embeddings` | 向量化 · embeddings |
| POST | `/v1/audio/transcriptions` | 语音转写 · transcription |
| POST | `/v1/audio/translations` | 语音翻译 · multipart translation |
| POST | `/v1/audio/speech` | 文本转语音 · streamed binary audio |
| POST | `/v1/images/generations` | 图像生成 · image generation JSON |
| POST | `/v1/rerank` | 文档重排 · rerank |
| POST | `/v1/admin/login` | 管理员账号登录 · admin login |
| POST | `/v1/admin/logout` | 注销会话 · logout |
| GET | `/v1/admin/me` | 当前管理员身份 · current admin identity |
| GET/POST | `/v1/admin/users` | 列出/创建管理员 · list/create users（owner） |
| PATCH | `/v1/admin/users/{id}` | 修改角色、密码、状态 · update user（owner） |
| GET | `/v1/audit` | 分页读取不可变审计事件 · audit events |
| GET | `/v1/config/history` | 配置版本列表 · config history |
| GET | `/v1/config/history/{id}` | 配置版本详情 · config version |
| POST | `/v1/config/rollback` | 原子回滚配置 · atomic rollback（owner） |
| GET | `/v1/status` | Provider 熔断/限流状态 · circuit/rate state（admin） |
| GET | `/v1/config` | 读取可编辑配置，Key 脱敏 · editable config, keys masked（admin） |
| POST | `/v1/config/validate` | 验证配置并返回 diff，无副作用 · validate and diff（admin） |
| PUT | `/v1/config` | 改 Provider / 模型 / 预算参数 → 存 SQLite + 热重载 · update & hot-reload（admin） |
| DELETE | `/v1/config` | 清除 SQLite 覆盖，回到 config.yaml · reset to yaml（admin） |
| POST | `/v1/config/reload` | 重新读 config.yaml 再叠加覆盖 · reload from file（admin） |
| POST | `/v1/providers/{name}/test` | 测试未保存或现有 Provider 的地址与 Key · pre-save provider probe（admin） |
| GET | `/v1/client-keys` | 列出虚拟 Key 元数据，不返回明文或哈希 · list virtual keys（admin） |
| POST | `/v1/client-keys` | 创建虚拟 Key，明文只返回一次 · create virtual key（admin） |
| PATCH | `/v1/client-keys/{id}` | 修改名称、白名单、配额、预算和到期时间 · update virtual key（admin） |
| POST | `/v1/client-keys/{id}/rotate` | 轮换并立即废弃旧 Key · rotate virtual key（admin） |
| DELETE | `/v1/client-keys/{id}` | 软吊销虚拟 Key · revoke virtual key（admin） |
| GET | `/v1/usage` | 实时用量 · live usage（admin） |
| GET | `/v1/usage/history?days=7` | 每日用量历史 · daily history（admin） |
| GET | `/v1/costs` | 近 30 天按 Key / 模型 / 客户端成本 · rolling 30-day cost summary（admin） |
| GET | `/v1/billing/reconcile?days=30` | 请求、attempt、成本、预算租约逐笔对账 · per-request reconciliation（admin） |
| GET | `/v1/requests?limit=50` | 请求日志列表 · request log（admin） |
| GET | `/v1/requests/{req_id}` | 请求详情 · request detail（admin） |
| GET | `/v1/requests/groups?limit=50` | 按逻辑请求聚合的列表 · logical request groups（admin） |
| GET | `/v1/requests/groups/{group_id}` | 完整 attempt 链与最终响应 · group detail（admin） |
| POST | `/v1/requests/{req_id}/replay` | 重放请求 · replay（admin） |
| POST | `/v1/replay-lab` | 同一请求多模型对比重放 · multi-model replay lab（admin） |
| GET | `/v1/compatibility` | 读取最近一次兼容性矩阵 · latest compatibility matrix（admin） |
| POST | `/v1/compatibility/run` | 运行指定探针 · run compatibility probes（admin） |
| GET | `/metrics` | Prometheus 指标 · metrics |
| GET | `/admin` | Web 管理面板 · admin panel |

### 用 openai 官方 SDK 调用 · Use the official OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="change-me",          # 网关密钥，不是上游 Key · gateway key, not upstream key
)
resp = client.chat.completions.create(
    model="deepseek-chat",        # 用配置里的模型名 · model name from config
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

### curl 调用 · curl

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"你好"}]}'
```

### Responses、图像、TTS、翻译与 Rerank · Extended protocols

```bash
# Responses（也支持 "stream": true 的 SSE 事件流）
curl http://127.0.0.1:8000/v1/responses \
  -H "Authorization: Bearer change-me" -H "Content-Type: application/json" \
  -d '{"model":"gpt-responses","input":"解释这个网关的故障切换"}'

# 图像生成
curl http://127.0.0.1:8000/v1/images/generations \
  -H "Authorization: Bearer change-me" -H "Content-Type: application/json" \
  -d '{"model":"gpt-image","prompt":"a minimal green square icon","size":"1024x1024"}'

# TTS：响应是音频二进制，不是 JSON
curl http://127.0.0.1:8000/v1/audio/speech \
  -H "Authorization: Bearer change-me" -H "Content-Type: application/json" \
  -d '{"model":"gpt-speech","input":"你好","voice":"alloy"}' --output speech.mp3

# 语音翻译：multipart/form-data
curl http://127.0.0.1:8000/v1/audio/translations \
  -H "Authorization: Bearer change-me" \
  -F model=whisper-translation -F file=@sample.mp3

# Rerank
curl http://127.0.0.1:8000/v1/rerank \
  -H "Authorization: Bearer change-me" -H "Content-Type: application/json" \
  -d '{"model":"rerank-v1","query":"gateway","documents":["API gateway","travel guide"]}'
```

模型 `kind` 必须与端点匹配：`chat`、`embeddings`、`audio`、`responses`、`images`、`speech`、`translation`、`rerank`。同一个上游模型如需同时暴露对话和 Responses，应配置成两个公开模型名，便于成本、权限和路由独立治理。

### 能力约束式路由 · Capability-constrained routing

在模型级或单个 Provider 路由上声明 `capabilities`，请求要求的能力必须是该路由能力的子集。模型级与路由级能力会合并：

```yaml
models:
  - name: chat-fallback
    capabilities: [stream]
    providers:
      - { provider: deepseek, model: deepseek-chat, capabilities: [tools, json] }
      - { provider: qwen, model: qwen-plus, capabilities: [tools] }
```

网关会自动识别 `stream`、工具调用、JSON Mode、图片输入及 audio modality。也可以显式要求：

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -H "X-Polygate-Require: tools,json" \
  -d '{"model":"chat-fallback","messages":[{"role":"user","content":"查天气"}]}'
```

请求体也可传 `"polygate_requirements": ["tools", "json"]`。控制头与字段只供网关筛选，不会转发给上游。默认 `routing.capability_mode: strict`：未声明能力的旧路由只隐式支持 `stream`，`tools/json/vision` 等能力必须显式声明；临时兼容历史路由时可切换为 `permissive`，此时未声明能力的路由不会参与能力筛选。

### 重放实验室与兼容性矩阵 · Replay lab & compatibility matrix

重放实验室基于请求日志中的 `req_id`，依次调用多个公开模型，并返回 Provider、上游模型、延迟、usage、成本和响应或错误：

```bash
curl http://127.0.0.1:8000/v1/replay-lab \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"request_id":"历史 req_id","models":["deepseek-chat","qwen-plus"],"include_response":true}'
```

实验室最多接受 20 个目标公开模型，强制关闭流式并移除 `stream_options` 以拿到完整 JSON。它不能在同名 alias 内强制指定某个 Provider；Provider 级兼容性由矩阵探测：

```bash
curl -X POST http://127.0.0.1:8000/v1/compatibility/run \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"models":["chat-fallback"],"probes":["chat","stream_usage","tools","json"]}'
```

可用探针为 `chat`、`stream_usage`、`tools`、`json`、`models`；结果持久化后由 `GET /v1/compatibility` 读取。`stream_usage` 成功会归一化为路由能力 `stream`，`models` 只是 `/models` 端点诊断，不作为路由能力。矩阵一次最多执行 200 次上游调用；管理台可在确认 diff 后把成功结果并入对应路由的 `capabilities`。重放和兼容性探测都会产生**真实上游请求与费用**，并绕过虚拟 Key 的配额/预算限制；重放成本以 `replay-lab` 客户端名记账，矩阵属于管理员诊断，不进入虚拟 Key 预算账本。重放会读取历史正文，因此同样要求当前管理员达到 `privacy.body_view_role`；正文策略为 `owner` 时 operator 不能通过重放绕过脱敏。

### 预算账本 · Budget ledger

`auth.client_keys[].monthly_budget` 仍是每个业务方的预算策略。配置 `db_path` 后，预算会走 SQLite 租约账本：请求前按序列化请求体积、`bytes_per_token`、最大输出 token 以及请求中可识别的非 token 单位估算成本上限，使用 `BEGIN IMMEDIATE` 原子检查并预占；请求结束后按上游 usage 和实际计费单位结算。上游未返回 usage 时，按预占上限保守结算。预算租约使用 `synchronous=FULL`，与主账本一致。

`budget.mode: strict` 会在创建预算 Key 的请求使用未定价模型时拒绝调用；`advisory` 只记录并允许调用。两者都不会改变既有 OpenAI 响应结构。由上游实际 usage 超过估算造成的超额会保留在 `actual`、`overage` 和成本明细中，下一次请求再按已结算用量拦截。

该预占是**基于 pricing 的保守估算**，不是精确 tokenizer 或媒体解析器：`per_request`、`per_image`、请求中的字符数、文档数和显式 `duration_seconds` 会计入预占，但无法从普通音频文件可靠推导输入时长，`per_second` 在缺少时长字段时仍可能低估。实际 usage 高于估算时仍可能超过预算，超出部分会计入已用成本。`reservation_ttl` 应大于单次请求的 `limits.total_timeout`，异常中断的租约到期后自动失效。若需要按 token 精确控制，请同时让上游返回 usage（流式建议保留 `stream_include_usage: true`）。

请求日志、成本和预算租约使用共同的 `logical_id`、`req_id` 与 `lease_id` 关联。新成本行记录 `actual`、`estimated` 或 `unreported_usage` 来源及 `pricing_revision`；旧行明确标记 `legacy_unlinked`。对账接口应返回 `unexplained_delta: 0`，发现非零时先停止扩大预算流量：

```bash
curl -H "Authorization: Bearer <admin-key>" \
  "http://127.0.0.1:8000/v1/billing/reconcile?days=30"
```

### 重试、流式终态与计费来源 · Retry and terminal semantics

- 请求校验失败返回 OpenAI 兼容的 422；未知模型返回 404，已配置但没有健康路由的模型返回带 `Retry-After` 的 503。
- 每个尝试记录 `delivery_state`：`not_sent`、`response_started`、`outcome_unknown` 或 `legacy_unknown`。已发送但结果未知的 POST 不会自动跨 Provider 重放，而是返回 `upstream_outcome_unknown`，避免重复执行和重复计费。
- 5xx 会跳过同一 Provider 的剩余 Key；429 会先尝试其他候选，不因单个 `Retry-After` 阻塞可用备份。全部候选 429 时透传最大的合理 `Retry-After`。
- `limits.total_timeout` 覆盖 SSE/二进制流的完整生成过程。超时只发送一个 `service_unavailable/request_timeout` 终态事件，并按无 usage 策略保守记账。
- `billing.timezone` 使用 IANA 时区计算日/月边界，默认 `Asia/Shanghai`，不依赖 Linux 容器本地时区。
- Redis 降级保持可用性优先，但 `/v1/status`、管理台诊断页与 Prometheus 会显示 `available=false`、降级时长、失败次数和最后错误类型；跨进程配额此时存在需要补偿的漂移。

---

## 生产运维 · Production operations

### 安全启动 · Secure startup

生产环境设置 `POLYGATE_REQUIRE_SECURE=1` 后，以下任一条件不满足会拒绝启动：

- `auth.api_key` 非空且不是 `change-me`。
- 已设置至少 32 字符的 `POLYGATE_MASTER_KEY`。
- 已设置至少 10 字符的 `POLYGATE_ADMIN_PASSWORD`（可配不超过 80 字符的 `POLYGATE_ADMIN_USERNAME`），或配置了与入口 Key 不同的独立 `auth.admin_key`。

推荐由 HTTPS 反向代理终止 TLS，容器端口只绑定本机或私网。管理员会话默认 12 小时，可用 `POLYGATE_SESSION_HOURS` 调整；HTTPS 或 `POLYGATE_COOKIE_SECURE=1` 时 Cookie 自动加 `Secure`。

### 在线备份与恢复 · Backup and restore

不要直接复制正在写入的 `polygate.db`。使用 SQLite Online Backup API，生成带 SHA-256、完整性结果和 schema 版本的目录：

```bash
python -m polygate.backup create --db data/polygate.db --output backups/polygate-20261123
python -m polygate.backup verify --backup backups/polygate-20261123

# 先停止 polygate 服务；--force 表示确认已停止
python -m polygate.backup restore \
  --backup backups/polygate-20261123 --db data/polygate.db --force
```

恢复前会自动生成 `*.pre-restore-*` 安全快照，并清理目标库的旧 `-wal/-shm`，再原子替换。主密钥默认不打包；如使用本地主密钥并希望灾备恢复，可显式添加 `--include-master-key` 与 `--restore-master-key`。使用 `POLYGATE_MASTER_KEY` 时，生产环境应在独立密钥管理系统中保存原值。

检测到旧 schema 时，应用会在任何持久化 store 执行迁移前创建并复查在线快照，默认位于 `<db 目录>/backups/schema-upgrades/`；也可用 `POLYGATE_MIGRATION_BACKUP_DIR` 指向独立运维目录。备份或完整性校验失败会拒绝启动。该快照是升级回滚点，不替代异地灾备或主密钥托管。

### Schema、日志与追踪 · Schema, logs and traces

所有持久化组件在 `schema_migrations` 登记版本。旧库会先做迁移前快照，再以只增列/只增表方式升级；如果数据库版本高于程序支持范围、快照失败或完整性校验失败，服务拒绝启动。回退到旧程序前必须恢复对应的迁移前快照，不能假设旧程序能读取已升级的结构。

`log_retention_days > 0` 的维护任务分批清空过期请求/响应正文并删除旧 `calls` 聚合；请求元数据、成本、预算租约和账本事件保留。成功/失败次数、实际清理行数和最后错误可在 `/v1/status`、管理台诊断页和 `polygate_retention_*` 指标中看到。默认值仍为 0，避免擅自删除已有正文；生产环境需要按数据分级确定保留期。

访问日志默认是单行 JSON，`POLYGATE_LOG_FORMAT=text` 可切换文本格式。日志不会记录请求体、Authorization、Cookie 或 API Key。显式设置 `POLYGATE_OTEL_ENABLED=1` 并安装 OpenTelemetry FastAPI instrumentation 后启用 tracing；缺少依赖时只告警，业务继续运行。

### 架构边界 · Architecture boundaries

当前推荐部署边界是**单节点、单个可写 SQLite 数据库**；Redis 可让多个进程共享 RPM、日/月配额和熔断前的准入状态。SQLite 的原子预算与批量写适合单机企业部署，但不支持拿多个节点各自写同一个网络文件系统来伪装水平扩展。PostgreSQL 是后续架构项；当前代码不会把当前存储层谎称为 PostgreSQL-ready。Redis 故障时 RPM 与日/月配额按可用性优先降级，不会阻断全部请求，因此需要严格 fail-closed 配额的业务应配置外部监控和补偿。

更完整的部署、备份、监控与升级步骤见 [运维手册](docs/OPERATIONS.md)。

---

## 目录结构 · Project Structure

```
polygate/
├── run.py                 # 启动入口 · entrypoint
├── pyproject.toml         # 打包 + ruff/mypy/pytest 配置 · packaging & tool config
├── requirements.txt       # 运行依赖 · runtime deps
├── requirements.lock.txt  # 可复现运行依赖锁 · reproducible runtime lock
├── requirements-redis.txt # 可选 Redis 依赖 · optional Redis deps
├── requirements-dev.txt   # 开发/测试依赖 · dev deps
├── requirements-dev.lock.txt # CI 锁文件 · CI lock
├── config.example.yaml    # 配置示例 · example config
├── .env.example           # Compose 安全参数模板 · compose env template
├── Dockerfile             # 容器镜像 · container image
├── docker-compose.yml     # 一键启动 · compose
├── CHANGELOG.md           # 变更记录 · changelog
├── CONTRIBUTING.md        # 贡献指南 · contributing guide
├── .github/
│   ├── workflows/ci.yml   # CI：pytest + ruff + Docker · CI pipeline
│   ├── ISSUE_TEMPLATE/    # Issue 模板 · issue templates
│   └── PULL_REQUEST_TEMPLATE.md
├── polygate/
│   ├── server.py          # FastAPI 应用与路由 · app & routes
│   ├── runtime.py         # 运行时状态 + 热重载 · runtime state & hot reload
│   ├── configstore.py     # 配置覆盖存 SQLite（不改 yaml）· config overrides
│   ├── config.py          # 配置加载 + 环境变量展开 · config loader
│   ├── db.py              # 单连接 + 后台批量写 · shared SQLite & batch writer
│   ├── schema.py          # schema 版本登记与兼容性检查 · schema registry
│   ├── migrations.py      # 迁移前在线快照与启动门禁 · pre-migration backup guard
│   ├── retention.py       # 有界正文过期与会计保留 · bounded retention
│   ├── backup.py          # 在线备份 / 校验 / 恢复 CLI · backup & restore CLI
│   ├── governance.py      # 管理员、会话与审计 · admin governance
│   ├── demo.py            # 本地零 Key 演示环境 · isolated demo
│   ├── telemetry.py       # JSON 访问日志 / 可选 OTel · telemetry
│   ├── providers.py       # Provider 抽象 · provider abstraction
│   ├── router.py          # 权重路由 / 多 Key 轮询 / 故障切换候选 · routing
│   ├── stats.py           # 内存用量统计 · in-memory stats
│   ├── store.py           # SQLite 用量持久化 · usage persistence
│   ├── requestlog.py      # 请求日志与重放 · request log & replay
│   ├── virtualkeys.py     # 虚拟 Key 生命周期 / 哈希存储 · virtual key lifecycle
│   ├── secretstore.py     # Provider 密钥加密与迁移 · encrypted provider secrets
│   ├── cost.py            # 成本记账 · cost accounting
│   ├── budget.py          # 预算预占 / 结算账本 · budget reservation ledger
│   ├── compat.py          # Provider 兼容性结果存储 · compatibility results
│   ├── metrics.py         # Prometheus 指标 · metrics
│   ├── ratelimit.py       # 内存令牌桶限流 · in-memory rate limiting
│   ├── redislimiter.py    # Redis 分布式限流 · distributed rate limiting
│   ├── circuit.py         # 熔断器 · circuit breaker
│   ├── admin.py           # 管理面板资源入口 · console assets
│   ├── web/
│   │   ├── admin.html     # 管理面板结构 · console markup
│   │   ├── admin.css      # 管理面板样式 · console styles
│   │   └── admin.js       # 管理面板交互 · console behavior
│   ├── schemas.py         # 请求模型 · request schemas
│   └── errors.py          # 异常与重试策略 · errors & retry policy
├── docs/OPERATIONS.md     # 生产部署与恢复手册 · operations guide
├── docs/production/       # SLO、对账不变量、故障矩阵、FMEA 与发布门禁 · production gates
├── scripts/
│   └── sqlite_capacity_drill.py # 临时库容量、备份与恢复演练 · SQLite capacity drill
├── examples/
│   ├── client.py          # Python 客户端示例 · client example
│   └── curl.sh            # curl 示例 · curl example
└── tests/                 # 测试 · tests
    ├── test_core.py         # 路由 / 配置展开 / 统计 / 重试策略
    ├── test_ratelimit.py    # 内存令牌桶限流
    ├── test_redislimiter.py # Redis 限流（不可用时自动跳过）
    ├── test_circuit.py      # 熔断三态迁移 + 探测语义
    ├── test_store.py        # SQLite 用量持久化
    ├── test_metrics.py      # Prometheus 指标
    ├── test_cost.py         # 成本记账
    ├── test_requestlog.py   # 请求日志 / 超长响应截断
    ├── test_config_api.py   # 在线配置读写 / 热重载 / yaml 不变
    ├── test_provider_secrets.py # 密钥迁移 / 加密 / 错误主密钥
    ├── test_provider_test.py    # Provider 保存前测试
    ├── test_request_groups.py   # 逻辑请求与 attempt 链
    ├── test_virtualkeys.py      # 虚拟 Key 生命周期
    ├── test_admin_governance.py # 账号 / RBAC / CSRF / 审计 / 回滚
    ├── test_backup.py           # 在线备份、校验与恢复
    ├── test_schema.py           # schema 版本兼容性
    ├── test_migrations.py       # 旧库升级、迁移前备份与恢复回滚
    ├── test_billing_reliability.py # 预算、成本与租约逐笔对账
    ├── test_failure_semantics.py   # 429/401、断连与流总截止
    ├── test_protocol_errors.py     # OpenAI 兼容 404/422/503 错误面
    ├── test_openai_sdk_contract.py # 官方 OpenAI SDK 协议合同
    ├── test_retention.py           # 正文过期不删除会计账本
    ├── test_protocols.py        # Responses / 图像 / TTS / 翻译 / Rerank
    ├── test_failover.py     # 多 Key 401 轮询 / 别名重放
    └── test_e2e.py          # 端到端（Mock 上游）
```

---

## 测试 · Tests

```bash
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements-dev.lock.txt
python -m pytest -q
```

覆盖：配置展开、路由/故障切换、多 Key 401/429 语义、已发送但结果未知时禁止重复执行、流总截止与 `done/timeout/client_disconnected/upstream_error/protocol_error` 终态、限流（内存/Redis）、熔断三态、SQLite 持久化与 schema v1→v4 升级回滚、在线写入期间备份与活跃写连接恢复拒绝、Prometheus、结构化日志脱敏、预算/成本/租约逐笔对账、正文保留、请求日志与 attempt 聚合、Provider 密钥加密/迁移、虚拟 Key 跨工作区同名隔离、账号 RBAC/CSRF/审计/配置回滚，以及 Mock 上游下的对话、Responses SSE、Embeddings、图像、语音转写/翻译/TTS、Rerank 与重放。OpenAI Python SDK 2.41.1 合同测试单独覆盖 Chat、流式 Chat、Responses、Embeddings、404 与 422 错误映射。

测试结果由 CI 动态生成（见上方徽章）；Redis 相关用例在本机未装/未启动 Redis 时自动跳过。

### 单节点容量与发布门禁 · Capacity and release gate

SQLite 容量演练只使用临时目录和合成请求行，不访问 Provider，也不读取生产数据库：

```powershell
python scripts\sqlite_capacity_drill.py --rows 50000 --strict
```

当前证据见 [生产门禁与原始结果](docs/production/README.md)：10,000 与 50,000 条合成请求均完成写入、备份、恢复、完整性和对账，严格门禁通过；100,000 条同步突发两次都失败，各自 200,000 个预期写入中实际完成 102,136 与 104,985，drop 随调度变化。100k 结果表明请求面可能继续返回成功，而请求日志/成本写入已被背压丢弃；第二次复跑还出现 1 条成功请求缺少成本，对账失败。因此发布时必须同时检查 `polygate_sqlite_dropped_writes_total`、`polygate_sqlite_failed_writes_total` 与 `/v1/status.storage_health.writer`，不能只依赖 SQL 对账。

当前门禁结论：本地 Demo/Mock 为 Go；受控单节点试点为 Conditional Go；真实 Provider/真实账单外部生产、Docker/Linux 目标环境与多节点 HA 仍为 No-Go 或未认证。详见 [Go/No-Go 检查单](docs/production/go-no-go-checklist.md)。

*Covers: config expansion, routing/failover, multi-key 401 rotation, rate limiting (memory/Redis), circuit-breaker states & probe semantics, SQLite persistence, Prometheus metrics, cost accounting, request logging & oversized-response truncation, live config editing with hot reload (SQLite overrides, yaml untouched), end-to-end chat (streaming & non-streaming), embeddings, transcription and model-alias replay against a mock upstream.*

---

## 路线图 · Roadmap

- [x] 持久化用量统计 · SQLite persistence
- [x] 限流 · Rate limiting（内存/Redis）
- [x] 健康检查与熔断 · Health check & circuit breaker
- [x] `/v1/embeddings` 转发 · Embeddings
- [x] Web 管理面板 · Admin panel
- [x] 请求日志与重放 · Request log & replay
- [x] 按 Key 成本记账 · Cost accounting
- [x] Prometheus 指标 · Metrics
- [x] `/v1/audio/transcriptions` 转发 · Transcription
- [x] `/v1/responses`（含 SSE）· Responses API
- [x] 图像、TTS、语音翻译与 Rerank · extended OpenAI-style protocols
- [x] Redis 分布式限流 · Distributed rate limiting
- [x] 管理面板在线改配置（SQLite 覆盖，yaml 只读）· Live config editing
- [x] Docker 镜像与 docker-compose · Docker image & compose
- [x] 请求日志保留天数自动清理 · log retention cleanup
- [x] 面板内编辑模型路由、权重与能力 · model route editor
- [x] 面板内创建、撤销和轮换虚拟 Key · virtual key lifecycle
- [x] Provider 保存前连通性测试与配置差异审阅 · connection test & config diff
- [x] 管理员账号、RBAC、CSRF、审计和配置回滚 · governance
- [x] schema 版本、在线备份/恢复、JSON 日志和可选 OTel · operability
- [ ] PostgreSQL 存储适配与多节点无共享 SQLite 写入 · PostgreSQL adapter

---

## 变更记录 · Changelog

完整变更记录见 [CHANGELOG.md](CHANGELOG.md)；贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## License

[MIT](LICENSE)
