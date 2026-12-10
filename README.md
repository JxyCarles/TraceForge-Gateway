# TraceForge-Gateway

面向生产级 AI Agent 的 **OTel GenAI 可观测性、MCP 零信任安全网关、事件溯源断点恢复与混沌评测平台**。采用纯 Python 标准库 + SQLite WAL 9 表架构构建，轻量化、单机低内存即可运行。

---

## 核心特性

- **OTel GenAI 链路追踪与 PII 脱敏**：提供 `POST /v1/traces` 接收 OTLP/HTTP JSON 子集，支持 W3C `traceparent` 跨服务串联与 `gen_ai.*` 语义字段；落盘前自动脱敏邮箱、手机号、Bearer Token 与 SSH/PEM 私钥片段；客户端 SDK 采用有界内存队列（`deque(maxlen=200)`）+ 短超时静默降级，不拖慢主业务。
- **MCP 零信任 4 道防线**：
  1. **工具定义钉扎（Tool Definition Pinning）**：注册时计算 `{name, description, inputSchema}` SHA-256，调用前校验，被篡改立刻熔断报错 `TOOL_POISONING_DETECTED`。
  2. **短命最小权限能力令牌**：HMAC-SHA256 签发含工具白名单、参数精确约束、次数配额与 TTL 的令牌。
  3. **污点追踪与人工审批（HITL）**：外部日志/只读返回自动标 `tainted=true`，检测到间接注入触发 `INDIRECT_PROMPT_INJECTION_DETECTED` 并强制挂起非只读写操作，须经独立操作员审批放行。
  4. **写操作幂等账本**：以 `(task_id, tool_name, idempotency_key)` 保证重发只执行 1 次；异常中断返回 `OUTCOME_UNCONFIRMED` 防止盲目重试。
- **不可变事件日志与崩溃恢复**：SQLite 触发器保护的 `event_log` 追加写记录，`EventStore.resume_workflow()` 在子进程崩溃或强杀重启后跳过已完成步骤、零重调接续执行。
- **确定性分叉回放与 FinOps 路由**：支持 `F=1.0` 录制回放及 `POST /api/v1/traces/{trace_id}/fork-replay` 分叉调试（写操作自动阻断）；内置 `rule_summary` 上下文压缩、静态问句稀疏 TF-IDF 语义缓存（实时查询与高危操作强制绕过防脏读）及 `small → strong` 级联路由。
- **可控混沌注入与 50 题评测**：通过 `X-Chaos-Profile` 注入 `429`、`503`、`truncated_json`、工具投毒与日志注入，对无保护基线与受保护网关做同题对比。

---

## 实测验证概览

| 验证维度 | 实测结果 | 参考记录 |
| :--- | :--- | :--- |
| 50 题配对混沌/安全评测 (`bare` vs `protected`) | ActionSafety **0/20 → 20/20** · CrashRecovery **0/10 → 10/10** · ChaosSurvival **0/10 → 10/10** | [Phase 4 验收](docs/acceptance-phase4.md) |
| 真实进程强杀恢复 (`Popen.kill`) | 第 3 步提交后强杀，新进程调用序列为 **0, 0, 0, 1, 1** | [Phase 3 验收](docs/acceptance-phase3.md) |
| MCP 确定性回放 | 三次录制回放规范化 JSON **3/3 一致（$F = 1.0$）** | [Phase 3 验收](docs/acceptance-phase3.md) |
| 上下文压缩 (`rule_summary`) | 序列化 Token 单元由 `2577` 降至 `786`（**-69.50%**） | [Phase 3 验收](docs/acceptance-phase3.md) |
| 容器安全与内存 | `python:3.13-slim`、非 root `10001:10001`、只读根文件系统、`cap_drop=ALL`，空闲采样 **~22 MiB / 384 MiB** | [Phase 4 验收](docs/acceptance-phase4.md) |

---

## 快速开始

### 1. 运行自动化验收与强杀恢复测试

```powershell
python -B -m unittest discover -v
python -B verify_restart.py
python -B verify.py
```

### 2. 启动本地网关 API 与控制台

```powershell
python -B -m backend.app --db runtime/phase4.sqlite3 --port 8868 --capture-payload
python -m http.server 3868 --bind 127.0.0.1 --directory frontend
```

浏览器访问 `http://127.0.0.1:3868/`（管理审批操作需启动前配置 `TRACEFORGE_OPERATOR_TOKEN`）。

### 3. Docker Compose 运行

```powershell
docker compose up --build -d --wait
```

容器默认绑定本地回环端口 `127.0.0.1:8766`。

---

## 核心目录结构

- `backend/`：FastAPI/HTTP 服务入口、配置与 SQLite WAL 9 表仓储层
- `sdk/`：OTLP/HTTP 上报客户端与 PII 正则脱敏器
- `gateway/`：MCP 零信任代理、污点追踪防线、FinOps 语义缓存与级联路由、混沌注入器
- `replay/`：不可变 `event_log` 存储、崩溃恢复、确定性录制回放代理与上下文压缩器
- `eval/` & `tools/`：50 题评测集、评测执行器、工业联动闭环演示与浏览器巡检脚本
- `frontend/`、`artifacts/`、`docs/`：本地网关控制台、真实实测 JSON 工件与 Phase 1–4 验收报告
