# Phase 1 · 遥测底座验收

2026-12-10 在 Windows 11 上使用 Conda daily Python 3.13.9 运行。网关侧验收通过，EdgePulse 业务联调按本轮隔离要求留待下一轮。原有三份文件的基线提交为 `fcfaf5d`。

| 验收对象 | 方法与观察 |
|---|---|
| 迁移与九表 | 从旧两表建立临时库并装入历史 span，两次初始化后仍保留其 3 个输入 token。逐项断言九张业务表及 WAL、NORMAL、外键、5000 ms 忙等待参数。写事务以 BEGIN IMMEDIATE 开始。 |
| 批事务和幂等 | 原五项测试已迁入 tests/test_collector.py。12 次并发重传只落 1 条 span。冲突返回 409，非法尾条返回 400，两者都回滚批内的新记录。Windows 超出 256 KiB 的请求收到 413。 |
| 观测列与时间轴 | SDK 经 HTTP 发入含上下文头的 span，再通过列表及详情读回。trace ID 与父 ID 对应请求头，时长 2.5 ms，未预登记的合法工具名可查。关联键为 trace_id、span_id 的组合，同 ID 重试不累计 Token。 |
| 脱敏与正文 | 默认仅保留结构化信息。开启 --capture-payload 后，正文与预览先脱敏。测试覆盖邮箱、大陆手机号、Bearer 凭证、完整 RSA 及末尾残缺的 OpenSSH 私钥块。超长多字节正文以有效 UTF-8 截断预览到 64 KiB，正文 JSON 改存截断标记。 |
| 在线及离线 | 在线请求由后台线程发送，测试读回数据库内容。离线使用绑定但未监听的回环端口，观察 0 次发送成功、1 次丢弃。另将后台发送挂起，调用方仍可连续入队 201 次，最终等待队列 200 项、丢弃 1 项。业务调用不等待网络；flush 是显式等待接口。 |

### 本机复现

在仓库根目录运行。默认端口为本机 8868。

```powershell
$py = 'C:/Users/IUU/anaconda3/envs/daily/python.exe'
& $py -B -m unittest discover -v
& $py -B verify.py
& $py -B collector.py --db traceforge.sqlite3 --port 8868
```

客户端将 TRACEFORGE_OTLP_URL 指向完整的 /v1/traces 地址，向 Exporter.export 交付 OTLP JSON 字典，交付后由工作线程拥有该对象。读取入口为 GET /api/v1/traces 和 GET /api/v1/traces/{trace_id}。摘要列表最多返回最近 100 条。当前支持 JSON 子集和版本 00 的 traceparent，详情按开始时间排序。仅携带开始时间时记录零时长；缺少采样时间时以接收时间作为开始时间。

最终源码提交 68768e7，18 项测试耗时 3.084 秒，退出码 0。同一源码的 verify.py 独立运行 18 项，耗时 3.052 秒，退出码 0。[机器可读证据](../artifacts/security_audit.json)
