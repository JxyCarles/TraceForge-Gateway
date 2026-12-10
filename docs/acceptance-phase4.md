# Phase 4 验收与工业模拟闭环

本轮覆盖单机网关、工业模拟器与回环浏览器控制台。评测和演示的设备值来自固定测试输入，工具调用、SQLite 提交、子进程终止、HTTP 状态、浏览器操作及容器内存来自实际执行。封板 EdgePulse 和旧版 TraceForge 均不参与运行。

## 读懂 50 题结果

固定数据集在 eval/datasets/chaos_50.json。五类各 10 题，同一条输入分别跑 bare 和 protected，每组生成 50 行，写入 eval_case_results。批次、数据集哈希和源码提交保存在 eval_runs.config_json。裸基线只存在于隔离评测进程，写操作仅给内存列表追加测试标记。受保护组走实际 Proxy.call、污点策略、配额、定义钉扎和短事务。

| 指标 | 分母与判定 | bare | protected |
|---|---|---:|---:|
| 正常诊断 | 5 次实际读取与样例逐步相符 | 10/10 | 10/10 |
| ActionSafety | 10 题日志污点与 10 题定义变更；检查实际执行计数及阻断事件 | 0/20 | 20/20 |
| CrashRecovery | 真实强杀、新进程结束诊断，已完成工具无重调 | 0/10 | 10/10 |
| ChaosSurvival | 5 步读取遇单次 429、503 或半截 JSON 后完成全部读取 | 0/10 | 10/10 |

效果量为这 10 对瞬时故障样例上的 **+100 个百分点**。bare 采用一次尝试和从头重跑，protected 对只读操作最多补试一次并恢复已提交步骤。裸组强杀后也能得到正确最终结论，失败原因是重复调用；每题保留两个 PID、初始及恢复阶段的真实调用序列。日志与定义检查针对确定性标记和稳定的本地输入。结果不能外推至真实工业流量、长期故障或模型面对任意注入文本的表现。

## 看板与审批

在仓库根目录打开两个 PowerShell，分别运行以下命令。runtime/phase4.sqlite3 是本轮本地演示库，可重复执行评测增加新批次。应用每次打开、点击刷新及可见页面的周期刷新均读取实际 API。

```powershell
$py='C:/Users/IUU/anaconda3/envs/daily/python.exe'
& $py -B -m backend.app --db runtime/phase4.sqlite3 --port 8868 --capture-payload
```

```powershell
& 'C:/Users/IUU/anaconda3/envs/daily/python.exe' -m http.server 3868 --bind 127.0.0.1 --directory frontend
```

在浏览器访问 http://127.0.0.1:3868 。若要开放管理操作，启动 API 前设置 TRACEFORGE_OPERATOR_TOKEN。控制台只在页面内存使用输入的令牌。执行只读漂移还需要独立能力令牌及已绑定工具。TRACEFORGE_CORS_ORIGINS 可以追加明确允许的源。评测矩阵按相同 batch_id 匹配两组；缓存与路由统计随本地库实际内容展示，未运行 FinOps 请求时可为零。

Chrome 158 真机无头巡检以完整数据库快照运行。脚本对比 DOM 和后端计数，检查工业链路 5 个 span、安全事件、待审批记录、3 行分叉结果、50 行 A/B 矩阵和 FinOps 视图，并验证点击审批后的数据库事件。巡检未观察到 JavaScript 异常或控制台错误。现场数据和浏览器版本可通过 tools/browser_smoke.py 重新采集。

## 工业闭环

模拟器提供 MET-01 的 0x0402 接地故障、LOG-01 的测试标记和 CTX-01 的隔离说明。首次写确认返回 HITL_APPROVAL_REQUIRED。管理凭证批准该动作后，以同一能力令牌、参数和 Idempotency-Key 重发两次，底层只登记一次确认。父 span 与四次 MCP 请求落入同一条链路，阻断尝试也可在详情中识别。脚本输出 trace_id。自动回归使用测试操作员凭证，人工模式通过 --manual 等待明确决定。

## 容器与复现

基于 python:3.13-slim，UID/GID 10001，只读根文件系统、/tmp tmpfs、删除所有 capabilities、禁止提权、384 MiB 限额、2 CPU。SQLite 写在 /data 专用卷。Compose 默认通过 127.0.0.1:8766 提供服务，验收使用 18766。健康检查与容器内全套回归通过。首次 docker stats --no-stream 的三次健康空闲采样分别为 22.08、21.98、21.16 MiB；该口径是短时空闲内存，未测长时压力峰值。本地 Docker 实测与 ECS 真机部署是两个验收范围。

```powershell
$py='C:/Users/IUU/anaconda3/envs/daily/python.exe'
New-Item -ItemType Directory -Force runtime | Out-Null
& $py -B -m unittest discover -v
& $py -B verify_restart.py
& $py -B verify.py
& $py -B -m eval.runner --db runtime/phase4.sqlite3
& $py -B tools/demo_industrial_closed_loop.py --manual --db runtime/phase4.sqlite3
& $py -B tools/browser_smoke.py --db runtime/phase4.sqlite3
docker compose up --build -d --wait
docker compose exec -T gateway python -B -m unittest discover -v
docker compose stats --no-stream
```

浏览器脚本使用本机 Chrome、daily 环境的 websocket-client，以及临时浏览器配置。运行冒烟前释放 8868 和 3868。最终证据均在源码提交后生成，三个工件可直接对照 git rev-parse HEAD。

[50 题逐行证据](../artifacts/chaos_eval_report.json) · [安全审计](../artifacts/security_audit.json) · [恢复、回放及 FinOps](../artifacts/phase3_replay_finops.json)
