# Phase 2 · MCP 工具网关验收

所有请求经本机 HTTP 入口执行。测试工具使用临时库与可计数的本地回调。独立上游传输用例额外启动第二个 HTTP 服务，观察到注册发现、调用前发现、一次 tools/call、变更后再次发现，四次顺序与预期一致。上游识别到同一 traceparent。

| 防线 | 实测观察 |
|---|---|
| 定义钉扎 | 修改已注册定义的描述后收到 TOOL_POISONING_DETECTED。事件日志有同名记录，底层执行 0 次。 |
| 能力令牌 | 只读令牌申请写工具、参数不符合授权，分别返回 TOOL_NOT_ALLOWED、ARGUMENTS_NOT_ALLOWED。配额 1 时四个并发只读请求中一次执行、三次 QUOTA_EXCEEDED。另测签名不匹配、到期及撤销。 |
| 污点与人工批准 | 只读返回被标记，测试日志触发 INDIRECT_PROMPT_INJECTION_DETECTED。写入挂起，调用方自行批准得到 HTTP 403，操作员批准得到 200。改变参数重新挂起。原参数重试后底层执行次数从 0 变为 1。无触发词的外部读取同样要求批准。 |
| 写操作幂等 | 相同任务、工具、幂等键连续投递两次，结果序号均为 1，底层只执行一次。替换参数收到 IDEMPOTENCY_CONFLICT。模拟执行后回调异常时，重试得到 OUTCOME_UNCONFIRMED，执行次数保持 1。 |

### 使用边界与接口

操作员通过环境变量 TRACEFORGE_OPERATOR_TOKEN 单独配置管理凭证。配置文件由可信启动方维护，格式为包含 url、name、readonly 的 JSON 对象数组，以 --tools-config 指定。每个绑定指向一个可信、无会话、返回 JSON 的 MCP HTTP 上游。当前适配范围为 tools/list 与 tools/call；完整客户端握手、SSE、分页发现及 stdio 不在本次验证范围。

1. 操作员使用 Bearer 管理凭证向 POST /api/v1/capabilities 传入 task_id、allowed_tools、arg_constraints、max_calls、ttl。ttl 为 1 至 300 秒，默认 120 秒。每工具约束使用完整参数对象精确匹配。未配置管理凭证时管理接口关闭。
2. 调用方用能力令牌向 POST /mcp 提交 JSON-RPC tools/call。写操作同时提供 Idempotency-Key。HTTP 200 内的 JSON-RPC error 表示调用被拒绝；调用方应读取 error.message。
3. 操作员通过 GET /api/v1/approvals 复核挂起的任务、工具、参数与幂等键，再向 POST /api/v1/approvals 提交 request_id。授权绑定原令牌、动作、参数及已钉扎定义。批准后由调用方用原请求重试，操作员接口本身不执行工具。

签名密钥默认随网关进程生成，进程重启后须重新签发能力令牌。写账本在转发前持久化 pending，成功后更新为 done。若进程或链路在两者之间中断，需要通过下游结果对账确认。调用成功并已记账的请求可直接取回结果；对不确定状态始终禁止自动重发。钉扎检查依赖上游如实公布定义，无法证明上游程序内部行为与描述一致。

[四项实测的返回值、计数和事件序列](../artifacts/security_audit.json)
