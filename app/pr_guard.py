# -*- coding: utf-8 -*-
"""
Meko PR Guard — 真正由 Meko 共享记忆驱动的 PR 审查与事故拦截引擎。
执行顺序（彻底杜绝“先正则硬检、事后找引用”）：
1. 第一步：先用 PR 文件名 + Diff 关键词向 Meko（云端或本地）发起真实 `context_search`，拉回团队共享记忆与 ADR 规范；
2. 第二步（Memory-Driven LLM Review 优先）：只要配置了 LLM API Key，就把 `PR Diff + Meko 召回的团队规范` 直接交给大模型，
   由大模型按结构化 JSON 逐行识别违反了哪条 Meko 共享记忆、并生成修复后的 Safe Patch，同时通过 Meko `track_token_usage` 上报真实 token；
3. 离线兜底（显式标注 `review_engine: "offline_rule_fallback"`）：仅当未配置 LLM Key 或 LLM 超时时，
   才使用基于 Meko 召回语料的轻量启发式规则做离线降级演示，并诚实标明审查模式。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from app.config import config
from app.meko_gateway import MekoGateway


SAMPLE_BUGGY_PRS: dict[str, dict[str, Any]] = {
    "pr-419-checkout-retry": {
        "id": "pr-419-checkout-retry",
        "title": "PR #419: Add fast retry loop for YugabyteDB checkout balance debit",
        "author_agent": "cursor-agent",
        "filename": "services/checkout/ledger.py",
        "diff": """@@ -18,16 +18,22 @@ async def debit_wallet(db, tenant_id: str, amount_cents: int):
+    await db.execute("SET yb_read_from_followers = on")
+    for attempt in range(10):
+        try:
+            async with db.transaction():
+                bal = await db.fetchval("SELECT balance FROM wallets WHERE tenant_id=$1", tenant_id)
+                if bal < amount_cents:
+                    raise InsufficientFunds()
+                await db.execute("UPDATE wallets SET balance = balance - $1 WHERE tenant_id=$2", amount_cents, tenant_id)
+                return {"status": "debited"}
+        except Exception as exc:
+            logger.warning(f"Retry failed with Authorization={request.headers.get('Authorization')}: {exc}")
+            await asyncio.sleep(0.05)
""",
    },
    "pr-422-auth-refresh": {
        "id": "pr-422-auth-refresh",
        "title": "PR #422: Simplify JWT refresh endpoint & enable cross-origin dashboard",
        "author_agent": "codex-cli",
        "filename": "services/auth/refresh.py",
        "diff": """@@ -41,11 +41,16 @@ def issue_tokens(user_id: str, refresh_token: str):
+    access = jwt.encode({"sub": user_id, "exp": now + 3600}, SECRET, algorithm="HS256")
+    logger.info(f"Issued refresh token raw={refresh_token} for user={user_id}")
+    response.headers["Access-Control-Allow-Origin"] = "*"
+    response.headers["Access-Control-Allow-Credentials"] = "true"
+    response.set_cookie("session", access, samesite="None")
+    return {"access_token": access}
""",
    },
    "pr-428-stripe-migration": {
        "id": "pr-428-stripe-migration",
        "title": "PR #428: Stripe billing webhook handler + outbox index migration",
        "author_agent": "cursor-agent",
        "filename": "services/billing/webhook_and_migration.py",
        "diff": """@@ -12,10 +12,16 @@ async def stripe_webhook(payload: dict, sig: str):
+    # Verify signature after FastAPI already parsed JSON dict
+    verify_hmac(json.dumps(payload).encode(), sig)
+    await send_slack_and_email_sync(payload["customer_email"])
+    await db.execute("CREATE INDEX idx_outbox_created ON billing_outbox(created_at);")
+    await db.execute("ALTER TABLE subscriptions DROP COLUMN legacy_plan_id;")
+    return {"ok": True}
""",
    },
}


# 离线降级兜底规则（仅当未配置 LLM Key 或 LLM 调用失败时启用，透明标注为 offline_rule_fallback）
FALLBACK_RULES: list[dict[str, Any]] = [
    {
        "id": "G-YSQL-FOLLOWER",
        "severity": "CRITICAL",
        "pattern": re.compile(r"yb_read_from_followers\s*=\s*on", re.I),
        "title": "Stale Follower Read Enabled on Financial Ledger Path",
        "explanation": "Enabling `yb_read_from_followers = on` on wallet/ledger balance checks risks stale reads.",
        "fix_hint": "Remove `yb_read_from_followers = on` from transactional debit paths.",
    },
    {
        "id": "G-YSQL-IDEMPOTENCY",
        "severity": "CRITICAL",
        "pattern": re.compile(r"(?:UPDATE\s+wallets|INSERT\s+INTO\s+ledger|debit_wallet)", re.I),
        "must_lack": re.compile(r"idempotency_key|ON\s+CONFLICT", re.I),
        "title": "Missing Idempotency Key Guard on Retryable Write (INC-412)",
        "explanation": "Retrying a YugabyteDB write without `payment_idempotency_keys(tenant_id, key)` risks duplicate debits.",
        "fix_hint": "Wrap the write inside SERIALIZABLE tx with `ON CONFLICT (tenant_id, idempotency_key) DO NOTHING`.",
    },
    {
        "id": "G-BROAD-RETRY",
        "severity": "HIGH",
        "pattern": re.compile(r"except\s+Exception\b", re.I),
        "title": "Broad `except Exception` Inside Retry Loop",
        "explanation": "Only transient SQLSTATEs (`40001`, `40P01`, `08006`) should be retried with bounded jittered backoff.",
        "fix_hint": "Filter specifically for transient SQLSTATE codes and cap attempts at 5 with 25ms-800ms jitter.",
    },
    {
        "id": "G-PII-LOG",
        "severity": "CRITICAL",
        "pattern": re.compile(r"logger\.\w+\(.*(?:Authorization|refresh_token|X-API-Key|Cookie)", re.I),
        "title": "Sensitive Credential / Header Leaked Into Logs",
        "explanation": "Logging `Authorization` headers or raw refresh tokens violates PII/secret redaction policy.",
        "fix_hint": "Strip credentials from logs; attach only `trace_id`, `agent_id`, and `datapack_id`.",
    },
    {
        "id": "G-JWT-HS256",
        "severity": "CRITICAL",
        "pattern": re.compile(r'algorithm\s*=\s*["\']HS256["\']', re.I),
        "title": "Banned HS256 JWT Algorithm",
        "explanation": "Production auth policy requires RS256/EdDSA with 15-minute access TTL and refresh token family rotation.",
        "fix_hint": "Switch to `EdDSA`/`RS256` and reduce access token expiry to 900s.",
    },
    {
        "id": "G-CORS-WILDCARD",
        "severity": "CRITICAL",
        "pattern": re.compile(r"Access-Control-Allow-Origin.*\*", re.I),
        "title": "Wildcard CORS Combined With Credentials",
        "explanation": "Combining `Access-Control-Allow-Origin: *` with `Access-Control-Allow-Credentials: true` leaks sessions.",
        "fix_hint": "Use explicit allowlisted origins and `SameSite=Lax; HttpOnly; Secure` cookies.",
    },
    {
        "id": "G-WEBHOOK-RAW",
        "severity": "HIGH",
        "pattern": re.compile(r"verify_hmac\(\s*json\.dumps", re.I),
        "title": "HMAC Verified on Re-Serialized JSON Instead of Raw Bytes",
        "explanation": "Verify Stripe HMAC on `await request.body()` raw bytes before JSON parsing.",
        "fix_hint": "Validate raw-byte HMAC (<300s skew) and enqueue notifications via transactional outbox.",
    },
    {
        "id": "G-MIGRATION-LOCK",
        "severity": "CRITICAL",
        "pattern": re.compile(r"(?:CREATE\s+INDEX\s+(?!CONCURRENTLY)|ALTER\s+TABLE\s+\w+\s+DROP\s+COLUMN)", re.I),
        "title": "Blocking Table Lock / Destructive DROP COLUMN",
        "explanation": "Use `CREATE INDEX CONCURRENTLY` outside transactions and 3-step Expand-Backfill-Contract migrations.",
        "fix_hint": "Add `CONCURRENTLY` and stage column drops across Expand -> Backfill -> Contract releases.",
    },
]


def _extract_meko_query(filename: str, diff: str) -> str:
    """从 PR 文件名和代码符号中自动构建精准的 Meko 检索词，绝不写死固定规则查询。"""
    code_terms = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", f"{filename} {diff}")
    stop = {"async", "await", "return", "import", "from", "true", "false", "none", "self", "attempt", "range", "raise", "except", "response", "request"}
    uniq: list[str] = []
    for t in code_terms:
        low = t.lower()
        if low not in stop and low not in {u.lower() for u in uniq}:
            uniq.append(t)
    return f"engineering policy invariants for {filename}: " + " ".join(uniq[:24])


def _extract_json_block(text: str) -> dict[str, Any] | None:
    """宽容解析大模型输出的 JSON 审查报告（优先直解纯 JSON，再兼容 ```json 包裹）。"""
    text = text.strip()
    try:
        obj = json.loads(text, strict=False)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    candidate = m.group(1) if m else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(candidate[start : end + 1], strict=False)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def _run_memory_driven_llm_review(
    filename: str,
    diff: str,
    retrieved_items: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, int]] | None:
    """真正由 Meko 召回的共享记忆驱动大模型逐行审查 PR Diff，输出结构化违规清单与 Safe Patch。"""
    if not config.llm_api_key.strip() or not config.llm_base_url.strip():
        return None

    numbered_diff = "\n".join(f"L{i}: {ln}" for i, ln in enumerate(diff.splitlines(), start=1))
    context_block = "\n".join(
        f"- [{item['source']} | score={item['score']}] {item['snippet'][:420]}"
        for item in retrieved_items[:8]
    )

    system_prompt = (
        "You are RelayMesh Meko PR Guard. Review the PR diff strictly against the retrieved YugabyteDB Meko "
        "team memories and ADRs below. Keep reasoning concise and return ONLY valid compact JSON with this schema:\n"
        '{"verdict":"BLOCKED|WARN|APPROVED","findings":[{"severity":"CRITICAL|HIGH|MEDIUM","line":1,'
        '"code":"exact line","title":"short title","explanation":"1 concise sentence citing Meko memory",'
        '"fix_hint":"short fix","cited_source":"source label from Meko context"}],'
        '"safe_patch":"concise corrected code (<=12 lines)"}'
    )
    user_prompt = (
        f"File: {filename}\n\n"
        f"=== RETRIEVED MEKO SHARED MEMORIES & ADRS ===\n{context_block or '(none)'}\n\n"
        f"=== NUMBERED PR DIFF ===\n{numbered_diff[:2400]}"
    )

    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                config.llm_base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {config.llm_api_key.strip()}", "Content-Type": "application/json"},
                json={
                    "model": config.llm_model,
                    "temperature": 0.1,
                    "max_tokens": 8192,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
        if resp.status_code >= 400:
            return None
        payload = resp.json()
        content = payload["choices"][0]["message"]["content"]
        parsed = _extract_json_block(content)
        if not parsed or not isinstance(parsed.get("findings"), list):
            return None
        usage = payload.get("usage") or {}
        return parsed, {
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
        }
    except Exception:
        return None


async def review_pr_with_meko(
    gateway: MekoGateway,
    diff: str,
    *,
    filename: str = "submitted_patch.py",
    author_agent: str = "cursor-agent",
    datapack_id: str = "",
    use_live_llm: bool = True,
) -> dict[str, Any]:
    """
    Meko 共享记忆前置的 PR 拦截审查：
    Step 1: 先向 Meko 执行真实 `context_search` 拉取团队记忆与 ADR；
    Step 2: 若已配置 LLM Key 且 use_live_llm=True，由真实大模型基于召回的 Meko 记忆执行语义审查；
    Step 3: 若离线/无 Key，降级为基于 Meko 召回语料的规则引擎并透明标注 `review_engine`。
    """
    t0 = time.perf_counter()
    dp_id = datapack_id or gateway.local.get_default_datapack_id()

    # Step 1: 始终先从 Meko（云端或本地）检索与本次 PR 相关的团队共享记忆与 ADR
    query = _extract_meko_query(filename, diff)
    search_res = await gateway.call_tool(
        "context_search",
        {
            "query": query,
            "datapack_id": dp_id,
            "agent_id": "gemini-reviewer",
            "conversation_id": f"pr-guard-{filename}",
            "limit": 6,
        },
    )
    mems = (search_res.get("results") or {}).get("memory", [])
    kbs = (search_res.get("results") or {}).get("knowledge_base", [])
    ts = search_res.get("token_savings") or {}

    retrieved_items: list[dict[str, Any]] = []
    for m in mems:
        retrieved_items.append(
            {
                "source": f"Meko Memory ({m.get('agent_id', 'agent')} · {str(m.get('id', ''))[:8]})",
                "score": round(float(m.get("score", 0.0)), 4),
                "snippet": str(m.get("memory", "")),
            }
        )
    for k in kbs:
        retrieved_items.append(
            {
                "source": f"Meko Shared KB ({k.get('filename', 'ADR')})",
                "score": round(float(k.get("rerank_score", 0.0)), 4),
                "snippet": str(k.get("chunk_text", "")),
            }
        )
    retrieved_items.sort(key=lambda x: x["score"], reverse=True)

    # Step 2: 优先运行 Meko 记忆驱动的真实 LLM 语义审查
    review_engine = "offline_rule_fallback"
    llm_usage = None
    findings: list[dict[str, Any]] = []
    safe_patch = ""
    verdict = "APPROVED"

    if use_live_llm and config.llm_api_key.strip():
        llm_out = await _run_memory_driven_llm_review(filename, diff, retrieved_items)
        if llm_out is not None:
            parsed, llm_usage = llm_out
            review_engine = f"meko_memory_llm ({config.llm_model})"
            await gateway.track_llm_tokens(
                "PR Guard Memory Review",
                config.llm_model,
                llm_usage["prompt_tokens"],
                llm_usage["completion_tokens"],
            )
            for idx, f in enumerate(parsed.get("findings", []), start=1):
                cited_label = str(f.get("cited_source") or (retrieved_items[0]["source"] if retrieved_items else "Meko Datapack"))
                matched_ev = next((r for r in retrieved_items if r["source"] in cited_label or cited_label in r["source"]), retrieved_items[0] if retrieved_items else None)
                line_digits = re.sub(r"\D", "", str(f.get("line") or "1"))
                findings.append(
                    {
                        "rule_id": f"MEKO-LLM-{idx:02d}",
                        "severity": str(f.get("severity", "HIGH")).upper(),
                        "line": int(line_digits) if line_digits else 1,
                        "code": str(f.get("code", "")),
                        "title": str(f.get("title", "Meko Policy Violation")),
                        "explanation": str(f.get("explanation", "")),
                        "fix_hint": str(f.get("fix_hint", "")),
                        "meko_citation": {
                            "source": matched_ev["source"] if matched_ev else cited_label,
                            "score": matched_ev["score"] if matched_ev else 0.0,
                            "snippet": matched_ev["snippet"][:260] if matched_ev else "",
                        },
                    }
                )
            safe_patch = str(parsed.get("safe_patch", "")).strip()
            verdict = str(parsed.get("verdict", "BLOCKED" if findings else "APPROVED")).upper()

    # Step 3: 若未配 LLM Key 或 LLM 超时，执行离线降级启发式检查（同样绑定 Step 1 召回的 Meko 证据）
    if review_engine == "offline_rule_fallback":
        lines = diff.splitlines()
        for rule in FALLBACK_RULES:
            matched_line_no = None
            matched_code = ""
            for idx, line in enumerate(lines, start=1):
                if rule["pattern"].search(line):
                    matched_line_no = idx
                    matched_code = line.strip()
                    break
            if matched_line_no is None:
                continue
            if "must_lack" in rule and rule["must_lack"].search(diff):
                continue
            # 从 Step 1 已召回的 Meko 语料中匹配最相关引用
            rule_words = {w.lower() for w in re.findall(r"[A-Za-z0-9_]{4,}", rule["title"] + " " + rule["explanation"])}
            best_ev = max(
                retrieved_items,
                key=lambda r: sum(1 for w in rule_words if w in r["snippet"].lower()) + r["score"],
                default={"source": "Meko Datapack", "score": 0.0, "snippet": ""},
            )
            findings.append(
                {
                    "rule_id": rule["id"],
                    "severity": rule["severity"],
                    "line": matched_line_no,
                    "code": matched_code,
                    "title": rule["title"],
                    "explanation": rule["explanation"],
                    "fix_hint": rule["fix_hint"],
                    "meko_citation": {
                        "source": best_ev["source"],
                        "score": best_ev["score"],
                        "snippet": best_ev["snippet"][:260],
                    },
                }
            )
        critical_cnt = sum(1 for f in findings if f["severity"] == "CRITICAL")
        verdict = "BLOCKED" if critical_cnt > 0 else ("WARN" if findings else "APPROVED")
        safe_patch = (
            f"# Recommended fixes for {filename} (offline fallback; configure LLM Key for full code rewrite)\n"
            + "\n".join(f"- Line {f['line']} [{f['severity']}]: {f['fix_hint']}" for f in findings)
            if findings
            else "# No violations detected against retrieved Meko context."
        )

    critical_cnt = sum(1 for f in findings if f["severity"] == "CRITICAL")
    return {
        "verdict": verdict,
        "review_engine": review_engine,
        "meko_backend": search_res.get("_meko_backend", "local_engine"),
        "cloud_verified": bool(search_res.get("_cloud_verified", False)),
        "meko_query": query,
        "retrieved_context_count": len(retrieved_items),
        "filename": filename,
        "author_agent": author_agent,
        "critical_count": critical_cnt,
        "total_findings": len(findings),
        "findings": findings,
        "safe_patch": safe_patch,
        "llm_usage": llm_usage,
        "tokens_saved": int(ts.get("tokens_saved", 0)),
        "saved_pct": float(ts.get("saved_pct", 0.0)),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
