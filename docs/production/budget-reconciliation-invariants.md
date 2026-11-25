# 预算与成本对账不变量

预算模式：`strict` 对未定价且带预算的请求 fail-closed；`advisory` 允许调用并把未定价暴露为风险。两种模式都不能把估算称为绝对费用上限。

`pricing.input` 与 `pricing.output` 只接受有限的非负数；NaN、无穷值、负数和不可解析文本会使配置验证或启动失败。

## 账务对象

- 一个逻辑请求有 `logical_id`。
- 每次上游尝试有唯一 `req_id`，并归属同一 `logical_id`。
- 受预算约束的逻辑请求在建流前有一个 `lease_id`。
- 每笔成本使用 `req_id + logical_id + lease_id` 关联，并记录 `cost_source` 与 `pricing_revision`。
- `budget_events` 只追加，不更新历史事件。

## 必须自动验证的不变量

1. 同一逻辑请求的多个 attempt 共享一个 `logical_id`，但每个 attempt 的 `req_id` 唯一。
2. 新预算租约只允许从一个可计费逻辑请求创建；租约写入与 `reserved` 事件在同一事务提交。
3. `actual` 成本使用上游 usage；无 usage 时成本行来源必须是 `estimated`，金额不得低于当次预占。
4. `strict` 下未定价模型不进入上游；`advisory` 可以进入，但必须能从成本来源和 pricing revision 看出异常。
5. 第二次 `settle/release` 是幂等 no-op，不新增结算事件，不改变金额。
6. 对已关联账本，`SUM(costs.cost WHERE lease_id!='')` 必须等于 `SUM(budget_leases.actual_cost WHERE state='settled')`。
7. 成功的可计费请求不得缺少成本行；已结算正金额租约不得缺少成本行。
8. 旧数据允许 `legacy_unlinked`，但必须单列；不能把旧数据缺失伪装成零差异。
9. 写队列 `dropped/failed` 是账本外风险：没有进入 SQLite 的写入无法被 SQL 对账发现，必须由指标和发布门禁阻断。

## 实际费用的边界

```text
reserve = estimate(prompt_bytes, bytes_per_token, max_output_tokens, pricing)
actual  = upstream_usage × pricing_revision
overage = max(0, actual_or_estimate - monthly_limit)
```

估算不使用 Provider tokenizer，且不覆盖图片、音频时长、阶梯价、缓存价或币种换算。实际 usage 超过估算时，本次请求仍可能超额；系统保证的是超额可见、下一次准入受已结算金额约束，而不是“本次请求绝不会突破预算”。

## 已有验证

- `tests/test_billing_reliability.py`：0.001 预算请求实际成本 10.0 的 overage、无 usage 的 estimated 行、未定价 fail-closed、重复结算幂等、零 unexplained delta。
- `tests/test_core.py`：上海业务月边界与非法 IANA 时区拒绝。
- `docs/production/evidence/sqlite-capacity-*.json`：临时库请求/成本行计数、备份恢复后对账。

## 对账失败时

1. 停止提高预算和流量，保留原库、WAL、备份和请求 ID。
2. 调用 `/v1/billing/reconcile?days=30`，按 `missing_request_rows`、`successful_requests_without_cost`、`settled_leases_without_cost`、`duplicate_settlements` 和 `unexplained_delta` 分型。
3. 若 `SQLite dropped/failed` 同时增长，先修磁盘/队列；不要通过补零或删账恢复绿色。
4. 修复后使用临时库重放合成故障，并比较 Provider 控制台账单，才恢复真实预算流量。
