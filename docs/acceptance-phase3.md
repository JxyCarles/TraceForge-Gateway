# Phase 3 · 恢复、回放与 FinOps 验收

本轮以本机 HTTP 工具、固定诊断样例和可计数的模型适配器验证网关。运行不需要云模型或设备。复现时在 TraceForge-Gateway 仓库根目录使用以下命令。

```powershell
$py = 'C:/Users/IUU/anaconda3/envs/daily/python.exe'
& $py -B -m unittest discover -v
& $py -B verify_restart.py
& $py -B verify.py
```

| 验收点 | 观测方式与结果 |
|---|---|
| 慢工具发现与写锁 | 用两个线程分别调用工具和签发能力令牌。测试主动挂起 describe，另一线程完成独立数据库写事务后才允许 describe 返回。语义校验、扣额和账本占位仍在同一短写事务中。 |
| DDL 一致性 | 直接执行 schema.sql 和通过 storage.initialize 建库，逐项比较 sqlite_master 中的表、索引、触发器。测试对事件表执行更新、删除，SQLite 均拒绝。 |
| 强杀与恢复 | 父进程运行 HTTP 诊断工具，独立记录每次请求的子进程 PID 与工具名。原进程依次读取样本、计算峰值、读取阈值，第 3 个结果提交后停在屏障。父进程从独立连接读到 3 个结果才执行 Popen.kill。新进程调用次数依次为 **0、0、0、1、1**，从先前结果得出峰值 31 高于阈值 28。该实验覆盖已提交边界；执行与记账之间的中断仍需下游幂等或对账。 |
| 确定性回放 | 真实 MCP 入口录制三次只读调用，其中两次输入相同、返回序号不同。回放按原出现位置还原，规范化 JSON **3/3 一致，F = 1.0**，没有增加上游调用。第 2 步开始改参，前缀精确复用、只读工具重调一次、写工具被阻断且底层执行零次。 |
| 上下文压缩 | 固定样例含两条用户指令及 15 次轮询，状态依次在线 6 次、超时 4 次、恢复 5 次。按 ByT5 的 UTF-8 字节 token 口径计算序列化内容，full 为 **2577**，sliding_window 为 **574**，rule_summary 为 **786**。摘要保留指令、三段状态的次数和起止时间，较 full 节省 **69.50%**。滑窗只保留末尾四条。上述数字不含聊天模板或实际供应商计费 token。 |
| 语义缓存与路由 | 静态问句改变末尾标点仍命中。同一文本显式设 cacheable=false 连续两次均执行新调用。测试适配器报告 12 个用量单位，命中时返回 12 个节省单位。无效 JSON、低置信度均观察到 small → strong；高危请求直接运行 strong。读回 SQLite span 核查命中和模型档位。 |

### 工程入口与边界

- 业务工作流在步骤结果持久化后继续下一步，使用 EventStore.complete 和 EventStore.resume_workflow。恢复实验使用单个活动执行者。并发写入的序号冲突会返回 Conflict；外部副作用仍应使用已有幂等账本。
- 以 `collector.py --capture-payload` 启用 MCP 正文录制，请求携带有效 traceparent。LLM 或其他受信任 JSON 适配器可使用 Recorder.capture 包装调用。结果落盘前脱敏，回放保真度针对可持久化表示。
- 分叉入口为 `POST /api/v1/traces/{trace_id}/fork-replay`。使用操作员 Bearer 凭证，正文例如 `{"start_step":2,"changes":{"2":{"name":"notes","arguments":{"v":8}}}}`。start_step 从 1 计数，changes 使用绝对步号。只读漂移重调还需 X-TraceForge-Capability 头，并再次通过真实网关的钉扎、配额与权限检查。可附带 strategy 调整后缀 LLM 消息。分叉处理已录轨迹及显式替换的输入，不会从中推导新的业务计划；未匹配的 LLM 或写操作在阻断处停止。
- Python 调用方构造 Router(db, model_family, small, strong)，适配器返回带 answer 和 confidence 的 JSON，可选 usage_tokens。显式确认静态知识时才传 cacheable=True。默认绕过缓存，高危始终绕过。model_family 应标识模型、知识域和策略版本，以隔离缓存。SQLite 保存稀疏词频；查询时用同族文档频率计算 IDF 和余弦，默认阈值 0.92。每次成功路由写入一条实际 OTel span。
- 单测、独立强杀和总验收分别运行。verify.py 复跑单测并再次启动独立强杀脚本，通过门禁后写出同一源码 HEAD 和同一 UTC 生成时间。两个工件在源码提交后生成，便于直接与当前 HEAD 比对。

[强杀、回放和 FinOps 原始数据](../artifacts/phase3_replay_finops.json) · [Phase 2 回归证据](../artifacts/security_audit.json)
