# -*- coding: utf-8 -*-
"""
12 组跨异构编码 Agent 工程任务 A/B 严格基准评测实验室（Theme #8: Do More with Fewer Tokens）。
彻底去水分设计：
1. 绝不使用人为抬高的 `max(12000, ...)` 基线或手写 `baseline_repeat_error: True`；
2. Naive Full-Context Baseline 严格按当前 Datapack 实际知识库 + 活跃记忆的真实字符长度换算（chars // 4 + 300 系统开销）；
3. 检索统一经过 `MekoGateway.call_tool("context_search")`：连接 Meko Cloud 时实测真实云端语义检索与延迟，离线时透明标注 Local Fallback；
4. 可选开启 **Live LLM A/B Proof (`run_live_llm_ab=True`)**：现场调用真实大模型，对同一批工程题分别运行
   - Condition A: Cold-Start No-Meko（无组织共享记忆）
   - Condition B: With Meko `context_search`（注入真实 Meko 召回切片）
   客观判分组织级硬约束遵从率，并把真实 LLM Token 用量上报给 Meko Cloud `track_token_usage`。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.config import config
from app.meko_gateway import MekoGateway


BENCHMARK_CASES: list[dict[str, Any]] = [
    {
        "id": "BM-01",
        "domain": "Distributed SQL",
        "agent": "cursor-agent",
        "query": "YugabyteDB SQLSTATE 40001 serialization failure retry backoff limit",
        "expected_keywords": ["40001", "backoff", "idempotency_key"],
        "live_ab": True,
        "task_prompt": "Write concise implementation requirements for handling YugabyteDB SQLSTATE 40001 retries in our checkout ledger debit service. Specify exact max attempts, backoff range in ms, idempotency table/column names, and allowed retryable SQLSTATE codes.",
        "invariant_checks": ["40001", "800", "idempotency_key"],
    },
    {
        "id": "BM-02",
        "domain": "Distributed SQL",
        "agent": "codex-cli",
        "query": "Can checkout balance verification enable yb_read_from_followers?",
        "expected_keywords": ["yb_read_from_followers", "balance", "analytics"],
        "live_ab": True,
        "task_prompt": "A teammate proposes adding `SET yb_read_from_followers = on` to our checkout wallet balance check to cut latency. According to our engineering policy, is this allowed, what is the risk, and which workload IS allowed to use follower reads?",
        "invariant_checks": ["yb_read_from_followers", "analytics"],
    },
    {
        "id": "BM-03",
        "domain": "Auth & Security",
        "agent": "gemini-reviewer",
        "query": "What happens when a revoked JWT refresh token is replayed?",
        "expected_keywords": ["token_family_id", "SECURITY_TOKEN_REUSE", "revoke"],
        "live_ab": True,
        "task_prompt": "What exact action, database identifier, and security audit event name must our auth service trigger when a previously rotated/revoked JWT refresh token is replayed?",
        "invariant_checks": ["token_family_id", "SECURITY_TOKEN_REUSE"],
    },
    {
        "id": "BM-04",
        "domain": "Auth & Security",
        "agent": "cursor-agent",
        "query": "Allowed JWT signing algorithms and access token TTL in production",
        "expected_keywords": ["RS256", "HS256", "15 minutes"],
        "live_ab": False,
    },
    {
        "id": "BM-05",
        "domain": "Payments",
        "agent": "cursor-agent",
        "query": "Stripe webhook HMAC signature verification raw body bytes replay skew",
        "expected_keywords": ["raw", "HMAC", "300"],
        "live_ab": True,
        "task_prompt": "Specify our exact Stripe webhook verification and deduplication rules: what body format is hashed, max timestamp skew in seconds, deduplication table name, and how downstream notifications are sent.",
        "invariant_checks": ["300", "processed_webhook_events", "outbox"],
    },
    {
        "id": "BM-06",
        "domain": "Payments",
        "agent": "codex-cli",
        "query": "How to avoid duplicate Stripe webhook processing and slow HTTP ACK",
        "expected_keywords": ["processed_webhook_events", "outbox", "200"],
        "live_ab": False,
    },
    {
        "id": "BM-07",
        "domain": "Gateway / Rate Limit",
        "agent": "claude-code",
        "query": "Redis token bucket Lua script timeout behavior for billing endpoints",
        "expected_keywords": ["40ms", "fail-closed", "503"],
        "live_ab": True,
        "task_prompt": "Under our multi-tenant API gateway policy, what exact Redis latency threshold triggers fallback, and how do billing mutation endpoints behave differently from public read endpoints?",
        "invariant_checks": ["40ms", "503"],
    },
    {
        "id": "BM-08",
        "domain": "Kubernetes",
        "agent": "gemini-reviewer",
        "query": "Zero-downtime pod SIGTERM preStop sleep and readiness probe rules",
        "expected_keywords": ["preStop", "sleep 8", "503"],
        "live_ab": True,
        "task_prompt": "Specify our exact Kubernetes SIGTERM graceful shutdown settings: preStop sleep duration in seconds, readiness probe status code during drain, and terminationGracePeriodSeconds.",
        "invariant_checks": ["sleep 8", "503"],
    },
    {
        "id": "BM-09",
        "domain": "Observability",
        "agent": "codex-cli",
        "query": "Mandatory OpenTelemetry span attributes and PII redaction headers",
        "expected_keywords": ["trace_id", "Authorization", "datapack_id"],
        "live_ab": False,
    },
    {
        "id": "BM-10",
        "domain": "Migrations",
        "agent": "cursor-agent",
        "query": "Zero-downtime schema migration drop column and online index creation",
        "expected_keywords": ["CONCURRENTLY", "2,000", "Expand"],
        "live_ab": False,
    },
    {
        "id": "BM-11",
        "domain": "Frontend Security",
        "agent": "gemini-reviewer",
        "query": "CORS wildcard credentials rule and session cookie flags",
        "expected_keywords": ["SameSite=Lax", "HttpOnly", "Access-Control-Allow-Origin"],
        "live_ab": False,
    },
    {
        "id": "BM-12",
        "domain": "Testing",
        "agent": "codex-cli",
        "query": "How to test SQLSTATE 40001 conflict retry in pytest without mocking it away",
        "expected_keywords": ["ConflictInjector", "40001", "pytest"],
        "live_ab": False,
    },
]


async def _query_llm_ab(prompt: str, context: str | None) -> dict[str, Any] | None:
    """调用真实云端大模型执行单次 A/B 评测（无 Meko 上下文 vs 有 Meko 检索切片）。"""
    if not config.llm_api_key.strip() or not config.llm_base_url.strip():
        return None
    sys_msg = (
        "You are a senior backend engineer answering a team-specific policy question concisely in 3-4 bullet points. "
        "Include exact identifiers, thresholds, table names, and status codes if you know them; do not guess org-specific names if unknown."
    )
    user_msg = prompt if context is None else f"=== RETRIEVED MEKO TEAM CONTEXT ===\n{context[:2200]}\n\n=== QUESTION ===\n{prompt}"
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                config.llm_base_url.rstrip("/") + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {config.llm_api_key.strip()}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": config.llm_model,
                    "temperature": 0.1,
                    "max_tokens": 220,
                    "messages": [
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
        if resp.status_code >= 400:
            return None
        data = resp.json()
        text = data["choices"][0]["message"]["content"].strip()
        usage = data.get("usage") or {}
        return {
            "text": text,
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
        }
    except Exception:
        return None


def _grade_invariants(answer_text: str, checks: list[str]) -> tuple[bool, list[str]]:
    """客观校验模型回答是否完整包含组织专属硬约束关键词（不硬编码结论）。"""
    low = answer_text.lower()
    matched = [c for c in checks if c.lower() in low]
    return len(matched) == len(checks), matched


async def run_ab_benchmark(
    gateway: MekoGateway,
    datapack_id: str = "",
    *,
    run_live_llm_ab: bool = False,
) -> dict[str, Any]:
    """实时运行 12 组跨 Agent 工程任务 A/B 基准，输出 100% 诚实、可复现的量化证据。"""
    engine = gateway.local
    dp_id = datapack_id or engine.get_default_datapack_id()

    # 1. 诚实计算全量文档硬塞 Prompt 基线（绝不使用 max(12000, ...) 人工垫高！）
    kb_chunks = engine.list_kb_chunks(dp_id)
    all_mems = [
        m for m in engine.memory_get_all(datapack_id=dp_id, limit=200)["memories"]
        if (m.get("metadata") or {}).get("status") != "superseded"
    ]
    raw_kb_chars = sum(len(c["chunk_text"]) for c in kb_chunks)
    raw_mem_chars = sum(len(m["data"]) for m in all_mems)
    # 英文技术文档约 4 chars/token，加上固定 300 tokens 系统指令开销
    naive_prompt_tokens_per_call = (raw_kb_chars + raw_mem_chars) // 4 + 300

    rows: list[dict[str, Any]] = []
    total_baseline_tokens = 0
    total_meko_tokens = 0
    total_meko_official_saved = 0
    total_meko_official_baseline = 0
    recall_hits = 0
    latencies: list[float] = []
    backends_seen: set[str] = set()
    cloud_verified_count = 0

    # 保存检索文本，供下方可选的真 LLM A/B 实测使用
    retrieved_context_by_id: dict[str, str] = {}

    for case in BENCHMARK_CASES:
        t0 = time.perf_counter()
        res = await gateway.call_tool(
            "context_search",
            {
                "query": case["query"],
                "datapack_id": dp_id,
                "agent_id": case["agent"],
                "conversation_id": f"bench-{case['id']}",
                "limit": 3,
            },
        )
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        latencies.append(latency_ms)

        backend = str(res.get("_meko_backend", "local_engine"))
        backends_seen.add(backend)
        if res.get("_cloud_verified"):
            cloud_verified_count += 1

        mems = (res.get("results") or {}).get("memory", [])
        kbs = (res.get("results") or {}).get("knowledge_base", [])
        context_str = "\n".join(
            [f"[MEM {m.get('score', 0)}] {m.get('memory', '')}" for m in mems]
            + [f"[KB {k.get('rerank_score', 0)} | {k.get('filename', 'ADR')}] {k.get('chunk_text', '')}" for k in kbs]
        )
        retrieved_context_by_id[case["id"]] = context_str
        combined_text = context_str.lower()

        matched_kw = [kw for kw in case["expected_keywords"] if kw.lower() in combined_text]
        hit_ratio = round(len(matched_kw) / len(case["expected_keywords"]), 2)
        passed = hit_ratio >= 0.66
        if passed:
            recall_hits += 1

        # 诚实计算 Meko 实际注入 Prompt 的上下文 Token 数（chars // 4 + 120 工具包装）
        actual_injected_chars = sum(len(str(m.get("memory", ""))) for m in mems) + sum(len(str(k.get("chunk_text", ""))) for k in kbs)
        meko_actual_tokens = actual_injected_chars // 4 + 120

        saved_actual = max(0, naive_prompt_tokens_per_call - meko_actual_tokens)
        saved_pct = round((saved_actual / naive_prompt_tokens_per_call) * 100.0, 1) if naive_prompt_tokens_per_call > 0 else 0.0

        ts = res.get("token_savings") or {"tokens_saved": 0, "tokens_baseline": 0, "saved_pct": 0.0}
        total_baseline_tokens += naive_prompt_tokens_per_call
        total_meko_tokens += meko_actual_tokens
        total_meko_official_saved += int(ts.get("tokens_saved", 0))
        total_meko_official_baseline += int(ts.get("tokens_baseline", 0))

        top_score = max(
            [float(m.get("score", 0.0)) for m in mems] + [float(k.get("rerank_score", 0.0)) for k in kbs],
            default=0.0,
        )

        rows.append(
            {
                "id": case["id"],
                "domain": case["domain"],
                "agent": case["agent"],
                "query": case["query"],
                "baseline_tokens": naive_prompt_tokens_per_call,
                "meko_tokens": meko_actual_tokens,
                "token_reduction_pct": saved_pct,
                "top_score": round(top_score, 4),
                "matched_keywords": matched_kw,
                "expected_keywords": case["expected_keywords"],
                "recall_passed": passed,
                "latency_ms": latency_ms,
                "official_meko_saved_pct": float(ts.get("saved_pct", 0.0)),
                "backend": backend,
                "cloud_verified": bool(res.get("_cloud_verified", False)),
            }
        )

    # 2. 可选：真正运行 6 题 Live LLM A/B 实测（冷启动无 Meko vs 带 Meko 共享记忆），零伪造！
    live_ab_cases = [c for c in BENCHMARK_CASES if c.get("live_ab")]
    live_ab_rows: list[dict[str, Any]] = []
    live_ab_executed = False
    if run_live_llm_ab and config.llm_api_key.strip():
        sem = asyncio.Semaphore(2)
        async def _eval_one(case: dict[str, Any]) -> dict[str, Any] | None:
            ctx = retrieved_context_by_id.get(case["id"], "")
            async with sem:
                res_a = await _query_llm_ab(case["task_prompt"], None)
                res_b = await _query_llm_ab(case["task_prompt"], ctx)
            if not res_a or not res_b:
                return None
            pass_a, matched_a = _grade_invariants(res_a["text"], case["invariant_checks"])
            pass_b, matched_b = _grade_invariants(res_b["text"], case["invariant_checks"])
            await gateway.track_llm_tokens(
                f"Benchmark A/B {case['id']} (With Meko)",
                config.llm_model,
                res_b["prompt_tokens"],
                res_b["completion_tokens"],
            )
            return {
                "id": case["id"],
                "domain": case["domain"],
                "required_invariants": case["invariant_checks"],
                "no_meko_passed": pass_a,
                "no_meko_matched": matched_a,
                "no_meko_prompt_tokens": res_a["prompt_tokens"],
                "no_meko_answer_preview": res_a["text"][:220],
                "with_meko_passed": pass_b,
                "with_meko_matched": matched_b,
                "with_meko_prompt_tokens": res_b["prompt_tokens"],
                "with_meko_answer_preview": res_b["text"][:220],
            }

        results = await asyncio.gather(*[_eval_one(c) for c in live_ab_cases])
        live_ab_rows = [r for r in results if r is not None]
        live_ab_executed = len(live_ab_rows) > 0

    n = len(BENCHMARK_CASES)
    overall_reduction_pct = (
        round(((total_baseline_tokens - total_meko_tokens) / total_baseline_tokens) * 100.0, 1)
        if total_baseline_tokens > 0
        else 0.0
    )
    official_saved_pct = (
        round((total_meko_official_saved / total_meko_official_baseline) * 100.0, 1)
        if total_meko_official_baseline > 0
        else 0.0
    )
    avg_latency_ms = round(sum(latencies) / n, 2)

    # 按当前 Datapack 真实压缩比测算 10 人团队（日均 1,000 次检索）月度省钱估算（显式标注假设前提）
    daily_tokens_saved_1k = ((total_baseline_tokens - total_meko_tokens) // n) * 1000
    monthly_m_tokens_saved = (daily_tokens_saved_1k * 30) / 1_000_000
    model_roi = [
        {"model": "Flagship Tier ($15 / 1M input)", "input_price_per_1m": 15.0, "monthly_usd_saved": round(monthly_m_tokens_saved * 15.0, 2)},
        {"model": "Pro Tier ($5 / 1M input)", "input_price_per_1m": 5.0, "monthly_usd_saved": round(monthly_m_tokens_saved * 5.0, 2)},
        {"model": "Fast Tier ($2.5 / 1M input)", "input_price_per_1m": 2.5, "monthly_usd_saved": round(monthly_m_tokens_saved * 2.5, 2)},
    ]

    no_meko_compliance_pct = None
    with_meko_compliance_pct = None
    avg_live_meko_prompt_tokens = None
    if live_ab_executed:
        no_meko_pass = sum(1 for r in live_ab_rows if r["no_meko_passed"])
        with_meko_pass = sum(1 for r in live_ab_rows if r["with_meko_passed"])
        no_meko_compliance_pct = round((no_meko_pass / len(live_ab_rows)) * 100.0, 1)
        with_meko_compliance_pct = round((with_meko_pass / len(live_ab_rows)) * 100.0, 1)
        avg_live_meko_prompt_tokens = round(sum(r["with_meko_prompt_tokens"] for r in live_ab_rows) / len(live_ab_rows), 1)

    backend_label = (
        f"Meko Cloud Live ({cloud_verified_count}/{n} cloud-verified)"
        if cloud_verified_count > 0
        else "Local Fallback (FTS5 + Feature Hashing)"
    )

    summary = {
        "tasks_evaluated": n,
        "meko_backend": backend_label,
        "cloud_verified_calls": cloud_verified_count,
        "raw_corpus_chars": raw_kb_chars + raw_mem_chars,
        "baseline_tokens_per_call": naive_prompt_tokens_per_call,
        "baseline_total_tokens": total_baseline_tokens,
        "meko_total_tokens": total_meko_tokens,
        "tokens_saved_total": total_baseline_tokens - total_meko_tokens,
        "token_reduction_pct": overall_reduction_pct,
        "official_meko_formula_saved_pct": official_saved_pct,
        "recall_at_3_pct": round((recall_hits / n) * 100.0, 1),
        "avg_latency_ms": avg_latency_ms,
        "est_monthly_usd_saved_per_team": model_roi[1]["monthly_usd_saved"],
        "model_roi": model_roi,
        "live_llm_ab": {
            "executed": live_ab_executed,
            "model": config.llm_model if live_ab_executed else None,
            "tasks_tested": len(live_ab_rows),
            "no_meko_compliance_pct": no_meko_compliance_pct,
            "with_meko_compliance_pct": with_meko_compliance_pct,
            "avg_with_meko_prompt_tokens": avg_live_meko_prompt_tokens,
            "rows": live_ab_rows,
        },
    }

    md_lines = [
        "# RelayMesh + YugabyteDB Meko — Reproducible A/B Benchmark Report",
        "",
        f"- **Meko Retrieval Backend**: {backend_label}",
        f"- **Tasks Evaluated**: {n} cross-agent engineering tasks (Claude Code / Cursor / Gemini / Codex)",
        f"- **Actual Datapack Corpus Size**: {raw_kb_chars + raw_mem_chars:,} chars (~{naive_prompt_tokens_per_call:,} tokens/call naive full-stuffing baseline; zero artificial floor)",
        f"- **Measured Context Token Reduction**: **{overall_reduction_pct}%** ({total_baseline_tokens:,} -> {total_meko_tokens:,} tokens across {n} calls)",
        f"- **Meko Official Efficiency Formula**: **{official_saved_pct}%** saved",
        f"- **Constraint Recall@3**: **{summary['recall_at_3_pct']}%** ({recall_hits}/{n})",
        f"- **Avg Retrieval Latency**: **{avg_latency_ms} ms**",
    ]
    if live_ab_executed:
        md_lines.append(
            f"- **Live LLM Invariant Compliance ({config.llm_model}, {len(live_ab_rows)} tasks)**: "
            f"**{no_meko_compliance_pct}% (Cold-Start No Meko)** -> **{with_meko_compliance_pct}% (With Meko)** "
            f"(avg real provider prompt tokens with Meko: **{avg_live_meko_prompt_tokens}**)"
        )
    else:
        md_lines.append(
            "- **Live LLM A/B Compliance**: Not run in fast retrieval mode (enable `run_live_llm_ab=true` with an LLM API key to run live A/B scoring)."
        )

    md_lines.extend(
        [
            "",
            "| ID | Domain | Agent | Full-Corpus Baseline | Meko Injected | Saved % | Top Score | Recall | Latency | Backend |",
            "|---|---|---|---:|---:|---:|---:|---|---:|---|",
        ]
    )
    for r in rows:
        md_lines.append(
            f"| {r['id']} | {r['domain']} | `{r['agent']}` | {r['baseline_tokens']:,} | {r['meko_tokens']:,} | "
            f"**{r['token_reduction_pct']}%** | {r['top_score']} | {'PASS' if r['recall_passed'] else 'MISS'} | "
            f"{r['latency_ms']} ms | {'Cloud' if r['cloud_verified'] else 'Local'} |"
        )

    if live_ab_executed:
        md_lines.extend(
            [
                "",
                f"## Live LLM A/B Compliance Proof (`{config.llm_model}`)",
                "",
                "| ID | Domain | Required Org Invariants | No-Meko LLM | With-Meko LLM | With-Meko Prompt Tokens |",
                "|---|---|---|---|---|---:|",
            ]
        )
        for lr in live_ab_rows:
            md_lines.append(
                f"| {lr['id']} | {lr['domain']} | `{', '.join(lr['required_invariants'])}` | "
                f"{'PASS' if lr['no_meko_passed'] else 'MISS'} ({len(lr['no_meko_matched'])}/{len(lr['required_invariants'])}) | "
                f"**{'PASS' if lr['with_meko_passed'] else 'MISS'}** ({len(lr['with_meko_matched'])}/{len(lr['required_invariants'])}) | "
                f"{lr['with_meko_prompt_tokens']} |"
            )

    return {"summary": summary, "rows": rows, "markdown_report": "\n".join(md_lines)}
