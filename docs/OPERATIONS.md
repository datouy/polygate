# polygate 生产运维手册

本手册面向单节点或单主写节点的企业部署。目标是让升级、备份、恢复、排障和容量判断都有明确步骤，而不是依赖运行中直接复制数据库。

## 1. 部署边界

- 支持：单个 polygate 服务实例，或共享一个 SQLite 数据库的受控进程组；Redis 提供跨进程 RPM、日/月配额和预算之外的准入共享。
- 不承诺：多个节点通过 NFS/SMB 共同写同一个 SQLite 文件来实现高可用。
- 不承诺：当前存储层可直接切换 PostgreSQL。该适配需要独立迁移、事务和测试。
- Redis 失效时，RPM 与日/月配额按可观测的可用性优先策略降级；预算账本仍以 SQLite 为准。

## 2. 生产启动检查

### 2.1 密钥与环境变量

生成随机值：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

至少设置：

| 变量 | 作用 |
|---|---|
| `POLYGATE_REQUIRE_SECURE=1` | 拒绝默认入口 Key、缺少主密钥和缺少独立管理凭据的启动 |
| `POLYGATE_MASTER_KEY` | Provider 加密密钥；secure mode 至少 32 字符，必须稳定保存到独立秘密管理系统 |
| `POLYGATE_ADMIN_USERNAME` | 首次引导 owner 用户名，默认 `admin` |
| `POLYGATE_ADMIN_PASSWORD` | 首次引导 owner 密码，至少 10 字符 |
| `POLYGATE_DB_PATH` | SQLite 路径；容器中应位于持久卷 |
| `POLYGATE_REDIS_URL` | 可选；由环境变量覆盖配置文件中的 Redis URL |
| `POLYGATE_LOG_FORMAT` | 默认 `json`；可设 `text` |
| `POLYGATE_OTEL_ENABLED` | 可选；设为 `1` 且安装 instrumentation 后启用 tracing |
| `FORWARDED_ALLOW_IPS` | 信任的 HTTPS 反向代理地址；只填真实代理 IP，避免客户端伪造转发头 |

`POLYGATE_MASTER_KEY` 一旦用于加密 Provider Key，就不能随意更换。轮换前应先导出/重录所有 Provider Key，再用新密钥重新写入；直接替换会让旧密文无法解密。

### 2.2 配置检查

```bash
cp config.example.yaml config.yaml
# 编辑 providers、models、pricing；入口 Key 可写 ${POLYGATE_GATEWAY_KEY}
python -c "from polygate.config import load_config; load_config('config.yaml'); print('config ok')"
```

Compose 默认只绑定 `127.0.0.1`。将 HTTPS 反向代理放在前面，并把上游流量、管理员入口和指标入口分别施加网络访问控制。不要直接把 `/metrics` 或 `/admin` 暴露到公网。

### 2.3 启动与就绪

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

`healthz` 表示进程可服务；`readyz` 还会验证至少一个可路由 Provider Key。首次启动后登录 `/admin`，创建 operator/viewer 账号并吊销不再需要的兼容 admin key。

## 3. 十分钟体验与验收

不使用真实密钥：

```bash
python run.py --demo
```

演示模式使用独立临时数据库和本地 Mock 上游，覆盖统一对话、故障切换、能力路由、多模型重放、Embedding、Responses、图像、TTS、翻译和 Rerank。打开 `/admin` 按五步体验卡执行，并在“请求”页查看逻辑请求与 attempt 链。

## 4. 备份与恢复

### 4.1 创建

```bash
python -m polygate.backup create \
  --db data/polygate.db \
  --output backups/polygate-$(date +%Y%m%d-%H%M%S)
```

备份目录包含：

- `polygate.db`：SQLite Online Backup API 生成的一致性快照。
- `manifest.json`：格式版本、创建时间、文件大小、SHA-256、`integrity_check:ok` 和组件 schema 版本。
- `master-key`：仅在显式 `--include-master-key` 时出现，权限尽量设为 `0600`。

校验：

```bash
python -m polygate.backup verify --backup backups/polygate-20261123
```

建议把备份复制到不同的故障域，并执行定期恢复演练。只验证备份文件存在，不等于备份可恢复。

### 4.2 恢复

1. 停止 polygate 服务。
2. 确认恢复目标是正确环境的数据库。
3. 执行：

```bash
python -m polygate.backup restore \
  --backup backups/polygate-20261123 \
  --db data/polygate.db \
  --force
```

命令先校验 SHA-256 与 SQLite 完整性，再为当前库生成 `*.pre-restore-*` 快照。目标库有活跃写连接时会拒绝恢复。替换完成后再次运行 `integrity_check`，启动服务后检查 `/readyz`、请求日志、配置版本与虚拟 Key。

如果备份使用本地主密钥并显式包含，只有同时确认要恢复该密钥时才添加 `--restore-master-key`。环境变量主密钥应单独从秘密管理系统恢复，不能为了省步骤把明文写进 Git。

## 5. 升级流程

1. 运行备份和 `verify`。
2. 在预发布库执行当前测试：`python -m pytest -q`。
3. 停止服务，替换镜像/代码，保留 `data/` 目录。
4. 启动并等待健康检查通过。
5. 检查启动日志中的 schema 版本；旧库会自动登记/升级，新库被旧程序打开时会明确拒绝。
6. 执行 `/readyz`、一个低成本对话请求、请求日志查询和管理员审计查询。
7. 若失败，停止服务并按“恢复”步骤回退。

## 6. 可观测性与告警

默认 JSON 访问日志字段：`request_id`、`method`、`path`、`status`、`latency_ms`、`client_ip`、`user_agent`、`event`。请求体、Authorization、Cookie 和 API Key 不会被写入访问日志。

应用自身的 JSON 访问日志已替代 Uvicorn 默认 access log。若反向代理位于宿主机或另一个容器，请把 `FORWARDED_ALLOW_IPS` 设为该代理的真实地址；它只应信任受控代理，不应无条件信任公网来源。

关键 Prometheus 指标：

| 指标 | 建议动作 |
|---|---|
| `polygate_up` | 持续为 0 时检查进程和健康检查 |
| `polygate_requests_total` | 按模型/Provider/状态观察错误率 |
| `polygate_errors_total` | 与请求总量比较，定位上游或客户端错误 |
| `polygate_request_duration_seconds` | 关注 P95/P99 长尾；客户端可用 `/v1/status` 查看进程内分位 |
| `polygate_provider_circuit_state` | 熔断打开时检查 Provider Key、429/5xx 与网络 |
| `polygate_sqlite_dropped_writes_total` | 大于 0 说明写队列或磁盘无法跟上，立即检查磁盘与写入压力 |
| `polygate_sqlite_failed_writes_total` | 大于 0 说明写入失败；检查锁、磁盘和约束错误 |
| `polygate_sqlite_flush_timeouts_total` | 大于 0 说明读等待队列超时 |
| `polygate_sqlite_queue_size` | 持续高水位时扩容或拆分写入路径 |
| `polygate_budget_settle_errors_total` | 预算结算失败；检查 SQLite 与租约 |
| `polygate_budget_release_errors_total` | 失败请求释放租约异常 |

建议对 5xx 比例、429 比例、熔断打开、SQLite drop/fail、磁盘剩余空间、备份是否按时完成和证书过期设置告警。

## 7. 容量与负载检查

不要只看 pytest 通过。发布前至少运行一段可重复的并发烟测，记录：

- 请求数、并发数、持续时间。
- 2xx/4xx/5xx 数量与错误率。
- P50/P95/P99 延迟。
- SQLite queue、drop、failed、flush timeout。
- CPU、内存、磁盘 I/O 与容器重启次数。

SQLite 写入队列有上限；当磁盘阻塞时，系统会优先保持请求面可用并计入 dropped。看到 dropped 或 failed 后不能把它当作“正常高负载”，应调整磁盘、批量大小或部署边界。

## 8. 安全事件响应

- 管理密泄露：立刻停用相关管理员、吊销其会话，轮换入口 Key，检查审计日志。
- Provider Key 泄露：在 Provider 侧撤销，重新写入加密密钥，确认旧配置版本已清理。
- 数据库泄露：旋转主密钥和所有 Provider Key；审计日志不可修改不代表可以被公开。
- 错误恢复：不要删除 `*.pre-restore-*`；先保留现场，再按备份 manifest 与请求 ID 对齐时间线。
