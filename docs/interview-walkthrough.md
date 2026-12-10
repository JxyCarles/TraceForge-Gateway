# TraceForge-Gateway · 从一次请求讲清两个阶段

**一条 span 为什么可以安全重发？** 从 backend/app.py 的 Handler.do_POST 进入 backend/storage.py 的 ingest。write 开启 BEGIN IMMEDIATE，save 使用联合标识查找记录，比较规范化内容与时间生成的摘要。相同内容直接返回，差异抛出 Conflict。整批校验后 aggregate 按受影响的 trace 刷新统计。可用 tests/test_collector.py 的 test_conflict_rolls_back_new_span 跟踪先插入、随后冲突、整体回滚的顺序。

**后台监控如何避免拖慢业务？** sdk/otel_exporter.py 的 Exporter.export 只把对象交给有界队列，Exporter._send 执行 1.5 秒超时的网络操作并计数。tests/test_foundation.py 同时覆盖真实断连和主动挂起发送线程。正文 opt-in 时，sdk/pii_redactor.py 的 payload 先调用 clean 逐字段脱敏，再按字节裁剪。traceparent 在 backend/storage.py 的 context 校验，gateway/http_adapter.py 的 HttpTool.rpc 将当前请求的上下文传给上游。

**令牌、定义钉扎和人工批准各负责什么？** gateway/mcp_proxy.py 的 Proxy.register 绑定可信工具定义与只读属性，Proxy.issue 签发任务范围和调用预算，Proxy.call 在执行前重新发现定义、验签、检查参数和原子扣减预算。外部读取在调用前就向 event_log 写入污点，gateway/taint_guard.py 的 flagged 补充标记可疑文本。即便模式没有命中，后续写操作仍需 Proxy.approve 批准，实际批准身份由 backend/app.py 的 Handler.operator 核验。

**为何设备动作仍需要对账？** Proxy.call 先提交写入意图，再调用底层，最后保存结果。收到重复请求时，done 可复用结果，pending 表示下游可能已经动作。tests/test_gateway.py 的 test_uncertain_write 在计数加一后主动中断回调，第二次请求观察到 OUTCOME_UNCONFIRMED；这是可以对外承诺的自动重试边界。

**如何定位证据？** tests/test_transport.py 的 test_operator_issue_and_live_upstream 展示两个本地 HTTP 服务如何验证上游定义和转发次数。verify.py 的 main 从真实请求的观察值生成四项审计记录，并绑定运行时源码提交。EdgePulse 的业务回归仍待独立联调。

[Phase 1 验收](acceptance-phase1.md) · [Phase 2 验收](acceptance-phase2.md) · [原始工件](../artifacts/security_audit.json)

## 从慢工具发现到崩溃恢复

**System One 能批准工具调用吗？** backend/systemone.py 的 decision_advice 在本地提取“含覆盖指令、含动作措辞、证据完整、动作只读”四个布尔特征，fetch_answers 仅向配置的回环服务发送这些特征及固定问题。原始摘录留在网关。gateway/mcp_proxy.py 的 Proxy.call 在只读结果和污点处置之后才附上建议；服务异常时返回原有只读结果，独立建议端点返回 503。审批仍由网关的污点和 HITL 规则决定。

**工具发现为什么放到事务外？** describe 可能经 HTTP 向上游查询定义。Proxy.call 先检验任务范围和参数，取得描述摘要，再以 BEGIN IMMEDIATE 检查当前钉扎、注册绑定、有效期、撤销状态及调用预算。tests/test_phase3.py 的 test_slow_discovery_allows_other_writer 在发现操作仍挂起时，验证另一笔数据库写入已成功。

**恢复和回放分别读取什么？** replay/event_store.py 的 EventStore.resume_workflow 按提交顺序重建步骤结果；verify_restart.py 的 measure 由父进程计数，因此被杀进程的内存丢失不会抹去调用证据。replay/deterministic_proxy.py 的 Recorder.fork 在 trace 范围内匹配 kind 与规范化输入摘要，重复输入优先选原步骤的结果。漂移只读调用必须再次经过权限检查。

**压缩和缓存在哪里省开销？** replay/compressors.py 的 compress 合并连续相同的轮询观察并保留时间范围。gateway/finops_router.py 的 Router.route 默认绕过缓存；显式静态问答才调用 lookup，以字符三元组的 TF-IDF 余弦比较历史输入。估算节省量来自先前适配器的用量，未知时为零。强模型的输出也须通过 Router.invoke 的 JSON 结构校验。

[Phase 3 实测、使用示例与边界](acceptance-phase3.md)

## 从工业故障追到 50 题门禁

**演示入口。** tools/demo_industrial_closed_loop.py 的 run 在隔离网关上登记两个模拟工具。沿一次 trace_id 可以从 0x0402 证据、污点标记、写操作挂起走到人工批准和幂等重试。backend/app.py 的 Handler.do_POST 为带 traceparent 的 MCP 尝试记录子 span；失败也进入时间轴。操作员批准与工具执行是两个独立动作。

**为什么要保留裸基线？** eval/runner.py 的 exercise 在相同输入、故障位置和上游 HTTP 协议下分别运行两种策略。gateway/chaos_injector.py 的 response 只识别隔离上游收到的显式 X-Chaos-Profile。retry_read 对瞬时读取错误只允许一次重试。写操作继续走能力、审批和幂等账本。verify_restart.py 的 measure 由父进程记录工具调用，因此既能看到重启流程完成，也能发现已做步骤被重复执行。

**怎样判断图表有证据？** eval/scorer.py 的 summarize 逐类使用实际完成题目作为分母。backend/dashboard.py 的 read 从 SQLite 查询事件、配对批次及成本统计。frontend/console.js 的 timeline、matrix、approvals 分别渲染时间轴、逐题对照和审批。tools/browser_smoke.py 的 smoke 用真实浏览器操作页面并检查数据库；受控的浏览器审批测试使用数据库快照。

**如何描述这次工业验证？** 故障码、采样序列与日志是固定模拟输入，网关、数据库、进程、浏览器和 Linux 容器实际运行。缓存节省单位取自已记账的适配器用量；本次 50 题本地模拟没有云模型账单。Docker 的短时健康空闲采样不能代表生产负载峰值。

[Phase 4 数字、口径、启动与复现](acceptance-phase4.md)
