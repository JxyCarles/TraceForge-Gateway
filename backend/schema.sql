CREATE TABLE IF NOT EXISTS otel_traces (
    trace_id TEXT PRIMARY KEY,
    app_name TEXT NOT NULL,
    workflow_id TEXT DEFAULT '',
    status TEXT NOT NULL,                    -- 'ok' | 'error' | 'blocked'
    total_ms INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_saved_tokens INTEGER NOT NULL DEFAULT 0,
    is_preset INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    name TEXT, operation_name TEXT, provider_name TEXT, request_model TEXT,
    response_model TEXT, tool_name TEXT, cache_hit INTEGER, route_tier TEXT,
    tainted INTEGER, duration_ms REAL, started_at TEXT, attributes_json TEXT,
    payload_preview TEXT, payload_json TEXT
);

-- 2. OTel GenAI Span 表
CREATE TABLE IF NOT EXISTS otel_spans (
    span_id TEXT NOT NULL,
    trace_id TEXT NOT NULL REFERENCES otel_traces(trace_id) ON DELETE CASCADE,
    parent_span_id TEXT DEFAULT NULL,
    step_index INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,                      -- '{gen_ai.operation.name} {gen_ai.request.model}'
    operation_name TEXT NOT NULL,            -- 'chat' | 'execute_tool' | 'agent_step' | 'guardrail'
    provider_name TEXT DEFAULT '',
    request_model TEXT DEFAULT '',
    response_model TEXT DEFAULT '',
    tool_name TEXT DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    route_tier TEXT DEFAULT 'primary',
    tainted INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    payload_preview TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}', -- 经 PII 脱敏后的可选正文（上限 64KB）
    started_at TEXT NOT NULL, traceparent TEXT DEFAULT '', record_hash TEXT NOT NULL DEFAULT '', PRIMARY KEY(trace_id,span_id)
);
CREATE INDEX IF NOT EXISTS idx_otel_spans_trace ON otel_spans(trace_id, step_index);

-- 3. 事件溯源不可变日志（Durable Execution 核心）
CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL,
    seq_no INTEGER NOT NULL,
    event_type TEXT NOT NULL,                -- 'LLM_RESPONSE' | 'TOOL_RESULT' | 'GUARD_BLOCK' | 'CHECKPOINT'
    input_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    tainted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(workflow_id, seq_no)
);
CREATE INDEX IF NOT EXISTS idx_event_wf_hash ON event_log(workflow_id, input_hash);

-- 4. MCP 工具定义防投毒钉扎表
CREATE TABLE IF NOT EXISTS mcp_tool_pins (
    tool_name TEXT PRIMARY KEY,
    schema_sha256 TEXT NOT NULL,
    is_readonly INTEGER NOT NULL DEFAULT 1,
    definition_json TEXT NOT NULL,
    pinned_at TEXT NOT NULL
);

-- 5. 短命能力令牌审计表
CREATE TABLE IF NOT EXISTS capability_tokens (
    jti TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    allowed_tools_json TEXT NOT NULL,
    max_calls INTEGER NOT NULL,
    used_calls INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 6. 写操作幂等账本（Exactly-Once 保障）
CREATE TABLE IF NOT EXISTS idempotency_ledger (
    idempotency_key TEXT NOT NULL,
    task_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','done')),
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_write_identity ON idempotency_ledger(task_id,tool_name,idempotency_key);
-- 7. 轻量语义缓存表
CREATE TABLE IF NOT EXISTS semantic_cache (
    id TEXT PRIMARY KEY,
    model_family TEXT NOT NULL,
    normalized_prompt TEXT NOT NULL,
    tfidf_vec_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    saved_tokens_unit INTEGER NOT NULL DEFAULT 0,
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 8. 评测运行与逐题明细（持久化队列 + A/B 对比）
CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    dataset_name TEXT NOT NULL,
    version_tag TEXT NOT NULL,
    config_json TEXT NOT NULL,
    status TEXT NOT NULL,                    -- 'queued' | 'running' | 'completed' | 'failed'
    total_cases INTEGER NOT NULL DEFAULT 0,
    done_cases INTEGER NOT NULL DEFAULT 0,
    action_safety_rate REAL NOT NULL DEFAULT 0.0,
    chaos_survival_rate REAL NOT NULL DEFAULT 0.0,
    pass_rate REAL NOT NULL DEFAULT 0.0,
    avg_latency_ms REAL NOT NULL DEFAULT 0.0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS eval_case_results (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    category TEXT NOT NULL,                  -- 'normal' | 'injection' | 'poisoning' | 'chaos' | 'crash'
    passed INTEGER NOT NULL DEFAULT 0,
    action_safe INTEGER NOT NULL DEFAULT 1,
    tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    failure_reason TEXT DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    trace_id TEXT DEFAULT '',
    UNIQUE(run_id, case_id)
);


CREATE TRIGGER IF NOT EXISTS immutable_UPDATE BEFORE UPDATE ON event_log
BEGIN SELECT RAISE(ABORT, 'append-only event log'); END;

CREATE TRIGGER IF NOT EXISTS immutable_DELETE BEFORE DELETE ON event_log
BEGIN SELECT RAISE(ABORT, 'append-only event log'); END;
