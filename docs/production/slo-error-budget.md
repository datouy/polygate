# Polygate 单节点试点 SLO 与错误预算

状态：试点门禁草案；本文件不是“已经达到生产 SLO”的声明。
测量窗口：滚动 30 天。
业务时区：`Asia/Shanghai`；时间戳仍以 UTC/epoch 存储。

## SLI 边界

一次请求从鉴权开始，到非流式响应完成或 SSE 收到唯一终态为止。客户端参数错误、客户端主动取消和 Provider 业务限流要单独分桶，不能混入网关成功来隐藏网关故障。预算、流式终态、SQLite 写入是可解释性硬门禁，不拿可用性错误预算交换。

## 首批 SLO

| ID | SLI | 试点目标 | 计算口径 | 当前状态 |
|---|---|---:|---|---|
| SLO-1 | 网关可用性 | 99.9% | 网关责任 5xx/504、启动失败、无终态连接为坏；客户端 4xx 与上游 429 单列 | 指标存在，生产聚合未接 |
| SLO-2 | 流式终态 | 100% | `response.terminal_state` 为 `done` 或唯一错误终态 | Mock 已验证 timeout、client_disconnected、upstream_error、done |
| SLO-3 | 账本完整性 | 100% 可解释 | 成功请求有成本行；无 usage 为 `estimated`；`/v1/billing/reconcile.ok=true` | 自动化与 50k 临时库通过 |
| SLO-4 | SQLite 持久写 | ≥99.99% | `written/(written+failed+dropped)`，flush timeout 单列 | 10k/50k 为 100%；100k 同步突发发生 drop，门禁 Fail |
| SLO-5 | 备份可恢复 | 100% | 最近 24h manifest SHA-256、integrity、恢复演练均成功 | 小库与 50k 合成库通过；异地与 24h 调度未验证 |
| SLO-6 | 管理面延迟可信 | 100% | 单请求延迟不是 epoch 量级，流总耗时受 deadline 约束 | 回归与慢流测试通过 |
| SLO-7 | 网关自身额外开销 | 建立基线 | 需要上游 headers/first-byte 与端到端分离；排除 Provider 时间 | 尚未建立生产基线 |

## 错误预算

30 天 99.9% 可用性允许：

```text
30 × 24 × 60 × (1 - 0.999) = 43.2 分钟 = 43 分 12 秒
```

- 消耗超过 50%：冻结非 P0 发布，检查最近部署、Provider 5xx/429 和 SQLite 指标。
- 消耗达到 100%：停止带真实预算的流量扩张，只允许修复、回滚和容量隔离。
- SLO-2、SLO-3、SLO-4 任一跌破 100%：立即 No-Go，不占用错误预算。

## 告警分级

| 级别 | 条件 | 动作 |
|---|---|---|
| P0 | 5 分钟网关 5xx > 5%；1 分钟 SQLite drop/fail 增长；预算结算失败；流式静默截断 | 停止扩量、保留 DB 与日志、按 request ID 对齐时间线 |
| P1 | 15 分钟 5xx > 1%；对账非零；Redis 降级 > 5 分钟；备份超过 24h | 1 小时内响应，冻结发布 |
| P2 | P95 偏离、WAL 增长、Provider 无替代、容量接近门禁 | 下个维护窗口处理 |

告警字段可包含 model、provider、client、request_id、status、latency、schema/部署 revision；不得包含请求正文、Authorization、Cookie、Provider Key 或生产数据库内容。
