# Polygate Go/No-Go 发布检查单

每次发布复制本文件，记录日期、commit、镜像 digest、操作者和证据链接。任何关键项为 No，都不得把范围扩大为真实 Provider 生产。

## 当前结论（2026-11-25）

- [x] 本地 Demo、Mock 和临时 SQLite 可用于受控联调。
- [x] P0 流式计时、总截止、重试不确定性、预算定价门禁和逐笔关联已有自动化证据。
- [x] 10k 与 50k 合成请求的写入、备份、恢复和对账通过。
- [ ] 100k 同步突发通过；实测发生 dropped，当前为 Fail。
- [ ] 真实 Provider 认证、官方账单和 Docker/Linux 运行通过。
- [ ] 多节点高可用通过。

## 发布身份与回滚

- [ ] 记录 commit、tag、镜像 digest、Python 与依赖版本。
- [ ] 上一版本源码或镜像可从受控制品库启动。
- [ ] 发布前在线备份成功，记录 manifest SHA-256 与 `integrity_check=ok`。
- [ ] 主密钥由外部秘密系统保存，未进入 Git 或聊天记录。
- [ ] 已确认新 schema 对旧程序的兼容策略，或记录恢复停机窗口。
- [ ] 回滚在临时环境实际执行，不只看文档。

## 协议与客户端

- [x] OpenAI Python SDK 2.41.1 的 Chat、流式 Chat、Responses、Embeddings 通过本地 Demo。
- [x] 缺 `model`、空 `messages`、未知 model、已知但不可路由 model 的错误体通过合同测试。
- [x] SSE 正常 done、总超时、客户端断连和传输截断有唯一终态。
- [x] 图像、TTS、转写、翻译、Rerank 有本地原始 HTTP 测试。
- [ ] 上述协议通过每个目标真实 Provider。

## 预算与账务

- [x] request/attempt/lease/cost 可用共同键追溯。
- [x] 无 usage 有 `estimated` 成本，金额不低于预占。
- [x] 未定价的严格预算请求在调用上游前拒绝。
- [x] 重复结算幂等，成功请求与成本行对账为零 unexplained delta。
- [ ] 真实 Provider 控制台账单与网关 estimate/actual 逐笔核对。
- [ ] 超额告警进入实际值班渠道。

## 可靠性与数据

- [x] 5xx、401、403、429、400/404/422、连接不确定结果、慢流、截断和断连有本地终态测试。
- [x] SQLite queue/drop/fail/flush timeout、WAL、磁盘和保留状态可从状态接口与指标读取。
- [x] 自动迁移前备份、校验失败拒绝启动、恢复失败保留当前库。
- [x] 在线写入期间备份与活跃写连接恢复拒绝有测试。
- [ ] 目标 Linux 磁盘降速、写满、只读卷、SIGTERM 和重启恢复。
- [ ] 24 小时持续负载与 100 万行分级容量。

## 安全与运营

- [ ] secure mode、管理员、入口 Key、指标和备份访问边界已在目标网络验收。
- [ ] Provider Key 轮换、管理员撤销和泄露响应实际演练。
- [ ] 备份按 24h 校验并复制到不同故障域。
- [ ] SLO 仪表盘、告警分级、值班人和事故模板已启用。
- [ ] 每个公开模型至少有两个独立 Provider/Key 路由，或有书面单点接受。

## 签核

| 角色 | 姓名 | 结论 | 日期 | 证据 |
|---|---|---|---|---|
| 技术负责人 | 待填 | 受控试点 Conditional Go；真实生产 No-Go | 2026-11-25 | `docs/production/README.md` |
| 质量负责人 | 待填 | 真实生产 No-Go | 2026-11-25 | 真实 Provider、Docker、100k 门禁未通过 |
| 交付负责人 | 待填 | 真实生产 No-Go | 2026-11-25 | 外部授权与目标环境证据缺失 |
