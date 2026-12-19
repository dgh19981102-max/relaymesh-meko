# -*- coding: utf-8 -*-
"""
Meko PR Guard — 真实代码事故拦截审查引擎（杀手级生产应用场景）。
输入任意代码片段 / Git PR Diff：
1. 自动提取其中的数据库、鉴权、支付、限流、部署等高危工程特征；
2. 真实通过 MekoGateway 调用 `context_search` 从团队共享 Datapack 中精准召回相关 ADR 与历史事故记忆；
3. 逐行比对发现的硬约束违规（如缺少 idempotency_key、开启 yb_read_from_followers、使用 HS256、未先读 raw bytes 校验 HMAC、非 CONCURRENTLY 建索引、CORS 通配符带 credentials 等）；
4. 输出精确行号、严重级别、引用的 Meko 记忆/ADR 证据链与修复后的 Safe Patch（支持可选接 SCNet 真大模型深度复审）；
5. 可一键将本次拦截经验写回 Meko 记忆并晋升至团队共享知识库。
"""

from __future__ import annotations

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


# 规则库与 Meko 检索词映射（仅用于定位违规行；权威依据全部实时从 Meko Datapack 检索得出）
GUARD_RULES: list[dict[str, Any]] = [
    {
        "id": "G-YSQL-FOLLOWER",
        "severity": "CRITICAL",
        "pattern": re.compile(r"yb_read_from_followers\s*=\s*on", re.I),
        "meko_query": "YugabyteDB yb_read_from_followers balance checks ledger analytics",
        "title": "Stale Follower Read Enabled on Financial Ledger Path",
        "explanation": "Enabling `yb_read_from_followers = on` on wallet/ledger balance checks risks reading stale balances and double-spending.",
        "fix_hint": "Remove `yb_read_from_followers = on` from transactional debit paths; restrict follower reads to non-financial analytics endpoints only.",
    },
    {
        "id": "G-YSQL-IDEMPOTENCY",
        "severity": "CRITICAL",
        "pattern": re.compile(r"(?:UPDATE\s+wallets|INSERT\s+INTO\s+ledger|debit_wallet)", re.I),
        "must_lack": re.compile(r"idempotency_key|ON\s+CONFLICT", re.I),
        "meko_query": "YugabyteDB SQLSTATE 40001 retry backoff idempotency_key INC-412 duplicate debit",
        "title": "Missing Idempotency Key Guard on Retryable Write (INC-412 Repeat Risk!)",
        "explanation": "Retrying a YugabyteDB write without `payment_idempotency_keys(tenant_id, key)` + `ON CONFLICT DO NOTHING` reproduces Production Incident #412 duplicate debits.",
        "fix_hint": "Wrap the write inside `SERIALIZABLE` tx with `INSERT INTO payment_idempotency_keys(tenant_id, key) ON CONFLICT DO NOTHING`.",
    },
    {
        "id": "G-BROAD-RETRY",
        "severity": "HIGH",
        "pattern": re.compile(r"except\s+Exception\b", re.I),
        "meko_query": "YugabyteDB SQLSTATE 40001 40P01 08006 generic Exception retry exponential backoff jitter",
        "title": "Broad `except Exception` Inside Retry Loop Without Bounded Jitter",
        "explanation": "Catching generic `Exception` retries permanent constraint/logic errors; ADR-001 allows retrying only SQLSTATE `40001`, `40P01`, `08006` with 25ms–800ms jittered backoff (max 5 attempts).",
        "fix_hint": "Narrow exception filter to transient SQLSTATEs `{'40001', '40P01', '08006'}` and cap attempts at 5 with full jitter.",
    },
    {
        "id": "G-PII-LOG",
        "severity": "CRITICAL",
        "pattern": re.compile(r"logger\.\w+\(.*(?:Authorization|refresh_token|X-API-Key|Cookie)", re.I),
        "meko_query": "OpenTelemetry PII redaction Authorization Cookie X-API-Key raw tokens logs",
        "title": "Sensitive Credential / Auth Header Leaked Into Application Logs",
        "explanation": "Logging `Authorization` headers or raw refresh tokens violates ADR-002 & ADR-006 PII/secret redaction invariants.",
        "fix_hint": "Strip all credentials from log lines; attach only `trace_id`, `agent_id`, and `datapack_id`.",
    },
    {
        "id": "G-JWT-HS256",
        "severity": "CRITICAL",
        "pattern": re.compile(r'algorithm\s*=\s*["\']HS256["\']', re.I),
        "meko_query": "JWT RS256 EdDSA HS256 banned access token expire 15 minutes refresh rotation",
        "title": "Banned HS256 JWT Algorithm & Excessive TTL",
        "explanation": "ADR-002 strictly bans symmetric `HS256` in production and caps access token lifetime at 15 minutes (900s), requiring RS256/EdDSA + refresh token family rotation.",
        "fix_hint": "Switch signing algorithm to `EdDSA` or `RS256`, reduce `exp` to `now + 900`, and rotate refresh tokens atomically.",
    },
    {
        "id": "G-CORS-WILDCARD",
        "severity": "CRITICAL",
        "pattern": re.compile(r"Access-Control-Allow-Origin.*\*", re.I),
        "meko_query": "Frontend CORS Access-Control-Allow-Origin wildcard Access-Control-Allow-Credentials SameSite HttpOnly",
        "title": "Wildcard CORS Combined With Credentials / Weak Cookie Flags",
        "explanation": "ADR-008 forbids `Access-Control-Allow-Origin: *` alongside `Access-Control-Allow-Credentials: true`, and mandates `SameSite=Lax; HttpOnly; Secure` on session cookies.",
        "fix_hint": "Restrict CORS to explicit allowlisted origins and set `httponly=True, secure=True, samesite='lax'`.",
    },
    {
        "id": "G-WEBHOOK-RAW",
        "severity": "HIGH",
        "pattern": re.compile(r"verify_hmac\(\s*json\.dumps", re.I),
        "meko_query": "Stripe webhook HMAC raw request body bytes Pydantic signature verification outbox",
        "title": "HMAC Verified on Re-Serialized JSON Instead of Raw Request Bytes",
        "explanation": "Re-serializing parsed JSON breaks Stripe HMAC signatures whenever whitespace/key order differs; synchronous email/Slack also blocks HTTP 200 ACK.",
        "fix_hint": "Verify HMAC on `await request.body()` raw bytes (<300s skew), record `(provider, event_id)` atomically, and enqueue alerts to transactional outbox.",
    },
    {
        "id": "G-MIGRATION-LOCK",
        "severity": "CRITICAL",
        "pattern": re.compile(r"(?:CREATE\s+INDEX\s+(?!CONCURRENTLY)|ALTER\s+TABLE\s+\w+\s+DROP\s+COLUMN)", re.I),
        "meko_query": "Zero-downtime database migration Expand-and-Contract DROP COLUMN CREATE INDEX CONCURRENTLY",
        "title": "Blocking Table Lock / Destructive DROP COLUMN Breaks Rolling Pods",
        "explanation": "ADR-007 forbids non-concurrent index builds and direct `DROP COLUMN` statements during rolling deployments.",
        "fix_hint": "Use `CREATE INDEX CONCURRENTLY` outside transactions and follow 3-step Expand → Backfill (2,000 rows/batch) → Contract.",
    },
]


def _generate_safe_patch(filename: str, findings: list[dict[str, Any]]) -> str:
    """根据拦截到的 Meko 约束自动生成可直接合入的修复参考代码片段。"""
    ids = {f["rule_id"] for f in findings}
    if "G-YSQL-IDEMPOTENCY" in ids or "G-YSQL-FOLLOWER" in ids:
        return (
            f"# Safe Patch for {filename} (Aligned with Meko ADR-001 & INC-412)\n"
            "RETRYABLE_SQLSTATES = {'40001', '40P01', '08006'}\n\n"
            "async def debit_wallet(db, tenant_id: str, idempotency_key: str, amount_cents: int):\n"
            "    for attempt in range(5):\n"
            "        try:\n"
            "            async with db.transaction(isolation='serializable'):\n"
            "                inserted = await db.execute(\n"
            "                    'INSERT INTO payment_idempotency_keys(tenant_id, key) VALUES ($1, $2) ON CONFLICT DO NOTHING',\n"
            "                    tenant_id, idempotency_key,\n"
            "                )\n"
            "                if not inserted:\n"
            "                    return await db.fetch_cached_result(tenant_id, idempotency_key)\n"
            "                bal = await db.fetchval('SELECT balance FROM wallets WHERE tenant_id=$1', tenant_id)\n"
            "                if bal < amount_cents:\n"
            "                    raise InsufficientFunds()\n"
            "                await db.execute('UPDATE wallets SET balance = balance - $1 WHERE tenant_id=$2', amount_cents, tenant_id)\n"
            "                return {'status': 'debited', 'idempotency_key': idempotency_key}\n"
            "        except DBError as err:\n"
            "            if err.sqlstate not in RETRYABLE_SQLSTATES or attempt == 4:\n"
            "                raise\n"
            "            logger.warning('Transient YSQL conflict', extra={'sqlstate': err.sqlstate, 'attempt': attempt})\n"
            "            await asyncio.sleep(min(0.8, 0.025 * (2 ** attempt)) * random.random())\n"
        )
    if "G-JWT-HS256" in ids or "G-CORS-WILDCARD" in ids:
        return (
            f"# Safe Patch for {filename} (Aligned with Meko ADR-002 & ADR-008)\n"
            "def issue_tokens(db, user_id: str, refresh_token_hash: str, token_family_id: str, origin: str):\n"
            "    access = jwt.encode({'sub': user_id, 'exp': now + 900}, EDDSA_PRIVATE_KEY, algorithm='EdDSA')\n"
            "    rotate_refresh_token_atomically(db, refresh_token_hash, token_family_id)  # revokes family on reuse\n"
            "    if origin in ALLOWED_ORIGINS:\n"
            "        response.headers['Access-Control-Allow-Origin'] = origin\n"
            "        response.headers['Access-Control-Allow-Credentials'] = 'true'\n"
            "    response.set_cookie('session', access, httponly=True, secure=True, samesite='lax', max_age=900)\n"
            "    return {'access_token': access}\n"
        )
    if "G-WEBHOOK-RAW" in ids or "G-MIGRATION-LOCK" in ids:
        return (
            f"# Safe Patch for {filename} (Aligned with Meko ADR-003 & ADR-007)\n"
            "async def stripe_webhook(request: Request, sig: str):\n"
            "    raw_body = await request.body()\n"
            "    verify_hmac_with_skew(raw_body, sig, max_skew_sec=300)\n"
            "    event = json.loads(raw_body)\n"
            "    async with db.transaction():\n"
            "        await db.execute(\n"
            "            'INSERT INTO processed_webhook_events(provider, event_id) VALUES ($1, $2) ON CONFLICT DO NOTHING',\n"
            "            'stripe', event['id'],\n"
            "        )\n"
            "        await db.execute('INSERT INTO billing_outbox(event_id, payload) VALUES ($1, $2)', event['id'], raw_body.decode())\n"
            "    return {'ok': True}  # Fast HTTP 200 ACK; async worker dispatches Slack/email\n\n"
            "-- Migration (run outside explicit transaction block):\n"
            "-- CREATE INDEX CONCURRENTLY idx_outbox_created ON billing_outbox(created_at);\n"
            "-- Stage legacy_plan_id removal via 3-step Expand -> Backfill -> Contract after 24h soak.\n"
        )
    return f"# Safe Patch Checklist for {filename}\n" + "\n".join(f"- [{f['severity']}] {f['fix_hint']}" for f in findings)


async def _llm_deep_review(filename: str, diff: str, meko_evidence: str) -> str | None:
    """若配置了 SCNet / OpenAI 兼容 Key，附加一次真实旗舰模型安全复审摘要。"""
    if not config.llm_api_key.strip() or not config.llm_base_url.strip():
        return None
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                config.llm_base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {config.llm_api_key.strip()}", "Content-Type": "application/json"},
                json={
                    "model": config.llm_model,
                    "temperature": 0.1,
                    "max_tokens": 240,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are RelayMesh PR Guard backed by YugabyteDB Meko. Give a razor-sharp 3-bullet security/reliability verdict citing the Meko invariants.",
                        },
                        {
                            "role": "user",
                            "content": f"File: {filename}\n\nDiff:\n{diff[:1600]}\n\nRetrieved Meko Invariants:\n{meko_evidence[:1600]}",
                        },
                    ],
                },
            )
        if resp.status_code < 400:
            return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
    return None


async def review_pr_with_meko(
    gateway: MekoGateway,
    diff: str,
    *,
    filename: str = "submitted_patch.py",
    author_agent: str = "cursor-agent",
    datapack_id: str = "",
    use_live_llm: bool = False,
) -> dict[str, Any]:
    """执行基于 Meko 共享记忆的实时 PR 拦截审查，返回逐行违规、引用证据、省 Token 与 Safe Patch。"""
    t0 = time.perf_counter()
    dp_id = datapack_id or gateway.local.get_default_datapack_id()
    lines = diff.splitlines()

    findings: list[dict[str, Any]] = []
    total_tokens_saved = 0
    total_tokens_baseline = 0
    evidence_texts: list[str] = []

    for rule in GUARD_RULES:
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

        # 真实调用 Meko context_search 拉取该违规对应的团队记忆/ADR 证据
        search_res = await gateway.call_tool(
            "context_search",
            {
                "query": rule["meko_query"],
                "datapack_id": dp_id,
                "agent_id": "gemini-reviewer",
                "conversation_id": f"pr-guard-{filename}",
                "limit": 3,
            },
        )
        ts = search_res.get("token_savings") or {}
        total_tokens_saved += int(ts.get("tokens_saved", 0))
        total_tokens_baseline += int(ts.get("tokens_baseline", 0))

        mems = (search_res.get("results") or {}).get("memory", [])
        kbs = (search_res.get("results") or {}).get("knowledge_base", [])
        best_mem = mems[0] if mems else None
        best_kb = kbs[0] if kbs else None

        cited_source = ""
        cited_snippet = ""
        cited_score = 0.0
        if best_mem and (not best_kb or best_mem["score"] >= best_kb["rerank_score"]):
            cited_source = f"Memory by {best_mem['agent_id']} ({best_mem['id'][:8]})"
            cited_snippet = best_mem["memory"]
            cited_score = best_mem["score"]
        elif best_kb:
            cited_source = f"Shared KB: {best_kb.get('filename', 'ADR')}"
            cited_snippet = best_kb["chunk_text"][:260]
            cited_score = best_kb["rerank_score"]

        if cited_snippet:
            evidence_texts.append(f"[{cited_source}] {cited_snippet}")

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
                    "source": cited_source or "Meko Datapack",
                    "score": cited_score,
                    "snippet": cited_snippet,
                },
            }
        )

    # 若未触发预置静态高危规则，也对整段代码执行一次通用 Meko 上下文检索
    if not findings:
        generic = await gateway.call_tool(
            "context_search",
            {
                "query": f"code review invariants for {filename}: {diff[:260]}",
                "datapack_id": dp_id,
                "agent_id": "gemini-reviewer",
                "conversation_id": f"pr-guard-{filename}",
                "limit": 3,
            },
        )
        ts = generic.get("token_savings") or {}
        total_tokens_saved += int(ts.get("tokens_saved", 0))
        total_tokens_baseline += int(ts.get("tokens_baseline", 0))

    # 判定拦截结论
    critical_cnt = sum(1 for f in findings if f["severity"] == "CRITICAL")
    verdict = "BLOCKED" if critical_cnt > 0 else ("WARN" if findings else "APPROVED")
    safe_patch = _generate_safe_patch(filename, findings) if findings else "# No policy violations detected against Meko shared memory."

    llm_note = None
    if use_live_llm:
        llm_note = await _llm_deep_review(filename, diff, "\n".join(evidence_texts))

    saved_pct = round((total_tokens_saved / total_tokens_baseline) * 100.0, 1) if total_tokens_baseline > 0 else 0.0
    return {
        "verdict": verdict,
        "filename": filename,
        "author_agent": author_agent,
        "critical_count": critical_cnt,
        "total_findings": len(findings),
        "findings": findings,
        "safe_patch": safe_patch,
        "llm_deep_review": llm_note,
        "tokens_saved": total_tokens_saved,
        "saved_pct": saved_pct,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
