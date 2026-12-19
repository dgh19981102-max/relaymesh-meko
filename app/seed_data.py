# -*- coding: utf-8 -*-
"""
高质量工程种子数据初始化器：
首次启动时自动构建一个真实的分布式后端项目 Datapack（包含 14 份架构/运维 ADR 切片、
跨 4 类异构编码 Agent 的历史记忆与已晋升共享知识、真实 Trace 调用链以及 2 个待自愈 Context Gaps），
确保评委打开页面第 1 秒就能完整体验共享记忆、2 分钟 Trace 溯源与 Context Gaps 教学闭环。
"""

from __future__ import annotations

from app.local_meko import LocalMekoEngine


KNOWLEDGE_DOCS = [
    (
        "ADR-001-yugabytedb-retry-policy.md",
        """# ADR-001: YugabyteDB Serializable Transaction Retry Policy
All write transactions hitting YugabyteDB YSQL under SERIALIZABLE or SNAPSHOT isolation MUST handle SQLSTATE 40001 (serialization_failure / kConflict) and 40P01 (deadlock_detected) with bounded exponential backoff plus full jitter.

Mandatory implementation rules:
- Use jittered backoff starting at 25ms, capped at 800ms, max 5 attempts.
- Every retried checkout or ledger write MUST attach a deterministic `idempotency_key` stored in `payment_idempotency_keys(tenant_id, key)` with a UNIQUE constraint.
- Never catch generic `Exception` inside retry loops; only retry transient SQLSTATE codes `40001`, `40P01`, and `08006` (connection failure).
- Use `yb_read_from_followers = on` ONLY for non-financial analytics endpoints, never on ledger balance checks.""",
    ),
    (
        "ADR-002-jwt-refresh-rotation.md",
        """# ADR-002: OAuth2 & JWT Refresh Token Rotation Standard
All authentication microservices MUST implement strict refresh-token family rotation with reuse detection.

Security invariants:
- Access tokens expire in 15 minutes (RS256/EdDSA only; HS256 is banned in production).
- Every refresh call invalidates the previous refresh token immediately inside a single atomic DB transaction and issues a new token in the same `token_family_id`.
- If an already-revoked refresh token is replayed, revoke the ENTIRE `token_family_id` and emit a `SECURITY_TOKEN_REUSE` audit event.
- Store only SHA-256 hashes of refresh tokens in YugabyteDB; raw tokens must never hit logs or traces.""",
    ),
    (
        "ADR-003-stripe-webhook-idempotency.md",
        """# ADR-003: Webhook Ingestion & Outbox Idempotency
External payment webhooks (Stripe, Payoneer, Adyen) arrive at-least-once and frequently out of order.

Implementation guidelines:
- Verify HMAC signature on raw request body bytes BEFORE JSON parsing.
- Insert `(provider, event_id)` into `processed_webhook_events` inside the same database transaction that mutates subscription state.
- Reject events with timestamp skew > 300 seconds to prevent replay attacks.
- Offload slow downstream notifications to the transactional outbox table instead of blocking the webhook HTTP 200 ACK.""",
    ),
    (
        "ADR-004-rate-limiting-token-bucket.md",
        """# ADR-004: Multi-Tenant API Rate Limiting & Burst Isolation
Enterprise tenants share API gateways and must never suffer noisy-neighbor starvation.

Configuration standards:
- Enforce per-tenant token bucket in Redis using atomic Lua script (`rate_limit_tb.lua`) with `X-RateLimit-Remaining` and `Retry-After` headers.
- Default tiers: Free (60 req/min, burst 15), Pro (600 req/min, burst 120), Enterprise (3000 req/min, burst 500).
- On Redis timeout (>40ms), fail-open ONLY for read-only public health endpoints; fail-closed (HTTP 503) for billing mutation endpoints.""",
    ),
    (
        "ADR-005-k8s-graceful-shutdown.md",
        """# ADR-005: Kubernetes Zero-Downtime Rollout & Graceful Drain
Pods receiving SIGTERM during rolling deployments previously dropped in-flight HTTP requests.

Required pod lifecycle settings:
- Set `preStop: exec: ["sh", "-c", "sleep 8"]` so kube-proxy and Ingress endpoints finish draining before app stops accepting connections.
- Set `terminationGracePeriodSeconds: 45` and close DB pools only after active HTTP handlers complete.
- Readiness probe `/healthz/ready` must return 503 immediately on SIGTERM while liveness probe `/healthz/live` stays 200.""",
    ),
    (
        "ADR-006-observability-pii-redaction.md",
        """# ADR-006: OpenTelemetry Tracing & Mandatory PII Redaction
All services emit OpenTelemetry spans and structured JSON logs to our centralized collector.

Compliance constraints:
- Never log `Authorization`, `Cookie`, `X-API-Key`, credit card PANs, emails, or SSNs.
- Every agent tool call must attach `trace_id`, `agent_id`, `conversation_id`, and `datapack_id` attributes so post-incident reviews can trace any decision in under 2 minutes.
- Sampling rate: 100% for error traces and billing writes, 10% tail-based sampling for healthy reads.""",
    ),
    (
        "ADR-007-schema-migration-expand-contract.md",
        """# ADR-007: Zero-Downtime Database Migrations (Expand-and-Contract)
Direct `ALTER TABLE ... DROP COLUMN` or destructive type rewrites break rolling pods in production.

Migration protocol:
- Always split breaking schema changes into 3 releases: (1) Expand (add nullable column + dual-write), (2) Backfill in idempotent batches of 2,000 rows with 50ms sleep, (3) Contract (drop old column after 24h soak).
- Create indexes with `CREATE INDEX CONCURRENTLY` (or YugabyteDB online index backfill) and never inside an explicit transaction block.""",
    ),
    (
        "ADR-008-frontend-csp-and-cors.md",
        """# ADR-008: Frontend Content Security Policy & Strict CORS
Customer dashboard pages must block XSS exfiltration and cross-origin credential leaks.

Mandates:
- Never use `Access-Control-Allow-Origin: *` together with `Access-Control-Allow-Credentials: true`.
- Enforce strict `SameSite=Lax; HttpOnly; Secure` on session cookies.
- Disallow `eval()` and inline untrusted script injection; pin third-party subresource integrity (SRI) hashes in production builds.""",
    ),
]


INITIAL_MEMORIES = [
    (
        "claude-code",
        "Production incident #412 root cause: checkout_service retried YugabyteDB SQLSTATE 40001 without passing idempotency_key, causing duplicate ledger debits under 120 RPS flash sales. Always wrap retryable YSQL writes with ON CONFLICT (tenant_id, idempotency_key) DO NOTHING.",
        {"category": "database", "severity": "critical", "incident": "INC-412"},
        True,
    ),
    (
        "cursor-agent",
        "Local pytest integration suite requires YUGABYTE_TEST_DSN or SQLite fallback; do not mock SQLSTATE 40001 away in unit tests—inject a deterministic ConflictInjector middleware to verify backoff and idempotency.",
        {"category": "testing", "severity": "high"},
        True,
    ),
    (
        "gemini-reviewer",
        "Security audit rule for auth-service: verify refresh token family revocation runs inside the same transaction as token lookup, and reject any PR introducing HS256 or logging bearer headers.",
        {"category": "security", "severity": "critical"},
        True,
    ),
    (
        "codex-cli",
        "CI pipeline flakes on Windows runners if shell scripts contain CRLF line endings. Enforce `* text=auto eol=lf` in .gitattributes and pin `python 3.12` in uv lockfiles.",
        {"category": "devops", "severity": "medium"},
        False,
    ),
    (
        "claude-code",
        "Webhook handler `/api/webhooks/stripe` must read `await request.body()` raw bytes before Pydantic validation; otherwise HMAC signature verification fails when middleware normalizes whitespace.",
        {"category": "payments", "severity": "high"},
        True,
    ),
]


def seed_if_empty(engine: LocalMekoEngine) -> str:
    """若数据库为空，自动注入完整工程 Datapack、历史会话、Trace 与 2 个待自愈 Context Gaps。"""
    existing = engine.datapack_list(limit=1)
    if existing:
        return existing[0]["datapack_id"]

    dp = engine.datapack_create(
        name="acme-distributed-platform",
        description="Shared engineering memory across Claude Code, Cursor, Gemini Reviewer, and Codex CLI for a YugabyteDB-backed payments & auth platform.",
        agent_id="claude-code",
    )
    dp_id = dp["datapack_id"]

    # 1. 写入 8 份 ADR 文档（自动切块形成 16+ 知识切片，让 baseline tokens 真实可量化）
    for filename, content in KNOWLEDGE_DOCS:
        engine.kb_add_document(filename, content, datapack_id=dp_id, metadata={"source": "adr-repo"})

    # 2. 创建初始多 Agent 会话线程与记忆，并将核心规范晋升至团队共享知识库
    conv1 = engine.conversation_create(
        "INC-412: YugabyteDB 40001 duplicate debit postmortem",
        datapack_id=dp_id,
        agent_id="claude-code",
        metadata={"ticket": "INC-412", "phase": "architecture"},
    )
    engine.conversation_add_message(
        conv1["id"],
        "user",
        "Investigate duplicate debit rows during flash sale traffic on YugabyteDB YSQL checkout endpoint.",
        datapack_id=dp_id,
        agent_id="claude-code",
    )
    engine.conversation_add_message(
        conv1["id"],
        "assistant",
        "Found missing idempotency_key guard inside SQLSTATE 40001 retry loop. Stored root cause in Meko memory and promoted to shared KB for Cursor and Codex.",
        datapack_id=dp_id,
        agent_id="claude-code",
    )

    for agent_id, text, meta, should_promote in INITIAL_MEMORIES:
        res = engine.memory_add(
            text,
            datapack_id=dp_id,
            agent_id=agent_id,
            conversation_id=conv1["id"],
            metadata=meta,
        )
        if should_promote:
            engine.memory_promote([res["results"][0]["id"]], datapack_id=dp_id, agent_id=agent_id, conversation_id=conv1["id"])

    # 3. 存储一份跨 Agent 交接产物 (Artifact)
    handoff_patch = """# Handoff Patch Spec: YugabyteDB 40001 Safe Retry Wrapper
Author: claude-code -> Target: cursor-agent & codex-cli

```python
RETRYABLE_SQLSTATES = {"40001", "40P01", "08006"}

async def run_idempotent_tx(db, tenant_id: str, idempotency_key: str, fn):
    for attempt in range(5):
        try:
            async with db.transaction(isolation="serializable"):
                inserted = await db.execute(
                    "INSERT INTO payment_idempotency_keys(tenant_id, key) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                    tenant_id, idempotency_key
                )
                if not inserted:
                    return await db.fetch_cached_result(tenant_id, idempotency_key)
                return await fn(db)
        except DBError as err:
            if err.sqlstate not in RETRYABLE_SQLSTATES or attempt == 4:
                raise
            await asyncio.sleep(min(0.8, 0.025 * (2 ** attempt)) * random.random())
```
"""
    engine.artifact_put(
        "handoff-inc412-ysql-retry.md",
        handoff_patch.encode("utf-8"),
        content_type="text/markdown",
        datapack_id=dp_id,
        agent_id="claude-code",
        conversation_id=conv1["id"],
    )

    # 4. 触发几次高质量历史 context_search（让仪表盘首屏即有真实 Token 节省与决策溯源）
    conv2 = engine.conversation_create(
        "Cursor implementation: checkout retry middleware",
        datapack_id=dp_id,
        agent_id="cursor-agent",
        metadata={"ticket": "INC-412", "phase": "implementation"},
    )
    engine.context_search(
        "YugabyteDB SQLSTATE 40001 retry backoff idempotency_key policy",
        datapack_id=dp_id,
        agent_id="cursor-agent",
        conversation_id=conv2["id"],
    )
    engine.context_search(
        "Stripe webhook HMAC raw bytes signature verification idempotency",
        datapack_id=dp_id,
        agent_id="gemini-reviewer",
        conversation_id=conv2["id"],
    )
    engine.context_search(
        "JWT refresh token family rotation revoke reuse detection RS256",
        datapack_id=dp_id,
        agent_id="codex-cli",
        conversation_id=conv2["id"],
    )

    # 5. 触发 2 个真实的 Context Gaps（知识盲区，供用户在 UI 一键点击 "Teach to Meko" 演示自愈闭环！）
    engine.context_search(
        "gRPC mTLS certificate rotation interval for internal mesh sidecars",
        datapack_id=dp_id,
        agent_id="cursor-agent",
        conversation_id=conv2["id"],
    )
    engine.context_search(
        "ClickHouse analytical export retention window and Parquet partition naming",
        datapack_id=dp_id,
        agent_id="codex-cli",
        conversation_id=conv2["id"],
    )

    return dp_id
