# -*- coding: utf-8 -*-
"""
多异构编码 Agent 实时协作交接编排器（Multi-Agent Handoff Orchestrator）。
演练真实研发流水线：
  Claude Code (Architect) -> Cursor (Implementer) -> Gemini (Security Reviewer) -> Codex (Test Engineer)
每一步真实调用 MekoGateway 的 context_search / memory_add / memory_promote / artifact_put / conversation_add_message，
并支持：
- 模式 A：接入真实 OpenAI 兼容大模型（如主子的 SCNet https://api.scnet.ai/api/llm/v1，调用 gemini-4-neon 等）现场推理；
- 模式 B：零成本高保真确定性工程引擎（无需 Key 也能 100% 实跑所有 Meko 协议工具与真实 Token 节省计算）。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.config import config
from app.meko_gateway import MekoGateway


SCENARIOS: dict[str, dict[str, Any]] = {
    "ysql-40001-hotfix": {
        "id": "ysql-40001-hotfix",
        "title": "YugabyteDB 40001 Serialization Conflict Hotfix",
        "subtitle": "Claude Code diagnoses flash-sale duplicate debits -> Cursor ships idempotent retry -> Gemini audits security -> Codex verifies concurrency.",
        "steps": [
            {
                "agent_id": "claude-code",
                "role_label": "Architect",
                "action": "Diagnose root cause & publish shared architectural guardrails",
                "query": "YugabyteDB SQLSTATE 40001 retry backoff idempotency_key policy",
                "memory_to_add": "Verified fix for checkout_service v2.4: wrap YSQL SERIALIZABLE writes with 25ms-800ms full-jitter backoff (max 5 attempts) and composite UNIQUE(tenant_id, idempotency_key) guard; never enable yb_read_from_followers on balance checks.",
                "promote": True,
                "artifact_name": "handoff-v2.4-retry-contract.md",
                "artifact_body": "# Handoff Contract: YSQL Retry Middleware v2.4\n- Retryable SQLSTATEs: 40001, 40P01, 08006\n- Backoff: min(800ms, 25ms * 2^attempt) * rand()\n- Idempotency table: payment_idempotency_keys(tenant_id, key)\n- Forbidden: yb_read_from_followers=on on ledger balances\n",
                "fallback_summary": "Retrieved ADR-001 & INC-412 from Meko in 1 call (saving ~87% tokens vs full repo dump). Published verified retry contract as promoted shared knowledge + handoff artifact so Cursor does not repeat the missing idempotency bug.",
            },
            {
                "agent_id": "cursor-agent",
                "role_label": "Implementer",
                "action": "Pull promoted Meko context & implement retry middleware without re-reading 14 ADRs",
                "query": "checkout_service retry SQLSTATE 40001 idempotency_key yb_read_from_followers",
                "memory_to_add": "Implemented `with_ysql_retry()` decorator in `services/checkout/tx.py` honoring ADR-001 backoff bounds and ConflictInjector test hook.",
                "promote": False,
                "artifact_name": "checkout_tx_patch.py",
                "artifact_body": "RETRYABLE = {'40001', '40P01', '08006'}\n# Uses Meko-promoted contract from claude-code\ndef with_ysql_retry(fn, max_attempts=5):\n    ...\n",
                "fallback_summary": "Cold-started in a brand-new Cursor session, queried Meko `context_search`, immediately inherited Claude Code's promoted 40001 contract and wrote `services/checkout/tx.py` with zero repeated mistakes.",
            },
            {
                "agent_id": "gemini-reviewer",
                "role_label": "Security Reviewer",
                "action": "Cross-check patch against PII redaction & auth/payment invariants",
                "query": "OpenTelemetry PII redaction Authorization logging bearer token payment audit",
                "memory_to_add": "PR review pass: confirmed retry error logs redact Authorization headers and attach trace_id + agent_id + datapack_id for 2-minute incident trace.",
                "promote": True,
                "fallback_summary": "Cross-checked Cursor's patch against ADR-006 PII redaction rules fetched via Meko. Confirmed zero sensitive headers leak during 40001 retries and promoted audit rule to collective KB.",
            },
            {
                "agent_id": "codex-cli",
                "role_label": "Test Engineer",
                "action": "Generate deterministic concurrency chaos test using Meko testing memory",
                "query": "ConflictInjector pytest SQLSTATE 40001 backoff idempotency test",
                "memory_to_add": "Added 64-worker concurrent checkout chaos test verifying 0 duplicate debits under 35% injected SQLSTATE 40001 fault rate.",
                "promote": False,
                "fallback_summary": "Fetched Cursor's `ConflictInjector` convention from Meko without re-exploring test suite; generated 64-worker chaos test proving 0 duplicate debits under 35% injected 40001 conflict rate.",
            },
        ],
    },
    "auth-token-rollover": {
        "id": "auth-token-rollover",
        "title": "Zero-Downtime JWT Key Rollover & Reuse Detection",
        "subtitle": "End-to-end security handoff across Claude Code, Cursor, Gemini Reviewer, and Codex CLI.",
        "steps": [
            {
                "agent_id": "claude-code",
                "role_label": "Architect",
                "action": "Retrieve auth & migration ADRs to plan dual-key JWKS rotation",
                "query": "JWT refresh token family rotation RS256 EdDSA reuse detection",
                "memory_to_add": "Key rollover plan: publish new EdDSA `kid` in JWKS 24h before signing switch; enforce atomic `token_family_id` revocation on any replay of rotated refresh tokens.",
                "promote": True,
                "artifact_name": "jwks-rollover-plan.md",
                "artifact_body": "# JWKS Rollover Plan\n1. Publish kid-2027-01 alongside kid-2026-12\n2. Switch signer after 24h\n3. Enforce atomic refresh token family revocation on replay\n",
                "fallback_summary": "Loaded ADR-002 security invariants from Meko and promoted the 24h dual-JWKS rollover spec to collective memory for downstream agents.",
            },
            {
                "agent_id": "cursor-agent",
                "role_label": "Implementer",
                "action": "Implement atomic refresh rotation & strict cookie attributes",
                "query": "SameSite HttpOnly Secure cookie CORS credentials refresh token rotation",
                "memory_to_add": "Updated `/auth/refresh` to hash tokens with SHA-256, revoke entire family on reuse, and enforce `SameSite=Lax; HttpOnly; Secure`.",
                "promote": False,
                "fallback_summary": "Pulled both Claude's rollover plan and ADR-008 cookie rules from Meko; shipped atomic refresh rotation without introducing wildcard CORS credentials.",
            },
            {
                "agent_id": "gemini-reviewer",
                "role_label": "Security Reviewer",
                "action": "Audit rollout readiness & Kubernetes graceful drain behavior",
                "query": "Kubernetes SIGTERM preStop sleep graceful drain readiness probe 503",
                "memory_to_add": "Verified auth-service deployment sets preStop sleep 8s and flips `/healthz/ready` to 503 during rolling key switchover.",
                "promote": True,
                "fallback_summary": "Validated rolling deployment safety against ADR-005 graceful drain guidelines retrieved from Meko; zero dropped token refresh requests during pod rollover.",
            },
            {
                "agent_id": "codex-cli",
                "role_label": "Test Engineer",
                "action": "Author replay-attack regression suite & verify audit trace",
                "query": "SECURITY_TOKEN_REUSE audit event refresh token SHA-256",
                "memory_to_add": "Added automated replay-attack test confirming revoked refresh token triggers `SECURITY_TOKEN_REUSE` and invalidates active family.",
                "promote": False,
                "fallback_summary": "Built replay-attack test suite directly from Meko shared context, confirming family-wide revocation and clean audit telemetry.",
            },
        ],
    },
    "billing-webhook-outbox": {
        "id": "billing-webhook-outbox",
        "title": "Stripe Webhook Outbox + Rate-Limit Hardening",
        "subtitle": "Eliminate duplicate billing webhooks & protect multi-tenant gateway bursts.",
        "steps": [
            {
                "agent_id": "claude-code",
                "role_label": "Architect",
                "action": "Combine webhook idempotency & expand-contract schema rules",
                "query": "Stripe webhook HMAC raw bytes processed_webhook_events outbox",
                "memory_to_add": "Billing webhook pipeline must verify raw-byte HMAC (<300s skew), insert into `processed_webhook_events(provider, event_id)` atomically, and enqueue downstream alerts via transactional outbox.",
                "promote": True,
                "fallback_summary": "Synthesized ADR-003 and ADR-007 via Meko into an atomic transactional outbox contract and promoted it to shared knowledge.",
            },
            {
                "agent_id": "cursor-agent",
                "role_label": "Implementer",
                "action": "Wire Redis token-bucket rate limiter with fail-closed billing protection",
                "query": "Redis Lua rate_limit_tb multi-tenant burst fail-closed 503 billing",
                "memory_to_add": "Configured billing mutation routes to fail-closed (HTTP 503) if Redis latency exceeds 40ms while keeping public health endpoints fail-open.",
                "promote": True,
                "fallback_summary": "Retrieved ADR-004 burst limits directly from Meko and implemented fail-closed protection on billing mutation endpoints.",
            },
            {
                "agent_id": "gemini-reviewer",
                "role_label": "Security Reviewer",
                "action": "Verify zero-downtime migration safety on new outbox index",
                "query": "CREATE INDEX CONCURRENTLY expand-contract database migration backfill",
                "memory_to_add": "Confirmed outbox index migration uses CONCURRENTLY outside explicit transaction block with 2,000-row batch backfill.",
                "promote": False,
                "fallback_summary": "Audited migration SQL against ADR-007 fetched from Meko; confirmed online index creation with zero table lock.",
            },
            {
                "agent_id": "codex-cli",
                "role_label": "Test Engineer",
                "action": "Verify out-of-order duplicate webhook delivery",
                "query": "webhook out of order duplicate replay timestamp skew 300 seconds",
                "memory_to_add": "Added out-of-order webhook chaos test verifying stale timestamps (>300s) return 401 and duplicate event_ids are idempotent.",
                "promote": False,
                "fallback_summary": "Generated out-of-order + duplicate webhook regression suite directly from Meko shared context.",
            },
        ],
    },
}


async def _call_live_llm(agent_id: str, role_label: str, task_desc: str, retrieved_context: str) -> tuple[str, dict[str, int]] | None:
    """若用户配置了 SCNet / OpenAI 兼容 LLM Key，真实调用云端大模型输出工程决策摘要。"""
    if not config.llm_api_key.strip() or not config.llm_base_url.strip():
        return None
    url = config.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.llm_api_key.strip()}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.llm_model,
        "temperature": 0.2,
        "max_tokens": 220,
        "messages": [
            {
                "role": "system",
                "content": (
                    f"You are {agent_id} ({role_label}) collaborating in a multi-agent engineering team backed by YugabyteDB Meko shared memory. "
                    "Respond in 2-3 crisp engineering sentences citing the retrieved Meko context and stating the exact action you took."
                ),
            },
            {
                "role": "user",
                "content": f"Task: {task_desc}\n\nRetrieved Meko Context:\n{retrieved_context[:1800]}",
            },
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            return None
        data = resp.json()
        text = data["choices"][0]["message"]["content"].strip()
        usage = data.get("usage") or {}
        return text, {
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
        }
    except Exception:
        return None


async def run_handoff_scenario(
    gateway: MekoGateway,
    scenario_id: str,
    *,
    datapack_id: str = "",
    use_live_llm: bool = False,
) -> dict[str, Any]:
    """执行完整 4-Agent 共享记忆交接工作流，并返回每一步的 Meko 调用、Token 节省与真实证据链。"""
    scenario = SCENARIOS.get(scenario_id)
    if not scenario:
        raise ValueError(f"Unknown scenario: {scenario_id}")

    t_all = time.perf_counter()
    dp_id = datapack_id or gateway.local.get_default_datapack_id()

    conv = await gateway.call_tool(
        "conversation_create",
        {
            "title": f"RelayMesh Handoff: {scenario['title']}",
            "datapack_id": dp_id,
            "agent_id": "relaymesh-orchestrator",
            "metadata": {"scenario_id": scenario_id, "multi_agent": True},
        },
    )
    conv_id = conv.get("id", "")

    step_outputs: list[dict[str, Any]] = []
    total_tokens_sent = 0
    total_tokens_baseline = 0
    total_tokens_saved = 0
    live_llm_used = False

    for idx, step in enumerate(scenario["steps"], start=1):
        t0 = time.perf_counter()
        agent_id = step["agent_id"]

        # 1. Agent 先从 Meko 检索跨 Agent 共享记忆与知识库
        search_res = await gateway.call_tool(
            "context_search",
            {
                "query": step["query"],
                "datapack_id": dp_id,
                "agent_id": agent_id,
                "conversation_id": conv_id,
                "limit": 4,
            },
        )
        ts = search_res.get("token_savings") or {}
        total_tokens_sent += int(ts.get("tokens_sent", 0))
        total_tokens_baseline += int(ts.get("tokens_baseline", 0))
        total_tokens_saved += int(ts.get("tokens_saved", 0))

        mem_hits = (search_res.get("results") or {}).get("memory", [])
        kb_hits = (search_res.get("results") or {}).get("knowledge_base", [])
        context_snippet = "\n".join(
            [f"[MEM {m['score']}] {m['memory']}" for m in mem_hits[:3]]
            + [f"[KB {k['rerank_score']}] {k['chunk_text'][:260]}" for k in kb_hits[:2]]
        )

        # 2. 可选调用真实云端大模型（SCNet 等）生成总结
        summary = step["fallback_summary"]
        llm_usage = None
        if use_live_llm:
            live = await _call_live_llm(agent_id, step["role_label"], step["action"], context_snippet)
            if live:
                summary, llm_usage = live
                live_llm_used = True

        # 3. 将本 Agent 产出的新经验写回 Meko 记忆
        added = await gateway.call_tool(
            "memory_add",
            {
                "messages": step["memory_to_add"],
                "datapack_id": dp_id,
                "agent_id": agent_id,
                "conversation_id": conv_id,
                "metadata": {"scenario": scenario_id, "role": step["role_label"], "step": idx},
            },
        )
        added_id = (added.get("results") or [{}])[0].get("id", "")

        # 4. 若是经验证的团队级规范，执行 memory_promote 晋升至共享知识库
        promoted = False
        if step.get("promote") and added_id:
            await gateway.call_tool(
                "memory_promote",
                {
                    "memory_ids": [added_id],
                    "datapack_id": dp_id,
                    "agent_id": agent_id,
                    "conversation_id": conv_id,
                },
            )
            promoted = True

        # 5. 若本步有交接代码/规范文档，存入 Meko Artifact
        artifact_info = None
        if step.get("artifact_name"):
            artifact_info = await gateway.call_tool(
                "artifact_put",
                {
                    "filename": step["artifact_name"],
                    "content": step["artifact_body"],
                    "content_type": "text/markdown",
                    "datapack_id": dp_id,
                    "agent_id": agent_id,
                    "conversation_id": conv_id,
                },
            )

        # 6. 记录对话消息形成完整协作轨迹
        await gateway.call_tool(
            "conversation_add_message",
            {
                "conversation_id": conv_id,
                "role": "assistant",
                "content": f"[{agent_id}] {summary}",
                "datapack_id": dp_id,
                "agent_id": agent_id,
            },
        )

        step_outputs.append(
            {
                "step": idx,
                "agent_id": agent_id,
                "role_label": step["role_label"],
                "action": step["action"],
                "query": step["query"],
                "summary": summary,
                "llm_usage": llm_usage,
                "retrieved_memories": len(mem_hits),
                "retrieved_kb_chunks": len(kb_hits),
                "top_score": max(
                    [m.get("score", 0.0) for m in mem_hits] + [k.get("rerank_score", 0.0) for k in kb_hits],
                    default=0.0,
                ),
                "memory_added_id": added_id,
                "promoted_to_shared_kb": promoted,
                "artifact": artifact_info,
                "token_savings": ts,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        )

    saved_pct = round((total_tokens_saved / total_tokens_baseline) * 100.0, 1) if total_tokens_baseline > 0 else 0.0
    return {
        "scenario_id": scenario_id,
        "title": scenario["title"],
        "datapack_id": dp_id,
        "conversation_id": conv_id,
        "live_llm_used": live_llm_used,
        "llm_model": config.llm_model if live_llm_used else "deterministic-mcp-runner",
        "total_elapsed_ms": round((time.perf_counter() - t_all) * 1000, 1),
        "totals": {
            "tokens_sent": total_tokens_sent,
            "tokens_baseline": total_tokens_baseline,
            "tokens_saved": total_tokens_saved,
            "saved_pct": saved_pct,
        },
        "steps": step_outputs,
    }
