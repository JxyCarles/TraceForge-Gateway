# TraceForge-Gateway · 从一次请求讲清两个阶段

**一条 span 为什么可以安全重发？** 从 backend/app.py 的 Handler.do_POST 进入 backend/storage.py 的 ingest。write 开启 BEGIN IMMEDIATE，save 使用联合标识查找记录，比较规范化内容与时间生成的摘要。相同内容直接返回，差异抛出 Conflict。整批校验后 aggregate 按受影响的 trace 刷新统计。可用 tests/test_collector.py 的 test_conflict_rolls_back_new_span 跟踪先插入、随后冲突、整体回滚的顺序。

**后台监控如何避免拖慢业务？** sdk/otel_exporter.py 的 Exporter.export 只把对象交给有界队列，Exporter._send 执行 1.5 秒超时的网络操作并计数。tests/test_foundation.py 同时覆盖真实断连和主动挂起发送线程。正文 opt-in 时，sdk/pii_redactor.py 的 payload 先调用 clean 逐字段脱敏，再按字节裁剪。traceparent 在 backend/storage.py 的 context 校验，gateway/http_adapter.py 的 HttpTool.rpc 将当前请求的上下文传给上游。

**令牌、定义钉扎和人工批准各负责什么？** gateway/mcp_proxy.py 的 Proxy.register 绑定可信工具定义与只读属性，Proxy.issue 签发任务范围和调用预算，Proxy.call 在执行前重新发现定义、验签、检查参数和原子扣减预算。外部读取在调用前就向 event_log 写入污点，gateway/taint_guard.py 的 flagged 补充标记可疑文本。即便模式没有命中，后续写操作仍需 Proxy.approve 批准，实际批准身份由 backend/app.py 的 Handler.operator 核验。

**为何设备动作仍需要对账？** Proxy.call 先提交写入意图，再调用底层，最后保存结果。收到重复请求时，done 可复用结果，pending 表示下游可能已经动作。tests/test_gateway.py 的 test_uncertain_write 在计数加一后主动中断回调，第二次请求观察到 OUTCOME_UNCONFIRMED；这是可以对外承诺的自动重试边界。

**如何定位证据？** tests/test_transport.py 的 test_operator_issue_and_live_upstream 展示两个本地 HTTP 服务如何验证上游定义和转发次数。verify.py 的 main 从真实请求的观察值生成四项审计记录，并绑定运行时源码提交。EdgePulse 的业务回归仍待独立联调。

[Phase 1 验收](acceptance-phase1.md) · [Phase 2 验收](acceptance-phase2.md) · [原始工件](../artifacts/security_audit.json)
