# Polygate 生产化门禁

状态日期：2026-11-25
代码基线：`821413f6f61e10e1d3416ad2bf131837791e1710` 之上的当前工作树
外部预算：0 元，未调用真实 Provider

## 当前结论

| 范围 | 结论 | 原因 |
|---|---|---|
| 本地 Demo 与开发联调 | Go | 自动化测试和本地 Mock 路径可运行 |
| 受控单节点试点 | Conditional Go | P0 代码路径已有可重复测试；仍需目标 Linux、真实 Provider 和运营 SLO 证据 |
| 带真实预算的外部生产 | No-Go | Provider 协议、真实账单、Docker、跨进程 Redis 和长期稳定性未认证 |
| 多节点高可用 | No-Go | 未实现 PostgreSQL 适配，禁止多节点共写 NFS/SMB SQLite |

“Conditional Go”只允许本地或受控网络内的 Mock、Demo、临时 SQLite 和脱敏数据，不代表真实供应商生产认证。

## 已关闭的生产化缺口

- 流式延迟、全流总截止、超时/截断/断连终态和 `terminal_state` 可观测。
- OpenAI 兼容 422/404/503 错误面，官方 Python SDK 的 Chat、流式 Chat、Responses 和 Embeddings 合同测试。
- 预算 `strict|advisory`、未定价模型 fail-closed、无 usage 保守估计、逐笔请求/成本/租约关联和幂等结算。
- 已发送但结果未知的请求不跨 Provider 重试；5xx 跳过同 Provider 剩余 Key；429 优先尝试替代候选。
- 自动 schema 升级前备份、manifest/SHA-256/完整性校验、失败拒绝启动和有界正文保留。
- Redis 降级状态、计费 IANA 时区、SQLite/WAL/磁盘/写队列指标和诊断页。

## SQLite 容量证据

演练脚本：`scripts/sqlite_capacity_drill.py`。它使用真实 `BatchWriter`、`RequestLog`、`CostTracker`、Online Backup API 和恢复命令，但请求由本地循环预生成，不代表真实网络或 Provider 吞吐。

| 合成请求 | 预期写操作 | 实际写操作 | dropped | DB 大小 | 备份 | 恢复 | 门禁 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 10,000 | 20,000 | 20,000 | 0 | 7.26 MiB | 0.103 s | 0.175 s | Pass |
| 50,000 | 100,000 | 100,000 | 0 | 36.34 MiB | 0.332 s | 0.774 s | Pass |
| 100,000 同步突发 #1 | 200,000 | 102,136 | 97,864 | 37.11 MiB | 0.335 s | 0.787 s | Fail |
| 100,000 同步突发 #2 | 200,000 | 104,985 | 95,015 | 38.16 MiB | 0.345 s | 0.756 s | Fail |

原始结果在 `docs/production/evidence/`。每次合成请求产生 request + cost 两个写入操作；100k 两次合计应写 200,000 个操作，实际写操作数在不同复跑中为 102,136 与 104,985，drop 数也随调度变化，说明超过背压边界后不是稳定容量，而是近似队列上限的随机丢失。第一次保留了 51,068 条 requests 和 51,068 条 costs；第二次留下 52,493 条 requests、52,492 条 costs，对账报出 1 条成功请求缺少成本。

因此 `polygate_sqlite_dropped_writes_total` 和 `/v1/status.storage_health.writer` 必须成为发布门禁。SQL 对账可以发现“一侧写入成功、另一侧丢失”的缺口，但无法发现 request 与 cost 两条写入同时丢失的记录；不能把 `reconcile.ok=true` 当成写队列未丢数据的证明。

## 仍阻止真实生产 Go 的证据缺口

- DeepSeek、Qwen、GLM、Kimi、OpenAI、Cohere 的真实 Chat/stream/usage/tools/JSON/Retry-After/idempotency 行为均为未执行。
- Docker/Compose、非 root、只读根文件系统、SIGTERM、volume 写入和镜像 digest 未在当前 Windows 主机验证。
- Redis 服务不可用，跨进程配额降级、恢复和漂移窗口只有单进程 Mock 证据。
- 未做 24 小时持续负载、真实磁盘降速/写满、100 万行以上数据库和异地备份恢复。
- 真实 Provider 控制台账单未与网关注释用量逐笔核对。

## 门禁产物

- `slo-error-budget.md`
- `budget-reconciliation-invariants.md`
- `failure-injection-matrix.csv`
- `provider-compatibility-matrix.csv`
- `fmea-risk-register.csv`
- `go-no-go-checklist.md`

复跑容量演练：

```powershell
python scripts\sqlite_capacity_drill.py --rows 50000 --strict
```

该命令只使用临时目录，不访问 Provider，不读取生产数据库。
